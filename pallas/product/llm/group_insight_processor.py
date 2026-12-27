"""群洞察处理器：从已入库 message 表派生 LLM 参数。

对外只暴露一个 work handler ``handle_group_insight``，内部按 ``payload["task"]``
分发到多个子处理函数，避免消费端过多导致开发散乱。relation/人物事实维持其
事件驱动独立链路，不进本处理器。
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import replace
from operator import itemgetter
from typing import TYPE_CHECKING, Any

from nonebot import get_driver, logger

from pallas.core.foundation.db import make_message_repository
from pallas.core.foundation.fs_lock import atomic_write_text
from pallas.core.foundation.startup_report import register_startup_scheduled
from pallas.core.platform.work_jobs.models import WorkJob
from pallas.core.platform.work_jobs.runtime import build_work_job_store
from pallas.product.llm.active_groups import recent_groups
from pallas.product.llm.semantic_protocol import protocol_base_dir, protocol_collection_enabled

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from pallas.core.platform.work_jobs.store import WorkJobStore

GROUP_INSIGHT_KIND = "group.insight"

_SWEEP_INTERVAL_SEC = 6 * 60 * 60
_SWEEP_BATCH_SIZE = 1024
_SUBMIT_BATCH = 16
_SUBMIT_INTERVAL_SEC = 120
_PENDING_LIMIT = 64
_SWEEP_STARTUP_POLL_SEC = 30
_JARGON_LOOKBACK_SEC = 24 * 60 * 60
_JARGON_MAX_MESSAGES = 80

_CQ_SEGMENT_RE = re.compile(r"\[CQ:([a-z]+)[^\]]*\]", re.IGNORECASE)
_CQ_PLACEHOLDER_MAP = {
    "image": "[图片]",
    "mface": "[图片]",
    "record": "[图片]",
    "face": "[表情]",
}


def _cq_placeholder(match: re.Match[str]) -> str:
    return _CQ_PLACEHOLDER_MAP.get(match.group(1).lower(), "[媒体]")


_INSIGHT_BOT_KEY = "semantic_style_bot_id"
_INSIGHT_BOT_PLUGIN = "repeater"
_INSIGHT_LOOKBACK_DAYS = 7

_GROUP_INSIGHT_LIFECYCLE_BOUND = False

# 候选群列表轮转游标：保留上限以防群数量异常增长，正常部署可在一个六小时周期
# 内覆盖当前全部活跃群；超过上限时下一轮从上次位置继续，避免固定取头部饿死。
_jargon_cursor = 0


async def handle_group_insight(payload: dict[str, Any]) -> None:
    """按 ``task`` 分发群洞察子任务。所有分支均返回 None（work aux handler 契约）。"""
    task = str(payload.get("task") or "")
    if task == "style_profile":
        await _compute_group_style_profile(payload)
    elif task == "jargon":
        await _produce_jargon_profile(payload)
    else:
        logger.warning("群洞察忽略未知任务 [{}]", task)


async def _compute_group_style_profile(payload: dict[str, Any]) -> None:
    """确定性层：刷新单个群的回复形状 profile，写入 group_config.style_profile。"""
    group_id = int(payload.get("group_id") or 0)
    if group_id <= 0:
        return
    from pallas.product.persona.group_style_refresh import refresh_group_style_profile

    await refresh_group_style_profile(group_id)


def collect_protocol_observations(
    *, bot_id: int, group_id: int, known_bots: set[int], unique_map: dict[int, object]
) -> None:
    from pallas.product.llm.semantic_protocol import extract_protocol_commands, record_protocol_observation

    # 窗口内 Bot 提示：Bot 发送且含显式命令候选的消息，按 (time, message_id) 升序，
    # 供非 quoted 的「最近提示 → 真人命令」配对（命令一致/风险词校验在 record 端）。
    bot_prompts: list[tuple[int, int, str, list[str]]] = []
    for item in unique_map.values():
        if not _is_bot_sender(
            user_id=int(getattr(item, "user_id", 0) or 0),
            self_bot_id=bot_id,
            known_bots=known_bots,
        ):
            continue
        prompt_text = _text(getattr(item, "plain_text", "") or getattr(item, "raw_message", ""))
        commands = extract_protocol_commands(prompt_text)
        if commands:
            bot_prompts.append((
                int(getattr(item, "time", 0) or 0),
                int(getattr(item, "message_id", 0) or 0),
                prompt_text,
                commands,
            ))
    bot_prompts.sort(key=itemgetter(0, 1))

    for reply in unique_map.values():
        reply_user_id = int(getattr(reply, "user_id", 0) or 0)
        if _is_bot_sender(user_id=reply_user_id, self_bot_id=bot_id, known_bots=known_bots):
            continue
        reply_message_id = int(getattr(reply, "message_id", 0) or 0)
        reply_time = int(getattr(reply, "time", 0) or 0)
        reply_text = _text(getattr(reply, "plain_text", "") or getattr(reply, "raw_message", ""))
        if not reply_text:
            continue
        # quoted 配对优先：显式引用窗口内消息时以被引用消息为 trigger；
        # 被引用者非 Bot（真人互引）直接跳过，不回退到最近提示配对。
        replied_id = int(getattr(reply, "reply_to_message_id", 0) or 0)
        if replied_id > 0:
            trigger = unique_map.get(replied_id)
            if trigger is not None:
                if not _is_bot_sender(
                    user_id=int(getattr(trigger, "user_id", 0) or 0),
                    self_bot_id=bot_id,
                    known_bots=known_bots,
                ):
                    continue
                trigger_text = _text(getattr(trigger, "plain_text", "") or getattr(trigger, "raw_message", ""))
                if not trigger_text or not extract_protocol_commands(trigger_text):
                    continue
                try:
                    record_protocol_observation(
                        bot_id=bot_id,
                        group_id=group_id,
                        trigger_text=trigger_text,
                        reply_text=reply_text,
                        responder_id=reply_user_id,
                        source_message_id=reply_message_id,
                        created_at=reply_time,
                    )
                except Exception as exc:
                    logger.warning("群洞察协议观察记录失败，群 [{}]：{}", group_id, exc)
                continue
        # 非 quoted（或引用未命中窗口）：找时间上最近、且候选命令与回复完全一致
        # 的 Bot 提示配对；按升序扫描，最后一次命中即最近的匹配提示。
        trigger_text = ""
        reply_key = (reply_time, reply_message_id)
        for prompt_time, prompt_mid, prompt_text, commands in bot_prompts:
            if (prompt_time, prompt_mid) >= reply_key:
                break
            if reply_text in commands:
                trigger_text = prompt_text
        if not trigger_text:
            continue
        try:
            record_protocol_observation(
                bot_id=bot_id,
                group_id=group_id,
                trigger_text=trigger_text,
                reply_text=reply_text,
                responder_id=reply_user_id,
                source_message_id=reply_message_id,
                created_at=reply_time,
            )
        except Exception as exc:
            logger.warning("群洞察协议观察记录失败，群 [{}]：{}", group_id, exc)


def _is_bot_sender(*, user_id: int, self_bot_id: int, known_bots: set[int]) -> bool:
    """接话端是否为 bot（自身或已知协作 bot）。

    work aux 进程不连接 QQ，``sender_kind`` 的 peer 判定（connected roster /
    federate）不可靠，会把手动部署的协作 bot 误判为真人；以 message 表推导的
    ``known_bots`` 为准，``is_peer_bot`` 仅作兜底。
    """
    if user_id == self_bot_id:
        return True
    if user_id in known_bots:
        return True
    from pallas.product.llm.sender_identity import is_peer_bot

    return is_peer_bot(user_id)


async def _known_bots_in_group(group_id: int) -> set[int]:
    """该群近期作为 bot 记录过消息的账号集合（含本机与协作 bot）。

    message 表的 ``bot_id`` 是记录者账号：任何在该群以 bot_id 出现过的账号，
    其 user_id 发言都应视为 bot 消息，而不是真人接话参考。
    """
    from pallas.core.platform.multi_bot.fleet import get_catalog_bot_ids

    repo = make_message_repository()
    now_ts = int(time.time())
    cutoff = now_ts - _INSIGHT_LOOKBACK_DAYS * 24 * 60 * 60
    try:
        bot_ids = await repo.list_recent_bot_ids_for_group(group_id, since_time=cutoff, limit=128)
    except Exception as exc:
        logger.warning("群洞察无法列出群 [{}] 的已知账号：{}", group_id, exc)
        bot_ids = []
    try:
        catalog_bot_ids = get_catalog_bot_ids()
    except Exception:
        catalog_bot_ids = set()
    return {int(b) for b in bot_ids if int(b) > 0} | {int(b) for b in catalog_bot_ids if int(b) > 0}


def _text(value: object) -> str:
    raw = str(value or "")
    raw = _CQ_SEGMENT_RE.sub(_cq_placeholder, raw)
    return " ".join(raw.strip().split())[:240]


def build_jargon_insight_job(*, bot_id: int, group_id: int, day: int) -> WorkJob:
    return WorkJob.create(
        kind=GROUP_INSIGHT_KIND,
        payload={
            "task": "jargon",
            "bot_id": int(bot_id),
            "group_id": int(group_id),
        },
        idempotency_key=f"group.insight:jargon:{int(bot_id)}:{int(group_id)}:{int(day)}",
    )


async def _produce_jargon_profile(payload: dict[str, Any]) -> None:
    group_id = int(payload.get("group_id") or 0)
    bot_id = int(payload.get("bot_id") or 0)
    if group_id <= 0:
        return
    from pallas.product.jargon import daily_jargon_budget_ok, learn_jargon_from_messages
    from pallas.product.llm.availability import llm_calls_enabled, llm_plugin_disabled_for_scope

    if not llm_calls_enabled() or not daily_jargon_budget_ok() or await llm_plugin_disabled_for_scope(bot_id, group_id):
        return
    now_ts = int(time.time())
    known_bots = await _known_bots_in_group(group_id)
    repo = make_message_repository()
    try:
        rows = await repo.list_group_messages_after(
            group_id,
            after_time=now_ts - _JARGON_LOOKBACK_SEC,
            limit=240,
        )
    except Exception as exc:
        logger.warning("群洞察黑话扫描读取消息失败，群 [{}]：{}", group_id, exc)
        return
    messages: list[dict[str, Any]] = []
    from pallas.product.message_scrub.history import history_messages

    visible = history_messages(rows, group_id=group_id, bot_id=bot_id, use="summary")
    if bot_id > 0 and await asyncio.to_thread(protocol_collection_enabled, bot_id, group_id):
        await asyncio.to_thread(
            collect_protocol_observations,
            bot_id=bot_id,
            group_id=group_id,
            known_bots=known_bots,
            unique_map={int(row.message_id): row for row in visible if int(row.message_id or 0) > 0},
        )
    for row in visible:
        user_id = int(getattr(row, "user_id", 0) or 0)
        if _is_bot_sender(user_id=user_id, self_bot_id=bot_id, known_bots=known_bots):
            continue
        text = _text(getattr(row, "plain_text", "") or getattr(row, "raw_message", ""))
        message_id = int(getattr(row, "message_id", 0) or 0)
        if len(text) < 2 or message_id <= 0:
            continue
        messages.append({"message_id": message_id, "text": text})
        if len(messages) >= _JARGON_MAX_MESSAGES:
            break
    if len(messages) < 3:
        return
    stats = await learn_jargon_from_messages(group_id, messages)
    if stats.get("saved"):
        logger.info(
            "群洞察黑话学习完成，群 [{}]：抽取 [{}]、保存 [{}]、生效 [{}]",
            group_id,
            int(stats.get("extracted") or 0),
            int(stats.get("saved") or 0),
            int(stats.get("activated") or 0),
        )


def submitted_keys(task: str, slot: int) -> set[str]:
    try:
        path = protocol_base_dir() / f"sweep-{task}.keys"
        return {key for key in path.read_text(encoding="utf-8").splitlines() if key.endswith(f":{slot}")}
    except FileNotFoundError:
        return set()
    except (OSError, UnicodeError) as exc:
        logger.warning("Could not read insight sweep checkpoint for [{}]: {}", task, exc)
        return set()


def save_submitted_keys(task: str, keys: set[str]) -> None:
    try:
        atomic_write_text(protocol_base_dir() / f"sweep-{task}.keys", "\n".join(sorted(keys)))
    except OSError as exc:
        logger.warning("Could not save insight sweep checkpoint for [{}]: {}", task, exc)


async def paced_scan[T](groups: list[T], *, slot: int) -> AsyncIterator[T]:
    for index, group in enumerate(groups):
        if index and index % _SUBMIT_BATCH == 0:
            await asyncio.sleep(0.5)
        if _sweep_slot(int(time.time())) != slot:
            return
        yield group


async def wait_for_insight_capacity(store: WorkJobStore, slot: int, *, first: bool) -> bool:
    delay = 0 if first else _SUBMIT_INTERVAL_SEC
    while _sweep_slot(now := int(time.time())) == slot:
        if delay:
            await asyncio.sleep(min(delay, _sweep_wake_delay(now)))
            delay = 0
            continue
        stats = await store.stats()
        queues = stats.get("queue_by_kind", {})
        waiting = any(
            (queues.get(kind, {}).get("oldest_pending_age_sec") or 0) >= 5
            for kind in ("repeater.learn", "repeater.message")
        )
        if stats["pending"] < _PENDING_LIMIT and not waiting:
            return _sweep_slot(int(time.time())) == slot
        delay = 30
    return False


async def enqueue_insights(store: WorkJobStore, jobs: list[WorkJob], *, task: str, slot: int) -> int:
    # 完成后队列表会删除任务；同一轮重启时仅补交尚未成功提交的键。
    keys = await asyncio.to_thread(submitted_keys, task, slot)
    jobs = [job for job in jobs if job.idempotency_key not in keys]
    previous = len(keys)
    for start in range(0, len(jobs), _SUBMIT_BATCH):
        if not await wait_for_insight_capacity(store, slot, first=start == 0):
            break
        # 队列按创建时间排序，等待投递的批次不能插到其他任务前面。
        batch = [replace(job, created_at=time.time()) for job in jobs[start : start + _SUBMIT_BATCH]]
        before = len(keys)
        try:
            await store.enqueue_many(batch)
            keys.update(job.idempotency_key for job in batch)
        except Exception as exc:
            logger.warning("Group insight batch failed [{}]; retrying by idempotency key", type(exc).__name__)
            for job in batch:
                try:
                    await store.enqueue(job)
                    keys.add(job.idempotency_key)
                except Exception as error:
                    logger.warning("Group insight submission failed for group [{}]: {}", job.payload["group_id"], error)
        if len(keys) > before:
            await asyncio.to_thread(save_submitted_keys, task, keys)
    return len(keys) - previous


async def resolve_insight_bot(group_id: int) -> int:
    if group_id <= 0:
        return 0
    from pallas.core.platform.multi_bot.fleet import get_catalog_bot_ids
    from pallas.core.storage.store import GroupPluginStorage

    try:
        configured = await GroupPluginStorage(_INSIGHT_BOT_PLUGIN, group_id).get(_INSIGHT_BOT_KEY)
        configured = int(configured) if configured else 0
    except Exception:
        configured = 0
    if configured > 0:
        return configured

    repo = make_message_repository()
    now_ts = int(time.time())
    cutoff = now_ts - _INSIGHT_LOOKBACK_DAYS * 24 * 60 * 60
    try:
        bot_ids = await repo.list_recent_bot_ids_for_group(group_id, since_time=cutoff, limit=128)
    except Exception as exc:
        logger.warning("群洞察无法列出群 [{}] 的帐号：{}", group_id, exc)
        return 0
    catalog = get_catalog_bot_ids()
    local = sorted(int(b) for b in bot_ids if int(b) in catalog)
    return local[0] if local else 0


async def _local_bot_ids() -> set[int]:
    from nonebot import get_bots

    ids = set()
    for _key, bot in get_bots().items():
        try:
            ids.add(int(getattr(bot, "self_id", _key)))
        except (TypeError, ValueError):
            continue
    return ids


def _sweep_slot(ts: int) -> int:
    return int(ts // _SWEEP_INTERVAL_SEC)


def _sweep_wake_delay(now_ts: int) -> int:
    """距下一个扫描边界的秒数，北京时间 02、08、14、20 点。"""
    return _SWEEP_INTERVAL_SEC - (now_ts % _SWEEP_INTERVAL_SEC)


def rotate_groups[T](groups: list[T], cursor: int, *, slot: int) -> tuple[list[T], int]:
    if not groups:
        return [], 0
    start = cursor % len(groups)
    if len(groups) <= _SWEEP_BATCH_SIZE:
        # 整轮覆盖时旧游标总是回到零。按时段换头，同一时段重启保持顺序。
        day, quarter = divmod(slot + 1, 4)
        start = (day + quarter * len(groups) // 4) % len(groups)
    selected = (groups[start:] + groups[:start])[:_SWEEP_BATCH_SIZE]
    return selected, (start + len(selected)) % len(groups)


async def _sweep_jargon_groups() -> None:
    global _jargon_cursor
    from pallas.product.llm.availability import (
        is_llm_plugin_globally_disabled,
        llm_calls_enabled,
        llm_plugin_disabled_for_scope,
    )

    if is_llm_plugin_globally_disabled() or not llm_calls_enabled():
        return
    from pallas.product.jargon import daily_jargon_budget_ok

    if not daily_jargon_budget_ok():
        return
    store = build_work_job_store()
    repo = make_message_repository()
    now_ts = int(time.time())
    day = _sweep_slot(now_ts)
    cutoff = now_ts - _JARGON_LOOKBACK_SEC
    seen_groups = await recent_groups(repo, await _local_bot_ids(), cutoff)
    jobs = []
    selected, _jargon_cursor = rotate_groups(sorted(seen_groups), _jargon_cursor, slot=day)
    async for group_id in paced_scan(selected, slot=day):
        insight_bot = await resolve_insight_bot(group_id)
        if insight_bot <= 0:
            continue
        try:
            if await llm_plugin_disabled_for_scope(insight_bot, group_id):
                continue
            jobs.append(build_jargon_insight_job(bot_id=insight_bot, group_id=group_id, day=day))
        except Exception as exc:
            logger.warning("群洞察黑话扫描入队失败，群 [{}]：{}", group_id, exc)
    if submitted := await enqueue_insights(store, jobs, task="jargon", slot=day):
        logger.info("Submitted [{}] jargon insight jobs for deduplication", submitted)


async def _sweep_loop() -> None:
    while True:
        _local = await _local_bot_ids()
        if not _local:
            logger.info("群洞察扫描等待牛牛连接")
            await asyncio.sleep(_SWEEP_STARTUP_POLL_SEC)
            continue
        slot = _sweep_slot(int(time.time()))
        try:
            await _sweep_jargon_groups()
        except Exception as exc:
            logger.warning("Group insight sweep [jargon] failed: {}", exc)
        now = int(time.time())
        if _sweep_slot(now) == slot:
            await asyncio.sleep(_sweep_wake_delay(now))


def register_group_insight_startup_hook() -> None:
    global _GROUP_INSIGHT_LIFECYCLE_BOUND
    if _GROUP_INSIGHT_LIFECYCLE_BOUND:
        return
    _GROUP_INSIGHT_LIFECYCLE_BOUND = True
    driver = get_driver()

    @driver.on_startup
    async def _start_group_insight_sweep() -> None:
        register_startup_scheduled("群洞察扫描")
        task = asyncio.create_task(_sweep_loop(), name="group_insight_sweep_worker")
        driver._pallas_group_insight_sweep_task = task

    @driver.on_shutdown
    async def _stop_group_insight_sweep() -> None:
        task = getattr(driver, "_pallas_group_insight_sweep_task", None)
        if task is None:
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        driver._pallas_group_insight_sweep_task = None

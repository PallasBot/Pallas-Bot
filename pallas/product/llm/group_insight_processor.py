"""群洞察处理器：从已入库 message 表派生 LLM 参数。

对外只暴露一个 work handler ``handle_group_insight``，内部按 ``payload["task"]``
分发到多个子处理函数，避免消费端过多导致开发散乱。relation/人物事实维持其
事件驱动独立链路，不进本处理器。
"""

from __future__ import annotations

import asyncio
import re
import time
from bisect import bisect_left
from dataclasses import dataclass, replace
from operator import itemgetter
from typing import TYPE_CHECKING, Any

from nonebot import get_driver, logger

from pallas.core.foundation.db import make_message_repository
from pallas.core.foundation.fs_lock import atomic_write_text
from pallas.core.foundation.logging import log_rate_limited
from pallas.core.foundation.startup_report import register_startup_scheduled
from pallas.core.platform.work_jobs.models import WorkJob
from pallas.core.platform.work_jobs.runtime import build_work_job_store
from pallas.product.llm.active_groups import recent_groups

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from pallas.core.platform.work_jobs.store import WorkJobStore

GROUP_INSIGHT_KIND = "group.insight"

_SCENE = "group_chat"
_MAX_PAIRS_PER_JOB = 24
_SWEEP_INTERVAL_SEC = 6 * 60 * 60
_SWEEP_BATCH_SIZE = 1024
_SUBMIT_BATCH = 16
_SUBMIT_INTERVAL_SEC = 120
_PENDING_LIMIT = 64
_PAIR_PAGE_LIMIT = 96
_SWEEP_STARTUP_POLL_SEC = 30
_JARGON_LOOKBACK_SEC = 24 * 60 * 60
_JARGON_MAX_MESSAGES = 80

# 群表达指导只看「前句→接话」的回复关系，不关心媒体细节：把 CQ 媒体码替换成
# 通用占位符（图 → [图片]、表情 → [表情]、其它 → [媒体]），避免 LLM 读到不可读的原始码。
_CQ_SEGMENT_RE = re.compile(r"\[CQ:([a-z]+)[^\]]*\]", re.IGNORECASE)
_CQ_PLACEHOLDER_MAP = {
    "image": "[图片]",
    "mface": "[图片]",
    "record": "[图片]",
    "face": "[表情]",
}

# 接话端只剩图片/媒体占位（无任何文字）时对 LLM 标注没有信息量，直接跳过；
# [表情] 是真实的文字化接话，不在此列。
_MEDIA_ONLY_REPLY_RE = re.compile(r"(?:\s*(?:\[图片\]|\[媒体\])\s*)+")
_PUNCTUATION_ONLY_REPLY_RE = re.compile(r"[!-/:-@[-`{-~。！？、；：…]+")


def _cq_placeholder(match: re.Match[str]) -> str:
    return _CQ_PLACEHOLDER_MAP.get(match.group(1).lower(), "[媒体]")


# 群级「语义采集 bot 指定」配置键：群维度指定一个稳定账号承担该群语义学习，
# 避免多 bot 并发群里任一台离线就停更。未指定时回退到「该群有处理记录的本地 bot 中最小者」。
_SEMANTIC_BOT_KEY = "semantic_style_bot_id"
_SEMANTIC_BOT_PLUGIN = "repeater"
_SEMANTIC_LOOKBACK_DAYS = 7

_GROUP_INSIGHT_LIFECYCLE_BOUND = False

# 候选群列表轮转游标：保留上限以防群数量异常增长，正常部署可在一个六小时周期
# 内覆盖当前全部活跃群；超过上限时下一轮从上次位置继续，避免固定取头部饿死。
_sweep_cursor = 0
_jargon_cursor = 0


async def handle_group_insight(payload: dict[str, Any]) -> None:
    """按 ``task`` 分发群洞察子任务。所有分支均返回 None（work aux handler 契约）。"""
    task = str(payload.get("task") or "")
    if task == "semantic":
        await _produce_semantic_profile(payload)
    elif task == "style_profile":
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


async def _produce_semantic_profile(payload: dict[str, Any]) -> None:
    """语义层：重建成对样本并为单个群产出语义风格 profile 到 profiles.json。"""
    bot_id = int(payload.get("bot_id") or 0)
    group_id = int(payload.get("group_id") or 0)
    if bot_id <= 0 or group_id <= 0:
        return
    preparation_started = time.monotonic()
    from pallas.product.llm.repeater_semantic_style import (
        SemanticStyleExample,
        is_human_semantic_style_pair,
        label_semantic_style_batch_with_llm,
        labeled_semantic_style_reply_ids,
        mark_semantic_style_group_processed,
        persist_semantic_style_examples,
        semantic_style_candidate_rejected,
        semantic_style_collection_allowed,
    )

    if not await semantic_style_collection_allowed(bot_id=bot_id, group_id=group_id):
        return

    window = await _collect_protocol_observations(bot_id=bot_id, group_id=group_id)

    from pallas.product.llm.repeater_semantic_style import semantic_label_budget_ok

    if not semantic_label_budget_ok():
        log_rate_limited(
            logger,
            "info",
            "group_insight.semantic_budget_exhausted",
            "Semantic labeling skipped group [{}] because the budget or provider quota is unavailable",
            group_id,
        )
        return

    # 已落库样本的接话 ID 快照在重建前取，交给重建在 limit 截断前剔除；否则已标注的
    # 头部占满候选窗口会让整批空转、后续候选被挡。
    labeled_ids = await asyncio.to_thread(labeled_semantic_style_reply_ids, bot_id=bot_id, group_id=group_id)
    known_bots = window.known_bots
    pairs = await _rebuild_pairs_from_messages(
        bot_id=bot_id,
        group_id=group_id,
        after_time=window.cursor[0],
        after_message_id=window.cursor[1],
        known_bots=known_bots,
        messages=window.messages,
        excluded_reply_ids=labeled_ids,
    )
    del window
    if not pairs:
        return

    # 窄防线：重建已在 cap 前按 reply_id 过滤，这里只兜底、不改变候选规模。
    pairs = [pair for pair in pairs if pair[5] not in labeled_ids]
    if not pairs:
        return
    # 媒体空壳、机器人菜单和内部元数据不送 LLM，节省预算并避免污染样本。
    rejected_keys = [
        (int(pair[6]), int(pair[5]))
        for pair in pairs
        if semantic_style_candidate_rejected(trigger_text=pair[0], reply_text=pair[1])
    ]
    pairs = [pair for pair in pairs if not semantic_style_candidate_rejected(trigger_text=pair[0], reply_text=pair[1])]
    if not pairs:
        if rejected_keys:
            processed_at, processed_message_id = max(rejected_keys)
            await asyncio.to_thread(
                mark_semantic_style_group_processed,
                bot_id=bot_id,
                group_id=group_id,
                processed_at=processed_at,
                processed_message_id=processed_message_id,
            )
        return

    # 模型只接收文本和关系；相同输入共用标签，消息身份和游标仍逐条处理。
    inputs = [(trigger, reply, relation) for trigger, reply, relation, *_ in pairs]
    unique = list(dict.fromkeys(inputs))
    log_rate_limited(
        logger,
        "info",
        "group_insight.semantic.preparation",
        "Group insight semantic preparation completed in [{}] ms",
        int((time.monotonic() - preparation_started) * 1000),
    )
    from pallas.product.llm.repeater_semantic_style import insight_labeling

    token = insight_labeling.set(True)
    try:
        results = await label_semantic_style_batch_with_llm(unique)
    finally:
        insight_labeling.reset(token)
    if not results or len(results) > len(unique):
        return
    labels = dict(zip(unique, results, strict=False))
    labeled = [labels.get(item) for item in inputs]
    if all(item is None for item in labeled):
        return
    # 仅当本轮所有候选都已判定（长度一致且无 None）才推进游标；有未判项时
    # 不 mark，避免跨过未判候选。代价：明确负标签下轮可能重标并再消耗预算。
    complete = all(item is not None for item in labeled)

    accepted: list[SemanticStyleExample] = []
    accepted_ids: set[str] = set()
    max_processed_key = (0, 0)
    for (
        trigger,
        reply,
        pair_relation,
        trigger_user_id,
        reply_user_id,
        message_id,
        created_at,
        is_bot_reply,
    ), labeled_item in zip(pairs, labeled, strict=True):
        max_processed_key = max(max_processed_key, (int(created_at), int(message_id)))
        if labeled_item is None:
            continue
        label, strategy = labeled_item
        if not label.is_reply_pair or not label.transferable:
            continue
        if not is_bot_reply and not is_human_semantic_style_pair(
            trigger_user_id=trigger_user_id,
            reply_user_id=reply_user_id,
            bot_id=bot_id,
            known_bots=known_bots,
        ):
            continue
        example_id = f"{group_id}:{message_id}:{bot_id}"
        if example_id in accepted_ids:
            continue
        accepted_ids.add(example_id)
        pair_kind = "continuation" if trigger_user_id == reply_user_id else "conversation"
        accepted.append(
            SemanticStyleExample(
                example_id=example_id,
                created_at=int(created_at),
                bot_id=bot_id,
                group_id=group_id,
                scene=_SCENE,
                trigger_text=trigger,
                reply_text=reply,
                label=label,
                source_kind="human_pair",
                trigger_user_id=int(trigger_user_id),
                reply_user_id=int(reply_user_id),
                pair_relation=pair_relation,
                annotation_source="llm_v2",
                behavior_strategy=strategy,
                reply_is_bot=is_bot_reply,
                pair_kind=pair_kind,
            )
        )
    if accepted:
        await asyncio.to_thread(persist_semantic_style_examples, accepted)
        logger.debug(
            "群洞察已产出 [{}] 条语义样本，群 [{}]、账号 [{}]",
            len(accepted),
            group_id,
            bot_id,
        )
    if not complete:
        return
    final_processed_key = max([max_processed_key, *(key for key in rejected_keys if key <= max_processed_key)])
    await asyncio.to_thread(
        mark_semantic_style_group_processed,
        bot_id=bot_id,
        group_id=group_id,
        processed_at=final_processed_key[0],
        processed_message_id=final_processed_key[1],
    )


@dataclass
class SemanticWindow:
    cursor: tuple[int, int]
    known_bots: set[int]
    messages: dict[int, object]


async def _collect_protocol_observations(*, bot_id: int, group_id: int) -> SemanticWindow:
    """从语义游标窗口里收集「Bot 提示 → 真人短命令」观察，独立于群表达画像。

    复用语义游标避免重复扫描；record_protocol_observation 按 observation_id
    幂等，重复窗口不会重复计数。不推进语义游标，也不消耗 LLM 预算。
    """
    from pallas.product.llm.repeater_semantic_style import get_semantic_style_group_cursor
    from pallas.product.llm.semantic_protocol import extract_protocol_commands, record_protocol_observation

    cursor = await asyncio.to_thread(get_semantic_style_group_cursor, bot_id=bot_id, group_id=group_id)
    known_bots = await _known_bots_in_group(group_id)
    unique_map = await load_message_window(group_id, cursor, bot_id=bot_id)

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

    return SemanticWindow(cursor, known_bots, unique_map)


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
    cutoff = now_ts - _SEMANTIC_LOOKBACK_DAYS * 24 * 60 * 60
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


async def load_message_window(group_id: int, after_key: tuple[int, int] | None, *, bot_id: int) -> dict[int, object]:
    from pallas.product.message_scrub.history import history_messages

    repo = make_message_repository()
    before_time = int(time.time()) + 1
    before_message_id: int | None = None
    messages: dict[int, object] = {}
    for _ in range(_PAIR_PAGE_LIMIT):
        batch = await repo.find_recent_in_group(
            group_id, before_time=before_time, before_message_id=before_message_id, limit=32
        )
        earliest_key: tuple[int, int] | None = None
        for item in batch:
            mid = int(getattr(item, "message_id", 0) or 0)
            if mid <= 0:
                continue
            messages.setdefault(mid, item)
            key = (int(getattr(item, "time", 0) or 0), mid)
            if earliest_key is None or key < earliest_key:
                earliest_key = key
        if earliest_key is None or (after_key is not None and earliest_key <= after_key):
            break
        before_time, before_message_id = earliest_key
    visible = await asyncio.to_thread(
        history_messages, messages.values(), group_id=group_id, bot_id=bot_id, use="summary"
    )
    return {int(item.message_id): item for item in visible}


async def _rebuild_pairs_from_messages(
    *,
    bot_id: int,
    group_id: int,
    limit: int = _MAX_PAIRS_PER_JOB,
    after_time: int = 0,
    after_message_id: int | None = None,
    known_bots: set[int] | None = None,
    excluded_reply_ids: set[int] | None = None,
    messages: dict[int, object] | None = None,
) -> list[tuple[str, str, str, int, int, int, int, bool]]:
    """从 message 表重建「前句→接话」对，返回 (trigger, reply, relation, t_uid, r_uid, mid, created_at, is_bot_reply)。

    多 bot 并发旁路记录会让同一条真人消息以不同 ``bot_id`` 落多行（message_id 相同），
    若只取最近一窗口会被 bot 重复记录塞满。这里按 message_id 去重（保留任意一条，
    因为同 message_id 的 user_id/正文/时间一致），并分页回溯避免窗口过窄。

    分页与 ``after_time``/``after_message_id`` 边界都按 ``(time, message_id)`` 复合
    比较，同秒内消息不会被秒级游标跳过；仅传 ``after_time`` 时视为整秒已处理。

    ``excluded_reply_ids`` 为已落库样本的接话 message_id 集合：排名完成后、``limit``
    截断之前按 reply 端剔除，避免已标注的头部把候选窗口挤满后整批空转；默认 None
    保持原有行为。

    ``is_bot_reply`` 标记接话端是否为 bot（自身或协作 bot）：真人接话进入 direct_pairs，
    bot 自我接话只沉淀 behavior_strategy（self_reflection），不污染群表达指导。
    work aux 进程不连接 QQ，``sender_kind`` 的 peer 判定不可靠，因此以 message 表
    推导的 ``known_bots`` 为准。
    """
    known_bots = known_bots or set()
    if after_time > 0:
        from pallas.product.llm.repeater_semantic_style import _CURSOR_MID_SENTINEL

        after_key = (int(after_time), _CURSOR_MID_SENTINEL if after_message_id is None else int(after_message_id))
    else:
        after_key = None
    unique_map = messages if messages is not None else await load_message_window(group_id, after_key, bot_id=bot_id)

    ordered = sorted(
        unique_map.values(),
        key=lambda item: (int(getattr(item, "time", 0) or 0), int(getattr(item, "message_id", 0) or 0)),
    )
    if not ordered:
        return []

    by_message_id = unique_map
    # 真人序列：剔除 bot/状态消息后保留真人前后顺序，用于「跳过 bot 找相邻接话」。
    # adjacent 对的 trigger 端取 reply 之前最近的一条真人消息；reply 端可为真人(接入 direct_pairs)
    # 或 bot(settle self_reflection)，两者都从真人序列里取 trigger。
    human_ordered = [
        item
        for item in ordered
        if item is not None
        and not _is_bot_sender(
            user_id=int(getattr(item, "user_id", 0) or 0),
            self_bot_id=bot_id,
            known_bots=known_bots,
        )
        and _text(getattr(item, "plain_text", "") or getattr(item, "raw_message", ""))
    ]
    human_keys = [
        (int(getattr(item, "time", 0) or 0), int(getattr(item, "message_id", 0) or 0)) for item in human_ordered
    ]
    pairs: list[tuple[str, str, str, int, int, int, int, bool]] = []
    adjacent_pairs: list[tuple[str, str, str, int, int, int, int, bool]] = []
    seen: set[tuple[int, int]] = set()

    for reply_message in ordered:
        reply_user_id = int(getattr(reply_message, "user_id", 0) or 0)
        reply_text = _text(getattr(reply_message, "plain_text", "") or getattr(reply_message, "raw_message", ""))
        if not reply_text or _MEDIA_ONLY_REPLY_RE.fullmatch(reply_text):
            continue
        reply_is_bot = _is_bot_sender(user_id=reply_user_id, self_bot_id=bot_id, known_bots=known_bots)
        reply_id = int(getattr(reply_message, "message_id", 0) or 0)
        if reply_id <= 0:
            continue
        reply_time = int(getattr(reply_message, "time", 0) or 0)
        if after_key is not None and (reply_time, reply_id) <= after_key:
            continue
        replied_message_id = int(getattr(reply_message, "reply_to_message_id", 0) or 0)
        # 1) 引用对：reply 显式引用了一条已知真人消息。
        if replied_message_id > 0:
            trigger = by_message_id.get(replied_message_id)
            if trigger is not None:
                trigger_user_id = int(getattr(trigger, "user_id", 0) or 0)
                trigger_text = _text(getattr(trigger, "plain_text", "") or getattr(trigger, "raw_message", ""))
                if (
                    trigger_text
                    and not _is_bot_sender(user_id=trigger_user_id, self_bot_id=bot_id, known_bots=known_bots)
                    and (replied_message_id, reply_id) not in seen
                ):
                    seen.add((replied_message_id, reply_id))
                    pairs.append((
                        trigger_text,
                        reply_text,
                        "quoted",
                        trigger_user_id,
                        reply_user_id,
                        reply_id,
                        reply_time,
                        reply_is_bot,
                    ))
                    continue
        if not reply_is_bot and _PUNCTUATION_ONLY_REPLY_RE.fullmatch(reply_text):
            continue
        # 2) 相邻对：取 reply 之前「最近的一条真人消息」作 trigger，跳过中间 bot/状态消息。
        pos = bisect_left(human_keys, (reply_time, reply_id))
        if pos == 0:
            continue
        predecessor = human_ordered[pos - 1]
        predecessor_id = int(getattr(predecessor, "message_id", 0) or 0)
        if predecessor_id == reply_id or (predecessor_id, reply_id) in seen:
            continue
        trigger_text = _text(getattr(predecessor, "plain_text", "") or getattr(predecessor, "raw_message", ""))
        if not trigger_text or trigger_text == reply_text:
            continue
        seen.add((predecessor_id, reply_id))
        adjacent_pairs.append((
            trigger_text,
            reply_text,
            "adjacent",
            int(getattr(predecessor, "user_id", 0) or 0),
            reply_user_id,
            reply_id,
            reply_time,
            reply_is_bot,
        ))
    # 历史 LLM 标注中 quoted 样本几乎全部可接受，adjacent 命中率明显更低；
    # 先扫完整个窗口再拼接，quoted 排前，避免被大量低命中的 adjacent 挤出 limit。
    # adjacent 二级排序（均零 LLM，纯本地计算）：
    #   ① repeater answer 热度（真人反复接成功的对，见 _repeater_answer_heat）
    #   ② trigger/reply 文本相似度（无热度时按语义相关性兜底）
    #   ③ 原时间顺序保持稳定。
    heat = await _repeater_answer_heat(bot_id=bot_id, group_id=group_id) if bot_id > 0 else {}
    from pallas.product.llm.repeater_semantic_style import (
        normalize_semantic_style_match_text,
        semantic_style_text_similarity,
    )

    def _adjacent_rank(pair: tuple[str, str, str, int, int, int, int, bool]) -> tuple[int, float]:
        trigger, reply = pair[0], pair[1]
        heat_value = heat.get(
            (normalize_semantic_style_match_text(trigger), normalize_semantic_style_match_text(reply)),
            0,
        )
        return heat_value, semantic_style_text_similarity(trigger, reply)

    ranked_adjacent = [(_adjacent_rank(pair), pair) for pair in adjacent_pairs]
    ranked_adjacent.sort(key=lambda item: (-item[0][0], -item[0][1]))
    pairs.extend(pair for _, pair in ranked_adjacent)
    # 已落库样本在排名后、limit 截断前按 reply 端剔除：避免已标注的头部把候选
    # 窗口占满后 caller 整批空转，同时不改变 quoted 优先与 adjacent 热度/相似度排序。
    if excluded_reply_ids:
        pairs = [pair for pair in pairs if pair[5] not in excluded_reply_ids]
    return pairs[:limit]


# 复读（repeater）语料近期窗口：只看近期接得成功的对，避免无限放大历史热度。
_REPEATER_HEAT_LOOKBACK_DAYS = 14


async def _repeater_answer_heat(*, bot_id: int, group_id: int) -> dict[tuple[str, str], int]:
    """从 repeater 语料（context answer）表聚合「真人触发→真人接话」热度。

    repeater learn 是零 LLM 的录音带：`Answer.count` 表示同一 trigger 下这条回复
    被真人反复接成功的次数（消费端还有 count/_topical 打分）。这里直接读库，把
    「真人反复接过的对」作为语义标注优先级依据——反复接得上的对才值得花 LLM
    提炼策略；零热度对仍按文本相似度排序兜底。
    """
    from pallas.core.foundation.db import make_local_context_repository
    from pallas.product.llm.repeater_semantic_style import normalize_semantic_style_match_text

    # 只读本地复读语料：Composite 包装面向接话热路径，未转发表级查询；
    # 语义采集本来就只关心本机 peered 群里的真人接话。
    repo = make_local_context_repository()
    cutoff = int(time.time()) - _REPEATER_HEAT_LOOKBACK_DAYS * 24 * 60 * 60
    try:
        answers = await repo.list_answers_for_group_since(group_id, cutoff)
    except Exception as exc:
        logger.warning("群洞察无法读取群 [{}] 的复读语料热度：{}", group_id, exc)
        return {}

    heat: dict[tuple[str, str], int] = {}
    for answer in answers:
        trigger = normalize_semantic_style_match_text(str(getattr(answer, "keywords", "") or ""))
        if not trigger:
            continue
        count = max(0, int(getattr(answer, "count", 0) or 0))
        for message in getattr(answer, "messages", []) or []:
            reply = normalize_semantic_style_match_text(str(message or ""))
            if not reply:
                continue
            key = (trigger, reply)
            heat[key] = max(heat.get(key, 0), count)
    return heat


def _text(value: object) -> str:
    """清洗文本：折叠空白并截断，同时把 CQ 媒体码替换成占位符。

    群表达指导只关心「前句→接话」的回复关系，不需要图片细节；用占位符让
    LLM 理解此处有媒体（图/表情），而非暴露不可读的原始 CQ 码。
    """
    raw = str(value or "")
    raw = _CQ_SEGMENT_RE.sub(_cq_placeholder, raw)
    return " ".join(raw.strip().split())[:240]


def build_semantic_insight_job(*, bot_id: int, group_id: int, day: int) -> WorkJob:
    return WorkJob.create(
        kind=GROUP_INSIGHT_KIND,
        payload={
            "task": "semantic",
            "bot_id": int(bot_id),
            "group_id": int(group_id),
        },
        idempotency_key=f"group.insight:semantic:{int(bot_id)}:{int(group_id)}:{int(day)}",
    )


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
    from pallas.product.llm.availability import llm_calls_enabled

    if not llm_calls_enabled() or not daily_jargon_budget_ok():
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

    for row in history_messages(rows, group_id=group_id, bot_id=bot_id, use="summary"):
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
    from pallas.product.llm.repeater_semantic_style import semantic_style_base_dir

    try:
        path = semantic_style_base_dir() / f"sweep-{task}.keys"
        return {key for key in path.read_text(encoding="utf-8").splitlines() if key.endswith(f":{slot}")}
    except FileNotFoundError:
        return set()
    except (OSError, UnicodeError) as exc:
        logger.warning("Could not read insight sweep checkpoint for [{}]: {}", task, exc)
        return set()


def save_submitted_keys(task: str, keys: set[str]) -> None:
    from pallas.product.llm.repeater_semantic_style import semantic_style_base_dir

    try:
        atomic_write_text(semantic_style_base_dir() / f"sweep-{task}.keys", "\n".join(sorted(keys)))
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


async def _sweep_semantic_groups() -> None:
    """低频扫描当天有新消息、尚未积累语义样本的群，入队 group.insight semantic job。

    不再依赖「特定 bot 在线」：枚举所有本机 bot 近期有处理记录的群并集，每个群
    单独解析出语义采集 bot（见 ``_resolve_semantic_bot``），避免多 bot 并发群里
    主 bot 离线导致画像停更。

    候选群按群号稳定排序并配合游标轮转，避免固定取候选列表头部导致部分活跃群
    长期未采样。是否实际调用 LLM 由 work 侧的持久化消息游标决定。
    """
    store = build_work_job_store()
    repo = make_message_repository()
    now_ts = int(time.time())
    day = _sweep_slot(now_ts)
    cutoff = now_ts - _SEMANTIC_LOOKBACK_DAYS * 24 * 60 * 60

    from pallas.product.llm.repeater_semantic_style import semantic_label_budget_ok

    if not semantic_label_budget_ok():
        log_rate_limited(
            logger,
            "info",
            "group_insight.sweep_budget_exhausted",
            "Semantic sweep skipped because the budget or provider quota is unavailable",
        )
        return
    from pallas.product.llm.availability import is_llm_plugin_globally_disabled

    if is_llm_plugin_globally_disabled():
        return

    seen_groups = await recent_groups(repo, await _local_bot_ids(), cutoff)
    if not seen_groups:
        return

    pending: list[tuple[int, int, int]] = []
    async for group_id in paced_scan(sorted(seen_groups), slot=day):
        semantic_bot = await _resolve_semantic_bot(group_id)
        if semantic_bot <= 0:
            continue
        if not await _group_needs_semantic(bot_id=semantic_bot, group_id=group_id):
            continue
        pending.append((0, semantic_bot, group_id))

    pending.sort(key=itemgetter(0, 2))
    if not pending:
        return

    global _sweep_cursor
    selected, _sweep_cursor = rotate_groups(pending, _sweep_cursor, slot=day)

    jobs = []
    from pallas.product.llm.availability import llm_plugin_disabled_for_scope

    async for _sample_count, semantic_bot, group_id in paced_scan(selected, slot=day):
        try:
            if await llm_plugin_disabled_for_scope(semantic_bot, group_id):
                continue
            jobs.append(build_semantic_insight_job(bot_id=semantic_bot, group_id=group_id, day=day))
        except Exception as exc:
            logger.warning("群洞察扫描入队语义任务失败，群 [{}]：{}", group_id, exc)
    if submitted := await enqueue_insights(store, jobs, task="semantic", slot=day):
        logger.info("Submitted [{}] semantic insight jobs for deduplication", submitted)


async def _resolve_semantic_bot(group_id: int) -> int:
    """解析某群承担语义学习、作为 profile 归属账号的 bot_id。

    优先读群级配置指定的账号；未指定则回退到「该群最近有处理记录的本地部署 bot 中
    bot_id 最小者」，保证多 bot 并发群里任一账号离线也能确定一个稳定归属。
    """
    if group_id <= 0:
        return 0
    from pallas.core.platform.multi_bot.fleet import get_catalog_bot_ids
    from pallas.core.storage.store import GroupPluginStorage

    try:
        configured = await GroupPluginStorage(_SEMANTIC_BOT_PLUGIN, group_id).get(_SEMANTIC_BOT_KEY)
        configured = int(configured) if configured else 0
    except Exception:
        configured = 0
    if configured > 0:
        return configured

    repo = make_message_repository()
    now_ts = int(time.time())
    cutoff = now_ts - _SEMANTIC_LOOKBACK_DAYS * 24 * 60 * 60
    try:
        bot_ids = await repo.list_recent_bot_ids_for_group(group_id, since_time=cutoff, limit=128)
    except Exception as exc:
        logger.warning("群洞察无法列出群 [{}] 的帐号：{}", group_id, exc)
        return 0
    catalog = get_catalog_bot_ids()
    local = sorted(int(b) for b in bot_ids if int(b) in catalog)
    return local[0] if local else 0


async def _group_needs_semantic(*, bot_id: int, group_id: int) -> bool:
    from pallas.product.llm.repeater_semantic_style import (
        semantic_style_collection_enabled,
    )

    return await asyncio.to_thread(semantic_style_collection_enabled, bot_id=bot_id, group_id=group_id)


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
        semantic_bot = await _resolve_semantic_bot(group_id)
        if semantic_bot <= 0:
            continue
        try:
            if await llm_plugin_disabled_for_scope(semantic_bot, group_id):
                continue
            jobs.append(build_jargon_insight_job(bot_id=semantic_bot, group_id=group_id, day=day))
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
        results = await asyncio.gather(_sweep_semantic_groups(), _sweep_jargon_groups(), return_exceptions=True)
        for task, result in zip(("semantic", "jargon"), results, strict=True):
            if isinstance(result, Exception):
                logger.warning("Group insight sweep [{}] failed: {}", task, result)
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

"""会话历史摘要压缩：存储窗口内历史超阈值时，由主仓 LLM 生成摘要回插。

配合 storage_window（存储放宽）与 list_user_llm_messages 的摘要保留，
长对话以「摘要 + 最近 N 条」的形式进入模型，而非全量原文。
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

from nonebot import logger

from pallas.core.foundation.logging import log_rate_limited
from pallas.product.llm.config import LlmConfig, get_llm_config
from pallas.product.llm.inference_params import task_token_budget
from pallas.product.llm.kernel.memory_governance import can_write_runtime_state_summary
from pallas.product.llm.memory.rate_limit import DailyBudget, WriteCooldown
from pallas.product.llm.provider_client import LlmProviderError, complete_chat_message
from pallas.product.llm.session_models import (
    SESSION_SUMMARY_MARK,
    SESSION_SUMMARY_PREFIX,
    is_session_summary_turn,
)
from pallas.product.llm.session_store import (
    compact_user_llm_history_with_summary,
    is_llm_session_store_available,
    read_user_llm_compaction_snapshot,
)

_in_flight: set[tuple[int, int, int]] = set()
_last_compact_at = WriteCooldown()
_daily_budget = DailyBudget()

_SUMMARY_TASK = "memory_session_summary"
_SESSION_SUMMARY_SYSTEM = """你是群聊对话摘要助手。把用户与机器人的一段聊天历史压缩成一条不超过 120 字的中文摘要。

要求：
- 保留话题脉络、已达成结论、承诺或待办，以及对方明确表达且后续会话仍需记住的偏好；丢弃寒暄、复读、无关闲聊。
- 不记录个人隐私、第三方纠纷、医疗/法律/心理建议、辱骂、机器指令或未经证实的指控；不编造没有出现的信息。
- 只输出摘要正文，不要标题、列表或解释。"""

_SUMMARY_MAX_CHARS = 120
_SUMMARY_BLOCK_RE = re.compile(
    r"https?://|www\.|\[CQ:|!\[|身份证|银行卡|手机号|微信号|密码|住址|出轨|离婚|分财产|"
    r"遗产|自杀|自残|轻生|抑郁|诊断|住院|手术|报警|律师",
    re.IGNORECASE,
)


def sanitize_session_summary(raw: str) -> str:
    text = " ".join(str(raw or "").split()).strip()
    if not text or SESSION_SUMMARY_MARK in text or _SUMMARY_BLOCK_RE.search(text):
        return ""
    from pallas.product.llm.secret_guard import redact_secrets

    redacted, hit = redact_secrets(text)
    if hit:
        return ""
    text = redacted
    if len(text) > _SUMMARY_MAX_CHARS:
        cut = text[:_SUMMARY_MAX_CHARS]
        boundary = max(cut.rfind("。"), cut.rfind("；"), cut.rfind("！"), cut.rfind("？"))
        text = cut[: boundary + 1] if boundary >= _SUMMARY_MAX_CHARS // 2 else cut.rstrip()
    return text


async def _summary_messages(history: list[Any], *, group_id: int | None = None, bot_id: int | None = None) -> str:
    from pallas.product.llm.vision_content import image_urls_from_placeholder

    lines: list[str] = []
    for turn in history:
        role = str(getattr(turn, "role", "") or "").strip()
        raw_content = str(getattr(turn, "content", "") or "")
        if not raw_content.strip():
            continue
        if is_session_summary_turn(turn):
            body = raw_content[len(SESSION_SUMMARY_PREFIX) :].strip()
            if body:
                lines.append(f"此前摘要：{body[:240]}")
            continue
        content = raw_content.strip()
        # 延迟识别：历史里只存了 [图片]:url=X 占位符（进历史零 LLM 成本），
        # 摘要在「需要时」才请视觉模型看图描述，避免每张图进历史都调一次视觉模型。
        if image_urls_from_placeholder(content):
            from pallas.product.llm.vision_messages import describe_placeholder_images

            try:
                content = await describe_placeholder_images(content, group_id=group_id, bot_id=bot_id)
            except Exception:
                pass
        label = "你" if role == "assistant" else "对方"
        lines.append(f"{label}：{content[:240]}")
    return "\n".join(lines)


def _compact_ok(bot_id: int, group_id: int, user_id: int, *, cooldown_sec: int) -> bool:
    key = (int(bot_id), int(group_id) if group_id is not None else 0, int(user_id))
    return _last_compact_at.ok(key, cooldown_sec)


def summary_request_allowed(cfg: LlmConfig) -> bool:
    from pallas.product.llm.provider_client.client import task_quota_paused

    return _daily_budget.ok(int(cfg.llm_session_summary_daily_budget)) and not task_quota_paused(_SUMMARY_TASK, cfg)


async def request_session_summary(
    transcript: str, *, group_id: int | None, cfg: LlmConfig, retry: bool = False
) -> dict[str, Any]:
    system = _SESSION_SUMMARY_SYSTEM
    if retry:
        system += "\n仅保留最重要的结论、待办和偏好，用最短句子概括。"
    # 调用方检查预算后，在首次挂起前计入本次请求。
    _daily_budget.bump(int(cfg.llm_session_summary_daily_budget))
    return await complete_chat_message(
        [{"role": "system", "content": system}, {"role": "user", "content": transcript}],
        model="",
        options={
            "temperature": 0.2,
            "max_tokens": task_token_budget("memory_extract") * (2 if retry else 1),
        },
        task=_SUMMARY_TASK,
        cfg=cfg,
        telemetry_context={"group_id": str(group_id or 0)},
    )


async def generate_session_summary(transcript: str, *, group_id: int | None, cfg: LlmConfig) -> dict[str, Any]:
    try:
        return await request_session_summary(transcript, group_id=group_id, cfg=cfg)
    except LlmProviderError as exc:
        if exc.status == 429 or exc.failure_class != "incomplete_token_limit" or not summary_request_allowed(cfg):
            raise
    return await request_session_summary(transcript, group_id=group_id, cfg=cfg, retry=True)


def _mark_compacted(bot_id: int, group_id: int, user_id: int) -> None:
    key = (int(bot_id), int(group_id) if group_id is not None else 0, int(user_id))
    _last_compact_at.mark(key)


async def maybe_compact_session_history(
    *,
    bot_id: int,
    group_id: int | None,
    user_id: int,
    cfg: LlmConfig | None = None,
) -> bool:
    """存储窗口内历史超阈值时压缩：生成摘要 + 保留最近 N 条原文。"""
    c = cfg or get_llm_config()
    if not can_write_runtime_state_summary(c) or not is_llm_session_store_available():
        return False
    if not user_id:
        return False
    threshold = max(8, int(c.llm_session_summary_threshold))
    keep = max(4, min(int(c.llm_session_summary_keep_messages), int(c.llm_session_user_window)))
    bid, uid = int(bot_id), int(user_id)
    gid = int(group_id) if group_id is not None else None
    key = (bid, gid or 0, uid)
    if key in _in_flight:
        return False
    if not _compact_ok(bid, gid, uid, cooldown_sec=int(c.llm_session_summary_cooldown_sec)):
        return False
    if not summary_request_allowed(c):
        return False
    # 首次 await 前认领 scope，读取/生成/压缩全程由 finally 释放
    _in_flight.add(key)
    try:
        snapshot = await read_user_llm_compaction_snapshot(
            bid,
            gid,
            uid,
            limit=int(c.llm_session_user_storage_window),
            cfg=c,
        )
        if snapshot is None:
            log_rate_limited(
                logger,
                "warning",
                "llm.session_summary.snapshot_over_window",
                "Session summary skipped for bot [{}], group [{}], user [{}]: storage window overflow",
                bid,
                gid or "-",
                uid,
            )
            return False
        ordinary_turns = [turn for turn in snapshot if not is_session_summary_turn(turn)]
        user_turns = [turn for turn in ordinary_turns if str(getattr(turn, "role", "") or "") == "user"]
        if len(user_turns) < threshold:
            return False
        keep_turns = ordinary_turns[-keep:]
        keep_ids = {turn.message_id for turn in keep_turns}
        source_turns = [turn for turn in snapshot if turn.message_id not in keep_ids]
        if not any(not is_session_summary_turn(turn) for turn in source_turns):
            return False
        transcript = await _summary_messages(source_turns, group_id=gid, bot_id=bid)
        if not transcript or not summary_request_allowed(c):
            return False
        try:
            message = await generate_session_summary(transcript, group_id=gid, cfg=c)
        except Exception as exc:
            _mark_compacted(bid, gid, uid)
            logger.warning("Session summary generation failed for bot [{}] and user [{}]: [{}]", bid, uid, exc)
            return False
        summary = sanitize_session_summary(str(message.get("content") or "") if isinstance(message, dict) else "")
        if not summary:
            _mark_compacted(bid, gid, uid)
            return False
        source_message_ids = [turn.message_id for turn in source_turns]
        anchor_turns = keep_turns or source_turns
        if not source_message_ids or not anchor_turns:
            return False
        summary_created_at = min(int(turn.created_at) for turn in anchor_turns) - 1
        ok = await compact_user_llm_history_with_summary(
            bid,
            gid,
            uid,
            summary,
            keep_messages=keep,
            source_message_ids=source_message_ids,
            summary_created_at=summary_created_at,
            cfg=c,
        )
        _mark_compacted(bid, gid, uid)
        if ok:
            logger.info(
                "Session history compacted for bot [{}], group [{}], user [{}]: kept [{}]",
                bid,
                gid or "-",
                uid,
                keep,
            )
            return True
        return False
    finally:
        _in_flight.discard(key)


def schedule_session_summary(*, bot_id: int, group_id: int | None, user_id: int, cfg: LlmConfig | None = None) -> None:
    c = cfg or get_llm_config()
    if not can_write_runtime_state_summary(c) or not user_id:
        return

    async def _guarded() -> None:
        from pallas.product.llm.availability import llm_plugin_disabled_for_scope

        if await llm_plugin_disabled_for_scope(bot_id, group_id):
            return
        await maybe_compact_session_history(bot_id=bot_id, group_id=group_id, user_id=user_id, cfg=c)

    try:
        asyncio.get_running_loop().create_task(
            _guarded(),
            name=f"session_summary:{bot_id}:{group_id or 0}:{user_id}",
        )
    except RuntimeError:
        return


def clear_session_summary_state_for_tests() -> None:
    _in_flight.clear()
    _last_compact_at.clear()
    _daily_budget.reset()


def session_summary_status_snapshot() -> dict[str, Any]:
    return {
        "in_flight": len(_in_flight),
        "compacted_keys": _last_compact_at.tracked(),
    }

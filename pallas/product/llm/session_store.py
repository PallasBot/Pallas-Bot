from __future__ import annotations

import asyncio
import hashlib
import time
from typing import TYPE_CHECKING

from nonebot import logger

from pallas.core.foundation.logging import log_rate_limited
from pallas.product.llm.behavior import infer_behavior_feedback
from pallas.product.llm.behavior_store import (
    behavior_run_public_dict,
    list_behavior_runs_for_session,
    settle_behavior_batch,
    update_behavior_run_annotation,
)
from pallas.product.llm.config import LlmConfig, get_llm_config
from pallas.product.llm.group_timeline import direct_topic_tokens, matches_direct_topic, time_anchor
from pallas.product.llm.kernel.memory_governance import can_read_runtime_state
from pallas.product.llm.message_guard import format_user_turn
from pallas.product.llm.models import ChatCompletionMessage
from pallas.product.llm.sender_identity import render_mentions
from pallas.product.llm.session_backend import resolve_session_backend, session_store_backend_ready
from pallas.product.llm.session_models import (
    ALLOWED_ROLES,
    SESSION_SUMMARY_PREFIX,
    LlmChatRole,
    LlmChatTurn,
    LlmHistorySessionDetail,
    LlmHistorySessionSummary,
    LlmSessionScope,
    LlmSessionSnapshotTurn,
    is_private_scope,
    is_session_summary_turn,
    normalize_group_scope,
)
from pallas.product.persona.prompt_guard import normalize_enum, sanitize_prompt_block, sanitize_prompt_literal

if TYPE_CHECKING:
    from collections.abc import Sequence

# Backward-compatible alias used by older imports/tests.
_ALLOWED_ROLES = ALLOWED_ROLES


def is_llm_session_store_available() -> bool:
    cfg = get_llm_config()
    return cfg.llm_session_enabled and session_store_backend_ready()


def user_ttl_seconds(group_id: int | None, cfg: LlmConfig | None = None) -> int:
    c = cfg or get_llm_config()
    if is_private_scope(group_id):
        return c.llm_session_private_ttl_sec
    return c.llm_session_user_ttl_sec


def session_scope(bot_id: int, group_id: int | None, user_id: int | None = None) -> LlmSessionScope:
    return LlmSessionScope(
        bot_id=int(bot_id),
        group_id=normalize_group_scope(group_id),
        user_id=int(user_id) if user_id is not None else None,
    )


def sanitize_stored_content(role: str, content: str, *, max_len: int) -> str:
    role_key = normalize_enum(role, ALLOWED_ROLES, "user")
    raw = content
    if role_key == "user":
        cfg = get_llm_config()
        if cfg.llm_session_strip_vision_enabled:
            from pallas.product.llm.vision_content import strip_vision_segments_for_history

            raw = strip_vision_segments_for_history(raw)
    from pallas.product.llm.secret_guard import redact_secrets

    if role_key == "assistant":
        safe = sanitize_prompt_literal(raw, max_len=max_len)
    else:
        safe = sanitize_prompt_block(raw, max_len=max_len)
    redacted, hit = redact_secrets(safe)
    return redacted if hit else safe


async def append_llm_message(
    bot_id: int,
    group_id: int | None,
    user_id: int,
    role: LlmChatRole,
    content: str,
) -> bool:
    if not is_llm_session_store_available():
        return False
    cfg = get_llm_config()
    role_key = normalize_enum(role, ALLOWED_ROLES, "user")
    raw_content = render_mentions(content, group_id)
    if role_key == "user" and cfg.llm_session_vision_describe_enabled:
        # 延迟识别：进历史时不调视觉模型，只把 [CQ:image,url=...] 换成保留 url 的占位符。
        # 摘要识图需要时再从占位符取 url → 查图片缓存 → 视觉模型描述。
        from pallas.product.llm.vision_content import placeholder_with_image_urls

        raw_content = placeholder_with_image_urls(raw_content)
    safe_content = sanitize_stored_content(role_key, raw_content, max_len=cfg.llm_session_max_content_len)
    if not safe_content:
        return False

    scope_gid = normalize_group_scope(group_id)
    ttl = user_ttl_seconds(scope_gid, cfg)
    return await resolve_session_backend().append_message(
        int(bot_id),
        scope_gid,
        int(user_id),
        role_key,  # type: ignore[arg-type]
        safe_content,
        ttl_sec=ttl,
        window=cfg.llm_session_user_storage_window,
    )


async def list_user_llm_messages(
    bot_id: int,
    group_id: int | None,
    user_id: int,
    *,
    limit: int | None = None,
    cfg: LlmConfig | None = None,
) -> list[LlmChatTurn]:
    if not is_llm_session_store_available():
        return []
    c = cfg or get_llm_config()
    scope_gid = normalize_group_scope(group_id)
    max_items = limit if limit is not None else c.llm_session_user_window
    max_items = max(1, int(max_items))
    ttl = user_ttl_seconds(scope_gid, c)
    turns = await resolve_session_backend().list_user_messages(
        int(bot_id),
        scope_gid,
        int(user_id),
        limit=max_items + 2,
        ttl_sec=ttl,
    )
    # 后端按旧→新升序返回；取最新尾部窗口。
    # 只优先保留真正的内部摘要回合；普通消息即使含相同标记也不抬升。
    summary_index = next(
        (i for i, turn in enumerate(turns) if is_session_summary_turn(turn)),
        None,
    )
    if summary_index is None:
        return turns[-max_items:]
    turns = list(turns)
    summary = turns.pop(summary_index)
    # 窗口 1 且摘要存在时只回摘要本身，避免 [-(max_items-1):] 退化为 [-0:] 全量兜出
    if max_items <= 1:
        return [summary]
    kept = turns[-(max_items - 1) :]
    return [summary, *kept]


async def read_user_llm_compaction_snapshot(
    bot_id: int,
    group_id: int | None,
    user_id: int,
    *,
    limit: int,
    cfg: LlmConfig | None = None,
) -> list[LlmSessionSnapshotTurn] | None:
    """读取压缩专用快照；超窗返回 None，不做可见窗口裁剪。"""
    if not is_llm_session_store_available():
        return []
    c = cfg or get_llm_config()
    scope_gid = normalize_group_scope(group_id)
    ttl = user_ttl_seconds(scope_gid, c)
    return await resolve_session_backend().read_user_compaction_snapshot(
        int(bot_id),
        scope_gid,
        int(user_id),
        limit=max(1, int(limit)),
        ttl_sec=ttl,
    )


async def list_group_ambient_messages(
    bot_id: int,
    group_id: int | None,
    *,
    limit: int | None = None,
    cfg: LlmConfig | None = None,
    cap_to_session_window: bool = True,
) -> list[LlmChatTurn]:
    if not is_llm_session_store_available():
        return []
    scope_gid = normalize_group_scope(group_id)
    if scope_gid == 0:
        return []
    c = cfg or get_llm_config()
    if not c.llm_session_group_ambient_enabled:
        return []
    max_items = limit if limit is not None else c.llm_session_group_window
    cap = c.llm_session_group_window if cap_to_session_window else max(1, int(c.llm_session_group_window), 100)
    max_items = max(1, min(max_items, cap))
    ttl = user_ttl_seconds(scope_gid, c)
    return await resolve_session_backend().list_group_ambient(
        int(bot_id),
        scope_gid,
        limit=max_items,
        ttl_sec=ttl,
    )


async def list_llm_messages(
    bot_id: int,
    group_id: int | None,
    *,
    limit: int | None = None,
    user_id: int | None = None,
) -> list[LlmChatTurn]:
    if user_id is not None:
        return await list_user_llm_messages(bot_id, group_id, int(user_id), limit=limit)
    return await list_group_ambient_messages(bot_id, group_id, limit=limit)


async def list_llm_history_sessions(
    *,
    bot_id: int | None = None,
    group_id: int | None = None,
    user_id: int | None = None,
    limit: int = 50,
) -> list[LlmHistorySessionSummary]:
    if not is_llm_session_store_available():
        return []

    max_items = max(1, min(int(limit), 200))
    return await resolve_session_backend().list_history_sessions(
        bot_id=int(bot_id) if bot_id is not None else None,
        group_id=normalize_group_scope(group_id) if group_id is not None else None,
        user_id=int(user_id) if user_id is not None else None,
        limit=max_items,
    )


async def get_llm_history_session_detail(
    *,
    bot_id: int,
    group_id: int | None,
    user_id: int,
    limit: int = 100,
) -> LlmHistorySessionDetail | None:
    turns = await list_user_llm_messages(
        int(bot_id),
        normalize_group_scope(group_id),
        int(user_id),
        limit=max(1, min(int(limit), 200)),
    )
    if not turns:
        return None
    ambient_turns = await list_group_ambient_messages(
        int(bot_id),
        normalize_group_scope(group_id),
        limit=50,
    )
    ambient_turns = [item for item in ambient_turns if int(item.user_id) != int(user_id)]
    summary_rows = await list_llm_history_sessions(
        bot_id=int(bot_id),
        group_id=normalize_group_scope(group_id),
        user_id=int(user_id),
        limit=1,
    )
    if not summary_rows:
        return None
    behavior_runs = await asyncio.to_thread(
        list_behavior_runs_for_session,
        bot_id=int(bot_id),
        group_id=normalize_group_scope(group_id),
        user_id=int(user_id),
        limit=50,
    )
    pending = {}
    now = int(time.time())
    for item in behavior_runs:
        if now - item.created_at < 90:
            continue
        outcome, payload = infer_behavior_feedback(run=item, turns=turns, ambient_turns=ambient_turns, now=now)
        if outcome is not None:
            pending[item.request_id] = outcome, payload
    updated = await asyncio.to_thread(settle_behavior_batch, pending)
    resolved_runs = [behavior_run_public_dict(updated.get(item.request_id, item)) for item in behavior_runs]
    return LlmHistorySessionDetail(
        session=summary_rows[0],
        turns=turns,
        behavior_runs=resolved_runs,
    )


async def update_llm_behavior_annotation(
    *,
    request_id: str,
    labels: list[str],
    final_outcome: str | None = None,
    disabled: bool | None = None,
):
    return update_behavior_run_annotation(
        request_id,
        labels=labels,
        final_outcome=final_outcome,
        disabled=disabled,
    )


def timed_turns(turns: list[LlmChatTurn]):
    now = int(time.time())
    for i, turn in enumerate(turns):
        following = turns[i + 1].created_at if i + 1 < len(turns) else now
        yield turn, time_anchor(turn.created_at, following)


def turn_to_completion_message(
    turn: LlmChatTurn, *, max_len: int, secrets: list[str] | None = None, anchor: str = ""
) -> ChatCompletionMessage | None:
    if turn.role == "assistant":
        content = sanitize_prompt_literal(render_mentions(turn.content, None), max_len=max_len - len(anchor))
        if not content:
            return None
        return ChatCompletionMessage(role="assistant", content=anchor + content)
    content = format_user_turn(anchor + turn.content, max_len=max_len, secrets=secrets)
    if not content:
        return None
    return ChatCompletionMessage(role="user", content=content)


def format_group_ambient_block(turns: list[LlmChatTurn], *, max_len: int) -> str:
    if not turns:
        return ""
    lines: list[str] = []
    for turn, anchor in timed_turns(turns):
        label = "你自己" if turn.role == "assistant" else "群友"
        line = sanitize_prompt_literal(f"{anchor}{label}：{render_mentions(turn.content, None)}", max_len=512)
        if line:
            lines.append(line)
    body = "\n".join(lines)
    return sanitize_prompt_block(f"【群环境摘录】\n{body}", max_len=max_len)


def format_group_ambient_block_with_snapshot(
    turns: list[LlmChatTurn],
    *,
    bot_id: int,
    group_id: int | None,
    max_len: int,
) -> tuple[str, list[dict[str, object]]]:
    if not turns:
        return "", []
    header = "【群环境摘录】"
    block = sanitize_prompt_block(header, max_len=max_len)
    if block != header:
        return block, []
    snapshot: list[dict[str, object]] = []
    scope = normalize_group_scope(group_id)
    labels: dict[int, int] = {}
    for turn, anchor in timed_turns(turns):
        raw = str(turn.content or "").strip()
        if turn.role == "assistant":
            label = "你自己"
        else:
            label = f"其他群友{labels.setdefault(turn.user_id, len(labels) + 1)}"
        prefix = f"{anchor}{label}："
        line = sanitize_prompt_literal(f"{prefix}{render_mentions(raw, group_id)}", max_len=512)
        if not line:
            continue
        text_hash = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        available = max_len - len(block) - 1
        if available <= 0:
            break
        rendered_line = line[:available].rstrip()
        if not rendered_line:
            break
        rendered_text = rendered_line[len(prefix) :]
        if rendered_text:
            snapshot.append({
                "turn_id": (
                    f"ambient:{int(bot_id)}:{scope}:{turn.role}:{int(turn.user_id)}:{int(turn.created_at)}:{text_hash}"
                ),
                "user_id": int(turn.user_id),
                "text_hash": text_hash,
                "text_preview": rendered_text[:120],
            })
        block = f"{block}\n{rendered_line}"
        if rendered_line != line:
            break
    return block, snapshot


async def build_llm_chat_messages(
    bot_id: int,
    group_id: int | None,
    user_id: int,
    current_user_text: str,
    *,
    cfg: LlmConfig | None = None,
    include_history: bool = True,
    history_limit: int | None = None,
    selected_history: list[LlmChatTurn] | None = None,
    group_target: bool = False,
    include_group_ambient: bool = True,
    ambient_turns_out: list[dict[str, object]] | None = None,
    ambient_message_token_out: list[str] | None = None,
) -> list[ChatCompletionMessage]:
    c = cfg or get_llm_config()
    messages: list[ChatCompletionMessage] = []

    ambient_block = ""
    include_history = include_history and can_read_runtime_state(c)
    if (
        include_history
        and include_group_ambient
        and not is_private_scope(group_id)
        and c.llm_session_group_ambient_enabled
    ):
        ambient = await list_group_ambient_messages(bot_id, group_id, cfg=c)
        ambient = [turn for turn in ambient if turn.user_id != int(user_id)]
        try:
            from pallas.product.llm.injection_feedback import filter_ambient_turns

            ambient = filter_ambient_turns(int(bot_id), normalize_group_scope(group_id), ambient)
        except Exception as exc:
            log_rate_limited(
                logger,
                "warning",
                "llm.injection_governance.ambient_filter_failed",
                "ambient injection governance filter failed for bot [{}] and group [{}]: [{}]",
                bot_id,
                normalize_group_scope(group_id),
                exc,
            )
        if group_target and ambient:
            topics = direct_topic_tokens(sanitize_prompt_block(current_user_text, max_len=c.user_message_max_len))
            if topics:
                ambient = [turn for turn in ambient if matches_direct_topic(topics, turn.content)]
        ambient_block, ambient_snapshot = format_group_ambient_block_with_snapshot(
            ambient,
            bot_id=bot_id,
            group_id=group_id,
            max_len=c.user_message_max_len,
        )

    history = []
    if include_history:
        history = selected_history
        if history is None:
            history = await list_user_llm_messages(bot_id, group_id, user_id, limit=history_limit, cfg=c)

    # 在最后一次 await 后取一次脱敏配置，仅用于本次同步组装。
    from pallas.product.llm.secret_guard import collect_secret_values

    secrets = collect_secret_values() if history or ambient_block else None
    if ambient_block:
        wrapped = format_user_turn(ambient_block, max_len=c.user_message_max_len, secrets=secrets)
        if wrapped:
            token_text = "\n".join(str(item["turn_id"]) for item in ambient_snapshot)
            ambient_token = f"ambient:{hashlib.sha256(token_text.encode()).hexdigest()}"
            messages.append(ChatCompletionMessage(role="user", content=wrapped, source_token=ambient_token))
            if ambient_turns_out is not None:
                ambient_turns_out.extend(ambient_snapshot)
            if ambient_message_token_out is not None:
                ambient_message_token_out.append(ambient_token)

    for turn, anchor in timed_turns(history):
        item = turn_to_completion_message(turn, max_len=c.llm_history_turn_max_len, secrets=secrets, anchor=anchor)
        if item is not None:
            messages.append(item)

    current = format_user_turn(
        current_user_text, max_len=c.user_message_max_len, group_target=group_target, secrets=secrets
    )
    if current:
        messages.append(ChatCompletionMessage(role="user", content=current))
    return messages


async def delete_mid_term_summary_message(bot_id: int, group_id: int | None, user_id: int, message_id: str) -> bool:
    if not is_llm_session_store_available():
        return False
    return await resolve_session_backend().delete_summary_message(
        int(bot_id),
        normalize_group_scope(group_id),
        int(user_id),
        str(message_id),
    )


async def clear_llm_messages(bot_id: int, group_id: int | None) -> int:
    if not is_llm_session_store_available():
        return 0
    scope_gid = normalize_group_scope(group_id)
    return await resolve_session_backend().clear_group(int(bot_id), scope_gid)


async def clear_user_llm_messages(bot_id: int, group_id: int | None, user_id: int) -> int:
    if not is_llm_session_store_available():
        return 0
    scope_gid = normalize_group_scope(group_id)
    return await resolve_session_backend().clear_user(int(bot_id), scope_gid, int(user_id))


async def compact_user_llm_history_with_summary(
    bot_id: int,
    group_id: int | None,
    user_id: int,
    summary: str,
    *,
    keep_messages: int,
    source_message_ids: Sequence[str] | None = None,
    summary_created_at: int | None = None,
    cfg: LlmConfig | None = None,
) -> bool:
    """传 source_message_ids 时走自动压缩的精确 ID 路径；不传时保留手工/回调旧语义。"""
    if not is_llm_session_store_available():
        return False
    c = cfg or get_llm_config()
    if source_message_ids is not None:
        source_ids = tuple(str(item) for item in source_message_ids)
        if not source_ids or summary_created_at is None:
            return False
        try:
            summary_anchor = int(summary_created_at)
        except (TypeError, ValueError):
            return False
    else:
        source_ids = None
        summary_anchor = None
    safe_summary = sanitize_prompt_block(summary, max_len=c.llm_session_max_content_len)
    if not safe_summary:
        return False
    scope_gid = normalize_group_scope(group_id)
    summary_content = sanitize_stored_content(
        "user",
        f"{SESSION_SUMMARY_PREFIX}{safe_summary}",
        max_len=c.llm_session_max_content_len,
    )
    if not summary_content or not summary_content.startswith(SESSION_SUMMARY_PREFIX):
        return False
    return await resolve_session_backend().compact_user_with_summary(
        int(bot_id),
        scope_gid,
        int(user_id),
        summary_content,
        keep_messages=keep_messages,
        source_message_ids=source_ids,
        summary_created_at=summary_anchor,
    )

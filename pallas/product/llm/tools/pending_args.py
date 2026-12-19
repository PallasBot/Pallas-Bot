"""按会话主体承接跨轮工具缺失参数。"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from threading import Lock
from typing import Any

_DRAFT_TTL_SEC = 600.0
_MAX_DRAFTS = 512
_lock = Lock()
_CANCEL_PHRASES = frozenset({
    "算了",
    "取消了",
    "取消",
    "取消吧",
    "取消掉",
    "取消提醒",
    "不用了",
    "不用了谢谢",
    "不用提醒",
    "不用提醒了",
    "不要了",
    "别提醒",
    "别提醒了",
    "不提醒了",
    "先不做",
    "先不用了",
    "暂时不用了",
    "不做了",
    "不弄了",
    "算了不用了",
    "算了不要了",
    "算了不弄了",
})
_CANCEL_PUNCT_RE = re.compile(r"[\s，,。.!！?？~～、；;：:]+")
_CONFIRM_PHRASES = frozenset({
    "确认",
    "确认吧",
    "确定",
    "确定吧",
    "确认执行",
    "执行",
    "同意",
    "同意执行",
    "可以",
    "可以的",
    "没问题",
    "好",
    "好的",
    "行",
    "行的",
    "嗯",
    "嗯嗯",
    "是的",
    "对",
    "就这样",
    "按这个来",
})


@dataclass(frozen=True, slots=True)
class PendingToolDraft:
    tool_name: str
    arguments: dict[str, Any]
    missing_required: tuple[str, ...]
    source_text: str
    last_error: str
    updated_at: float
    requires_confirmation: bool = False


_drafts: dict[tuple[int, int, int], PendingToolDraft] = {}
_media_dispatches: dict[tuple[int, int, int], tuple[float, str, str]] = {}
_MEDIA_CORRECTION = re.compile(r"^\s*(?:牛牛[，,\s]*)?(?:不对[，,\s]*)?(?:换成|改成|换一首|换首|换一张|换张|改为)")


def remember_media_dispatch(context: Any, name: str, arguments: dict[str, Any]) -> None:
    from pallas.product.llm.tools.patterns import MEDIA_REQUESTS

    scope = chat_scope_for_context(context)
    if not scope or name not in MEDIA_REQUESTS:
        return
    value = str(arguments.get("prompt" if name == "draw.image" else "song") or "").strip()
    with _lock:
        _media_dispatches.pop(scope, None)
        if value and len(value) <= 512:
            if len(_media_dispatches) >= _MAX_DRAFTS:
                _media_dispatches.pop(next(iter(_media_dispatches)))
            _media_dispatches[scope] = (time.monotonic() + 120, name, value)


def media_correction(bot_id: int, group_id: int | None, user_id: int, text: str) -> dict[str, str] | None:
    scope = chat_scope(bot_id, group_id, user_id)
    correction = _MEDIA_CORRECTION.match(text)
    if not scope or not correction:
        return None
    with _lock:
        row = _media_dispatches.get(scope)
        if not row or row[0] <= time.monotonic():
            _media_dispatches.pop(scope, None)
            return None
        if correction[0].endswith("首" if row[1] == "draw.image" else "张"):
            return None
        return {"tool": row[1], "previous": row[2]}


def chat_scope(bot_id: int, group_id: int | None, user_id: int) -> tuple[int, int, int] | None:
    if isinstance(bot_id, bool) or not isinstance(bot_id, int) or bot_id <= 0:
        return None
    if group_id is not None and (isinstance(group_id, bool) or not isinstance(group_id, int) or group_id < 0):
        return None
    if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id <= 0:
        return None
    return bot_id, 0 if group_id is None else group_id, user_id


def chat_scope_for_context(context: Any) -> tuple[int, int, int] | None:
    if context is None:
        return None
    return chat_scope(
        getattr(context, "bot_id", None),
        getattr(context, "group_id", None),
        getattr(context, "user_id", None),
    )


def pending_tool_draft(
    bot_id: int,
    group_id: int | None,
    user_id: int,
    *,
    now: float | None = None,
) -> PendingToolDraft | None:
    key = chat_scope(bot_id, group_id, user_id)
    if key is None:
        return None
    ts = time.monotonic() if now is None else float(now)
    with _lock:
        row = _drafts.get(key)
        if row is None:
            return None
        if ts - row.updated_at > _DRAFT_TTL_SEC:
            _drafts.pop(key, None)
            return None
        return PendingToolDraft(
            tool_name=row.tool_name,
            arguments=dict(row.arguments),
            missing_required=row.missing_required,
            source_text=row.source_text,
            last_error=row.last_error,
            updated_at=row.updated_at,
            requires_confirmation=row.requires_confirmation,
        )


def remember_pending_tool_draft(
    context: Any,
    tool_name: str,
    arguments: dict[str, Any] | None,
    *,
    missing_required: tuple[str, ...] | list[str],
    source_text: str = "",
    last_error: str = "",
    requires_confirmation: bool = False,
    now: float | None = None,
) -> PendingToolDraft | None:
    key = chat_scope_for_context(context)
    if key is None:
        return None
    name = str(tool_name or "").strip()
    if not name:
        return None
    ts = time.monotonic() if now is None else float(now)
    clean_args = dict(arguments or {})
    with _lock:
        existing = _drafts.get(key)
        if existing is not None and ts - existing.updated_at > _DRAFT_TTL_SEC:
            existing = None
        merged_args = dict(existing.arguments) if existing is not None and existing.tool_name == name else {}
        merged_args.update(clean_args)
        previous_source = existing.source_text if existing is not None and existing.tool_name == name else ""
        draft = PendingToolDraft(
            tool_name=name,
            arguments=merged_args,
            missing_required=tuple(str(item) for item in missing_required if str(item).strip()),
            source_text=(source_text or previous_source)[:300],
            last_error=str(last_error or "")[:200],
            updated_at=ts,
            requires_confirmation=bool(requires_confirmation),
        )
        if len(_drafts) >= _MAX_DRAFTS and key not in _drafts:
            _expire_and_trim_locked(ts)
        _drafts[key] = draft
        return draft


def merge_pending_tool_arguments(
    bot_id: int,
    group_id: int | None,
    user_id: int,
    tool_name: str,
    arguments: dict[str, Any] | None,
) -> tuple[dict[str, Any], bool]:
    draft = pending_tool_draft(bot_id, group_id, user_id)
    merged = dict(arguments or {})
    if draft is None or draft.tool_name != str(tool_name or "").strip():
        return merged, False
    return {**draft.arguments, **merged}, True


def clear_pending_tool_draft(
    bot_id: int,
    group_id: int | None,
    user_id: int,
    *,
    tool_name: str | None = None,
) -> bool:
    key = chat_scope(bot_id, group_id, user_id)
    if key is None:
        return False
    with _lock:
        row = _drafts.get(key)
        if row is None:
            return False
        if tool_name is not None and row.tool_name != str(tool_name or "").strip():
            return False
        _drafts.pop(key, None)
        return True


def is_cancel_followup_text(text: str) -> bool:
    normalized = _CANCEL_PUNCT_RE.sub("", str(text or "").strip())
    return bool(normalized) and normalized in _CANCEL_PHRASES


def is_confirm_followup_text(text: str) -> bool:
    normalized = _CANCEL_PUNCT_RE.sub("", str(text or "").strip())
    if not normalized or is_cancel_followup_text(text):
        return False
    for suffix in ("谢谢你", "谢谢", "一下", "吧", "啊", "呀", "了", "哦", "噢"):
        if normalized.endswith(suffix) and len(normalized) > len(suffix):
            normalized = normalized[: -len(suffix)]
            break
    return normalized in _CONFIRM_PHRASES


def clear_pending_tool_draft_for_text(bot_id: int, group_id: int | None, user_id: int, text: str) -> bool:
    from pallas.product.llm.tools.patterns import stopped_media_domain

    stopped = stopped_media_domain(text)
    cancel = is_cancel_followup_text(text)
    scope = chat_scope(bot_id, group_id, user_id)
    if scope and (stopped or cancel):
        with _lock:
            previous = _media_dispatches.get(scope)
            if previous and (cancel or previous[1].startswith(f"{stopped}.")):
                _media_dispatches.pop(scope)
    if stopped:
        draft = pending_tool_draft(bot_id, group_id, user_id)
        if draft and draft.tool_name.startswith(f"{stopped}."):
            return clear_pending_tool_draft(bot_id, group_id, user_id, tool_name=draft.tool_name)
        return False
    if not cancel:
        return False
    return clear_pending_tool_draft(bot_id, group_id, user_id)


def missing_required_arguments(spec: Any, arguments: dict[str, Any] | None) -> tuple[str, ...]:
    params = getattr(spec, "parameters", None)
    if not isinstance(params, dict):
        return ()
    required = params.get("required")
    if not isinstance(required, list):
        return ()
    values = arguments if isinstance(arguments, dict) else {}
    missing: list[str] = []
    for item in required:
        name = str(item or "").strip()
        if not name:
            continue
        value = values.get(name)
        if value is None or (isinstance(value, str) and not value.strip()):
            missing.append(name)
    return tuple(missing)


def pending_tool_payload(draft: PendingToolDraft | None) -> dict[str, Any] | None:
    if draft is None:
        return None
    return {
        "tool": draft.tool_name,
        "arguments": dict(draft.arguments),
        "missing_required": list(draft.missing_required),
        "source_text": draft.source_text,
        "last_error": draft.last_error,
        "requires_confirmation": draft.requires_confirmation,
    }


def _expire_and_trim_locked(now: float) -> None:
    expired = [key for key, row in _drafts.items() if now - row.updated_at > _DRAFT_TTL_SEC]
    for key in expired:
        _drafts.pop(key, None)
    if len(_drafts) < _MAX_DRAFTS:
        return
    oldest = sorted(_drafts, key=lambda key: _drafts[key].updated_at)
    for key in oldest[: len(_drafts) - _MAX_DRAFTS + 1]:
        _drafts.pop(key, None)


def clear_pending_tool_drafts_for_tests() -> None:
    with _lock:
        _drafts.clear()
        _media_dispatches.clear()

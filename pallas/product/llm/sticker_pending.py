"""本轮回复待发送的表情：工具选图后暂存，由投递链路在文字后发送。"""

from __future__ import annotations

import threading
import time

_TTL_SEC = 300.0
_MAX_ENTRIES = 256
_LOCK = threading.Lock()
_PENDING: dict[str, dict[str, object]] = {}


def _request_key(request_id: str) -> str:
    text = str(request_id or "").strip()
    return f"request:{text}" if text else ""


def _scope_key(bot_id: int, group_id: int | None, user_id: int) -> str:
    return f"scope:{int(bot_id or 0)}:{int(group_id or 0)}:{int(user_id or 0)}"


def _prune_locked(now: float) -> None:
    expired = [key for key, entry in _PENDING.items() if float(entry.get("expires_at") or 0) <= now]
    for key in expired:
        _PENDING.pop(key, None)
    while len(_PENDING) > _MAX_ENTRIES:
        oldest = min(_PENDING, key=lambda key: float(_PENDING[key].get("expires_at") or 0))
        _PENDING.pop(oldest, None)


def queue_pending_sticker(
    request_id: str,
    *,
    bot_id: int,
    group_id: int | None,
    user_id: int,
    content_hash: str,
    caption: str = "",
    intent: str = "",
) -> tuple[bool, dict[str, object]]:
    key = _request_key(request_id) or _scope_key(bot_id, group_id, user_id)
    now = time.time()
    with _LOCK:
        _prune_locked(now)
        existing = _PENDING.get(key)
        if existing is not None:
            return False, dict(existing)
        entry: dict[str, object] = {
            "content_hash": str(content_hash or ""),
            "caption": str(caption or "")[:160],
            "intent": str(intent or "")[:160],
            "bot_id": int(bot_id or 0),
            "group_id": int(group_id or 0),
            "user_id": int(user_id or 0),
            "created_at": now,
            "expires_at": now + _TTL_SEC,
        }
        _PENDING[key] = entry
        return True, dict(entry)


def _pop_key(key: str, now: float) -> dict[str, object] | None:
    if not key:
        return None
    entry = _PENDING.get(key)
    if entry is None or float(entry.get("expires_at") or 0) <= now:
        _PENDING.pop(key, None)
        return None
    _PENDING.pop(key, None)
    return dict(entry)


def pop_pending_sticker(
    request_id: str,
    *,
    bot_id: int = 0,
    group_id: int | None = None,
    user_id: int = 0,
) -> dict[str, object] | None:
    now = time.time()
    with _LOCK:
        _prune_locked(now)
        entry = _pop_key(_request_key(request_id), now)
        if entry is not None:
            return entry
        return _pop_key(_scope_key(bot_id, group_id, user_id), now)


def peek_pending_sticker(
    request_id: str,
    *,
    bot_id: int = 0,
    group_id: int | None = None,
    user_id: int = 0,
) -> dict[str, object] | None:
    now = time.time()
    with _LOCK:
        _prune_locked(now)
        entry = _PENDING.get(_request_key(request_id)) or _PENDING.get(_scope_key(bot_id, group_id, user_id))
        return dict(entry) if entry is not None else None


def clear_pending_sticker(
    request_id: str = "",
    *,
    bot_id: int = 0,
    group_id: int | None = None,
    user_id: int = 0,
) -> None:
    with _LOCK:
        if request_id:
            _PENDING.pop(_request_key(request_id), None)
        if bot_id or group_id or user_id:
            _PENDING.pop(_scope_key(bot_id, group_id, user_id), None)


def reset_pending_stickers_for_tests() -> None:
    with _LOCK:
        _PENDING.clear()

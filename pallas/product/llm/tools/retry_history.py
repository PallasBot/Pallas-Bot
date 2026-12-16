"""仅记录只读调用重试仍失败的次数，不保存参数或结果。"""

from __future__ import annotations

from threading import Lock
from time import monotonic
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .context import ToolInvokeContext

_WINDOW_SEC = 120
_MAX_KEYS = 2048
_lock = Lock()
_failures: dict[tuple[int, int, int, str], tuple[int, float]] = {}


def clear_retry_history() -> None:
    with _lock:
        _failures.clear()


def retry_skip_reason(context: ToolInvokeContext | None, name: str, result: dict, *, retried: bool) -> str:
    error = str(result.get("error") or "").lower()
    if not result.get("ok") and (error == "rate_limited" or "rate limit" in error):
        return "" if retried else "rate_limited"
    if context is None:
        return ""
    key = (context.bot_id, context.group_id or 0, context.user_id, name)
    with _lock:
        now = monotonic()
        count, expires = _failures.get(key, (0, 0))
        if result.get("ok"):
            _failures.pop(key, None)
            return ""
        if expires <= now:
            _failures.pop(key, None)
            count = 0
        if retried:
            if key not in _failures and len(_failures) >= _MAX_KEYS:
                _failures.pop(next(iter(_failures)))
            _failures[key] = (count + 1, now + _WINDOW_SEC)
        return "recent_failures" if not retried and count >= 2 else ""

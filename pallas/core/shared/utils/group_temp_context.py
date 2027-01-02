"""群临时会话上下文：SnowLuma 常只上报 sub_type=group 不带 group_id，用近期群消息推断。"""

from __future__ import annotations

import time
from collections import OrderedDict

# (bot_id, user_id) -> (group_id, monotonic_ts)
_recent_user_group: OrderedDict[tuple[str, str], tuple[int, float]] = OrderedDict()
_MAX_RECENT_USER_GROUP = 20_000
_last_recent_group_sweep = float("-inf")

DEFAULT_INFER_TTL_SEC = 6 * 3600


def record_user_group_activity(
    bot_id: str,
    user_id: str,
    group_id: int,
    *,
    now: float | None = None,
) -> None:
    global _last_recent_group_sweep
    gid = int(group_id)
    uid = str(user_id).strip()
    bid = str(bot_id).strip()
    if not bid or not uid or gid <= 0:
        return
    ts = time.monotonic() if now is None else float(now)
    if ts - _last_recent_group_sweep >= DEFAULT_INFER_TTL_SEC:
        cutoff = ts - DEFAULT_INFER_TTL_SEC
        for key in [key for key, (_, seen_at) in _recent_user_group.items() if seen_at < cutoff]:
            _recent_user_group.pop(key)
        _last_recent_group_sweep = ts
    key = (bid, uid)
    _recent_user_group[key] = (gid, ts)
    _recent_user_group.move_to_end(key)
    if len(_recent_user_group) > _MAX_RECENT_USER_GROUP:
        _recent_user_group.popitem(last=False)


def resolve_inferred_group_id(
    bot_id: str,
    user_id: str,
    *,
    ttl_sec: float = DEFAULT_INFER_TTL_SEC,
    now: float | None = None,
) -> int | None:
    bid = str(bot_id).strip()
    uid = str(user_id).strip()
    if not bid or not uid:
        return None
    entry = _recent_user_group.get((bid, uid))
    if entry is None:
        return None
    gid, ts = entry
    clock = time.monotonic() if now is None else float(now)
    if clock - ts > max(1.0, float(ttl_sec)):
        _recent_user_group.pop((bid, uid), None)
        return None
    return gid if gid > 0 else None


def clear_group_temp_context_for_tests() -> None:
    global _last_recent_group_sweep
    _last_recent_group_sweep = float("-inf")
    _recent_user_group.clear()

"""配置中启用的牛牛 QQ 集合。"""

from __future__ import annotations

import json
import threading

_lock = threading.RLock()
_cached: frozenset[int] | None = None
# 本进程已连过 WS、但 accounts.json 可能尚未刷新的 QQ
_session_connected: set[int] = set()


def _accounts_path():
    from pallas.core.platform.protocol_paths import protocol_accounts_path

    return protocol_accounts_path()


def invalidate_fleet_bot_cache() -> None:
    global _cached
    with _lock:
        _cached = None


def note_fleet_bot_session_connected(qq: int) -> None:
    """记录本进程新连接的牛牛，并刷新 fleet 缓存。"""
    global _cached
    with _lock:
        _session_connected.add(int(qq))
        _cached = None


def get_process_session_connected_ids() -> frozenset[int]:
    with _lock:
        return frozenset(_session_connected)


def get_catalog_bot_ids() -> frozenset[int]:
    """返回本进程已连接牛牛。"""
    from pallas.core.platform.multi_bot.connected_roster import connected_bot_ids

    return frozenset(connected_bot_ids())


def get_fleet_bot_ids() -> frozenset[int]:
    global _cached
    with _lock:
        if _cached is not None:
            return _cached
        _cached = frozenset(_load_fleet_bot_ids())
        return _cached


def fleet_bot_ids_contains(qq: int | str) -> bool:
    try:
        return int(qq) in get_fleet_bot_ids()
    except (TypeError, ValueError):
        return False


def get_enabled_protocol_bot_ids() -> frozenset[int]:
    """协议端 accounts.json 中 enabled 的 QQ。"""
    return frozenset(_load_enabled_account_qq())


def _load_fleet_bot_ids() -> set[int]:
    return _load_enabled_account_qq()


def _load_enabled_account_qq() -> set[int]:
    path = _accounts_path()
    if not path.is_file():
        return set()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return set()
    if not isinstance(raw, dict):
        return set()
    out: set[int] = set()
    for aid, acc in raw.items():
        if not isinstance(acc, dict):
            continue
        if acc.get("enabled") is False:
            continue
        qq = acc.get("qq") or acc.get("id") or aid
        if str(qq).isdigit():
            out.add(int(qq))
    return out

"""曾建立过 WS 连接的牛牛。"""

from __future__ import annotations


def note_bot_session_seen(qq: int) -> None:
    from pallas.core.platform.multi_bot.fleet import note_fleet_bot_session_connected

    note_fleet_bot_session_connected(int(qq))


def get_session_seen_bot_ids() -> frozenset[int]:
    """曾连 WS 且协议 enabled 的 QQ。"""
    from pallas.core.platform.multi_bot.fleet import get_enabled_protocol_bot_ids, get_process_session_connected_ids

    ids = set(get_process_session_connected_ids())
    enabled = get_enabled_protocol_bot_ids()
    if enabled:
        ids &= set(enabled)
    return frozenset(ids)

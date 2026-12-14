"""同群独占活动只读协调"""

from __future__ import annotations

from pallas.core.platform.shard.coord.group_activity import (
    get_group_activity_lock,
    session_live_by_flag,
)
from pallas.core.platform.shard.coord.group_gate import read_owned_gate_bot_id_sync


def coord_room_live(activity_namespace: str, group_id: int) -> bool:
    gid = int(group_id)
    lock = get_group_activity_lock(activity_namespace)
    return gid in lock.local_busy


def coord_session_active(
    activity_namespace: str,
    group_id: int,
    *,
    session_flag: str = "session_active",
) -> bool:
    if not coord_room_live(activity_namespace, group_id):
        return False
    data = get_group_activity_lock(activity_namespace).read(int(group_id))
    if not data:
        return False
    return session_live_by_flag(data, flag_key=session_flag)


def hosted_activity_live(
    *,
    activity_namespace: str,
    plugin_key: str,
    group_id: int,
) -> bool:
    if coord_room_live(activity_namespace, group_id):
        return True
    return read_owned_gate_bot_id_sync(plugin_key, int(group_id)) is not None

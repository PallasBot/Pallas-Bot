"""Bot 本机在线态与协议离线标记；分片在线列表保留兼容接口。"""

from __future__ import annotations

import asyncio
from typing import Any

_PROTOCOL_OFFLINE_QQS: set[int] = set()


def mark_protocol_bot_offline_sync(*, qq: int) -> None:
    """记录本机协议离线态，避免僵尸 WS 被误判为在线。"""
    _PROTOCOL_OFFLINE_QQS.add(int(qq))


def clear_protocol_bot_offline_sync(*, qq: int) -> None:
    _PROTOCOL_OFFLINE_QQS.discard(int(qq))


async def mark_protocol_bot_offline(qq: int) -> None:
    await asyncio.to_thread(mark_protocol_bot_offline_sync, qq=int(qq))


async def clear_protocol_bot_offline(qq: int) -> None:
    await asyncio.to_thread(clear_protocol_bot_offline_sync, qq=int(qq))


async def close_local_bot_connection(qq: int) -> bool:
    """主动关闭本进程 WS，触发 on_bot_disconnect。"""
    from nonebot import get_bots

    key = str(int(qq))
    bot = get_bots().get(key)
    if bot is None:
        return False
    try:
        adapter = getattr(bot, "adapter", None)
        connections = getattr(adapter, "connections", None)
        if not isinstance(connections, dict):
            return False
        websocket = connections.get(key)
        if websocket is None:
            return False
        await websocket.close(4000, "protocol offline")
        return True
    except Exception:
        return False


def read_presence_bots() -> dict[str, dict[str, Any]]:
    return {}


def get_cluster_online_bot_ids() -> frozenset[int]:
    return frozenset()


def count_connected_bots_for_reporting() -> int:
    """与控制台 /bots、社区统计心跳的 online_bots 口径一致。"""
    from nonebot import get_bots

    return len(get_bots())


def pick_local_query_bot():
    """用最小 QQ 的 Bot 查群成员。"""
    from nonebot import get_bots

    from pallas.core.platform.shard.local_representative import local_worker_representative_bot_id

    rep = local_worker_representative_bot_id()
    bots = get_bots()
    if rep is not None and str(rep) in bots:
        return bots[str(rep)]
    if not bots:
        return None
    return next(iter(bots.values()))


def bot_has_local_connection(qq: int) -> bool:
    from nonebot import get_bots

    return str(int(qq)) in get_bots()


def bot_has_cluster_connection(qq: int) -> bool:
    """本机已连接且未被健康隔离。"""
    bid = int(qq)
    from pallas.core.platform.shard.presence_health import health_quarantine_qq_ids

    if bid in health_quarantine_qq_ids():
        return False
    if bot_has_local_connection(bid):
        return True
    return False

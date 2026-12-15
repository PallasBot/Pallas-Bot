"""Legacy plugin context API; the runtime now always runs unified."""

from __future__ import annotations

from pallas.core.platform.shard.local_representative import (
    is_local_worker_representative,
    local_worker_representative_bot_id,
)
from pallas.core.platform.shard.registry.config import BotRole

__all__ = [
    "BotRole",
    "is_hub",
    "is_local_representative",
    "is_sharded_hub",
    "is_sharded_worker",
    "is_unified",
    "is_unified_role",
    "is_worker",
    "local_representative_bot_id",
    "role",
    "shard_id",
    "sharding_active",
]


def sharding_active() -> bool:
    return False


def role() -> BotRole:
    return "unified"


def shard_id() -> int:
    return 0


def is_unified() -> bool:
    return True


def is_unified_role() -> bool:
    return True


def is_hub() -> bool:
    return False


def is_sharded_hub() -> bool:
    return False


def is_worker() -> bool:
    return False


def is_sharded_worker() -> bool:
    return False


def local_representative_bot_id() -> int | None:
    return local_worker_representative_bot_id()


def is_local_representative(bot_id: int) -> bool:
    return is_local_worker_representative(bot_id)

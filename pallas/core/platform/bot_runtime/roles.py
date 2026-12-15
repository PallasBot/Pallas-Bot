"""进程角色与插件加载名单。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pallas.core.platform.shard import context as shard_ctx

if TYPE_CHECKING:
    from pallas.core.platform.shard.registry.config import BotRole

UNIFIED_SKIP_PLUGIN_NAMES: frozenset[str] = frozenset({
    "relogin_forward",
    "maa_hub",
})

UNIFIED_CATALOG_HIDDEN_PLUGIN_NAMES: frozenset[str] = frozenset({
    *UNIFIED_SKIP_PLUGIN_NAMES,
    "ingress_gate",
    "pallas_console_metrics",
})


def bot_role() -> BotRole:
    return shard_ctx.role()


def is_sharding_active() -> bool:
    return shard_ctx.sharding_active()


def is_unified_role() -> bool:
    return shard_ctx.is_unified_role()


def is_hub_role() -> bool:
    return shard_ctx.is_sharded_hub()


def is_sharded_hub() -> bool:
    return shard_ctx.is_sharded_hub()


def is_sharded_worker() -> bool:
    return shard_ctx.is_sharded_worker()


def unified_skip_plugin_names() -> frozenset[str]:
    return UNIFIED_SKIP_PLUGIN_NAMES


def unified_catalog_hidden_plugin_names() -> frozenset[str]:
    return UNIFIED_CATALOG_HIDDEN_PLUGIN_NAMES

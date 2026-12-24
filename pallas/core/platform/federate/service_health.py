"""部署级命令服务探活；不在消息入站路径请求服务。"""

from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass

from pallas.core.foundation.command_prefix import matches_command_prefix

_MAX_PREFIXES = 256
_STATES = frozenset({"available", "unavailable", "unknown"})


@dataclass(frozen=True, slots=True)
class CommandServiceHealth:
    prefixes: tuple[str, ...]
    state: str
    checked_at: float

    def fresh(self, max_age_sec: float, *, now: float | None = None) -> bool:
        age = (time.time() if now is None else now) - self.checked_at
        return -5 <= age <= max_age_sec

    def covers(self, plain: str) -> bool:
        return any(matches_command_prefix(plain, prefix) for prefix in self.prefixes)

    def payload(self) -> dict[str, object]:
        return {"prefixes": list(self.prefixes), "state": self.state, "checked_at": self.checked_at}


def parse_command_service_health(raw: object) -> CommandServiceHealth | None:
    if not isinstance(raw, dict):
        return None
    prefixes, state, checked_at = raw.get("prefixes"), raw.get("state"), raw.get("checked_at")
    if not isinstance(prefixes, list) or len(prefixes) > _MAX_PREFIXES:
        return None
    if not isinstance(state, str) or state not in _STATES:
        return None
    if (
        isinstance(checked_at, bool)
        or not isinstance(checked_at, (int, float))
        or not 0 <= checked_at <= 1e12
        or not math.isfinite(checked_at)
    ):
        return None
    if not all(isinstance(prefix, str) and 2 <= len(prefix) <= 128 and prefix == prefix.strip() for prefix in prefixes):
        return None
    return CommandServiceHealth(tuple(dict.fromkeys(prefixes)), state, float(checked_at))


async def probe_local_sing_command_health() -> CommandServiceHealth | None:
    """新唱歌/点歌命令依赖本部署的实际媒体网关；续唱等依赖旧任务状态，不迁移。"""
    from pallas.core.platform.plugin_runtime.resolve import import_plugin_submodule, loaded_plugin_module_prefix

    if loaded_plugin_module_prefix("sing") is None:
        return None
    try:
        config = import_plugin_submodule("sing", "config")
        cfg = config.get_sing_config()
        prefixes = tuple(
            prefix
            for prefix in config.build_sing_command_prefixes(cfg.sing_speakers)
            if prefix.endswith(("唱歌", "点歌"))
        )[:_MAX_PREFIXES]
    except Exception:
        return None
    if not prefixes:
        return None
    if not cfg.sing_enable:
        return CommandServiceHealth(prefixes, "unavailable", time.time())

    state = "unknown"
    try:
        from pallas.product.service_gateways.media_probe import probe_sing_server

        # 已有探活覆盖插件实际 URL、/health 和带鉴权的媒体任务 runtime。
        results = await asyncio.wait_for(probe_sing_server(cfg=cfg, timeout_sec=2.0), timeout=8.0)
        if any(not row.ok or row.circuit_state == "open" for row in results):
            state = "unavailable"
        elif len(results) >= 2 and all(row.health_state == "healthy" for row in results):
            state = "available"
    except Exception:
        pass
    return CommandServiceHealth(prefixes, state, time.time())

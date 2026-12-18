"""Read-only evidence from the currently loaded media plugin's actual route helpers."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING, Literal

from pallas.console.webui.plugin_registry import loaded_extra_plugin_ids
from pallas.core.platform.ai_callback.media_origin import media_submit_origin
from pallas.core.platform.plugin_runtime.plugin_identity import plugin_identity

if TYPE_CHECKING:
    from pallas.console.webui.media_readiness import MediaReadinessCheck


def plugin_effective_connection_checks(expected_base: str) -> dict[str, MediaReadinessCheck]:
    """Compare the actual direct-submit destinations without importing or changing plugins."""
    from pallas.console.webui.media_readiness import check

    expected = media_submit_origin(expected_base)
    loaded = set(loaded_extra_plugin_ids(["sing", "tts"]))

    def row(status: Literal["ok", "missing", "failed", "unknown"], reason: str) -> MediaReadinessCheck:
        return check("plugin_connection", "插件连接", status, reason, "configure_runtime")

    results = {}
    for capability in ("sing", "tts", "request", "play"):
        plugin = "tts" if capability == "tts" else "sing"
        if plugin not in loaded or expected is None:
            results[capability] = row("unknown", "尚无已加载插件的实际连接证据")
            continue
        try:
            prefix = plugin_identity(plugin).pip_module_prefix
            module = sys.modules.get(f"{prefix}.config") if prefix else None
            if module is None:
                raise RuntimeError
            cfg = getattr(module, f"get_{plugin}_config")()
            actual = media_submit_origin(getattr(module, f"{plugin}_server_url")(cfg))
            endpoint = getattr(cfg, f"{capability}_endpoint")
            if not isinstance(endpoint, str):
                raise ValueError
            if plugin == "tts":
                if cfg.tts_route == "cloud":
                    results[capability] = row("failed", "插件未使用媒体服务直连模式")
                    continue
                if cfg.tts_route != "sidecar":
                    raise ValueError
                endpoint = endpoint.strip() or "/v1/tts"
                if not endpoint.startswith("/"):
                    endpoint = f"/{endpoint}"
                endpoint = endpoint.rstrip("/")
        except (KeyError, AttributeError, RuntimeError, TypeError, ValueError):
            results[capability] = row("unknown", "无法确认当前插件的实际连接配置")
            continue
        if actual is None:
            results[capability] = row("unknown", "插件服务地址无法验证")
        elif actual != expected:
            results[capability] = row("failed", "插件实际连接与当前媒体服务不一致")
        elif endpoint not in (f"/api/{capability}", f"/v1/{capability}"):
            results[capability] = row("unknown", "插件使用了未验证的提交路径")
        else:
            results[capability] = row("ok", "插件直连地址及提交路径与当前媒体服务一致")
    return results

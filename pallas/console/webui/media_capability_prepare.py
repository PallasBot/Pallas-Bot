"""Explicitly prepare the shared official extension; report selected assets without writing them."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pallas.console.cli.ai_install import forbid_ai_clone
from pallas.console.cli.ai_ops import managed_ai_root, resolve_ai_repo_root
from pallas.console.cli.ai_supervisor import is_managed_ai_root
from pallas.console.cli.extension_ops import install_official_extension_with_options
from pallas.console.webui.extension_install import pip_package_installed, webui_extension_install_enabled
from pallas.console.webui.media_readiness import plugin_snapshot
from pallas.console.webui.plugin_store_job_progress import get_active_plugin_store_job
from pallas.product.llm.media_assets import fetch_media_assets_status

if TYPE_CHECKING:
    from pallas.console.webui.ai_install_progress import AiInstallJob

MediaCapability = Literal["sing", "tts", "request", "play"]
_REQUIRED_ASSETS: dict[MediaCapability, tuple[str, ...]] = {
    "sing": ("sing_pallas", "sing_pretrain"),
    "tts": ("tts",),
    "request": (),
    "play": (),
}
_PACKAGE = "pallas-plugin-ai-media"


def _managed_root_matches(expected: Path) -> bool:
    root = resolve_ai_repo_root()
    return (
        not forbid_ai_clone()
        and root is not None
        and root.resolve() == expected.resolve()
        and root.resolve() == managed_ai_root().resolve()
        and is_managed_ai_root(root)
    )


async def prepare_media_capabilities(job: AiInstallJob, selected: list[MediaCapability]) -> None:
    chosen = list(dict.fromkeys(selected))
    required = list(dict.fromkeys(asset for cap in chosen for asset in _REQUIRED_ASSETS[cap]))
    outcome: dict[str, Any] = {
        "selected": chosen,
        "required_assets": required,
        "missing_assets": [],
        "unknown_assets": required.copy(),
        "download_allowed": False,
        "download_started": False,
        "extension_state": "not_checked",
        "restart_required": False,
        "capability_verified": False,
        "checks": {},
    }
    job.result = {**(job.result or {}), "capability_preparation": outcome}
    job.push("running", "核对所选媒体能力…", step="capabilities", progress_percent=97)
    expected = Path(str(job.result.get("ai_root") or "."))
    if not await asyncio.to_thread(_managed_root_matches, expected):
        job.push("failed", error="仅受控本机服务允许准备媒体扩展", result=job.result)
        return
    # Assets are reported from the authenticated runtime, not inferred from a completed bootstrap.
    status = await fetch_media_assets_status()
    rows = status.get("assets") or {} if status.get("ok") is True else {}
    outcome["missing_assets"] = (
        [asset for asset in required if isinstance(rows.get(asset), dict) and rows[asset].get("ready") is False]
        if isinstance(rows, dict)
        else []
    )
    outcome["unknown_assets"] = (
        [
            asset
            for asset in required
            if not isinstance(rows.get(asset), dict) or not isinstance(rows[asset].get("ready"), bool)
        ]
        if isinstance(rows, dict)
        else required.copy()
    )
    outcome["download_allowed"] = status.get("ok") is True and status.get("download_allowed") is True
    # Existing API has no download/delete mutual exclusion. Never initiate a concurrent write.
    installed = pip_package_installed(_PACKAGE)
    if not installed:
        if not webui_extension_install_enabled() or get_active_plugin_store_job() is not None:
            outcome["extension_state"] = "install_blocked"
            job.push("failed", error="当前无法安装官方媒体扩展；请等待插件任务完成或手动安装", result=job.result)
            return
        job.push("running", "准备官方媒体扩展（不重启 Bot）…", step="capabilities", progress_percent=98)
        try:
            result = await install_official_extension_with_options(_PACKAGE, restart=False)
        except Exception:
            outcome["extension_state"] = "install_failed"
            job.push("failed", error="官方媒体扩展安装失败；请检查插件安装环境后重试", result=job.result)
            return
        if result.get("pip_installed") is not True:
            outcome["extension_state"] = "install_failed"
            job.push("failed", error="未确认官方媒体扩展已安装", result=job.result)
            return
        outcome["restart_required"] = bool(result.get("needs_restart"))
    checks, _ = await asyncio.to_thread(plugin_snapshot)
    outcome["checks"] = {cap: checks["tts" if cap == "tts" else "sing"].model_dump() for cap in chosen}
    selected_checks = [checks["tts" if cap == "tts" else "sing"] for cap in chosen]
    if any(row.status != "ok" and "尚未加载" in row.reason for row in selected_checks):
        outcome["restart_required"] = True
    outcome["extension_state"] = (
        "restart_required"
        if outcome["restart_required"]
        else "enabled"
        if all(row.status == "ok" for row in selected_checks)
        else "pending_enable"
        if all(row.status == "ok" or row.action in {"enable_sing", "enable_tts"} for row in selected_checks)
        else "check_required"
    )
    job.message = "扩展准备已结束；请按清单补齐模型、启用插件及核对运行状态"

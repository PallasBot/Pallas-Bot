"""Read-only media readiness and installation preflight.

A healthy HTTP endpoint alone is not proof that media tasks can be executed.
Report unavailable evidence as unknown, especially for remote workers.
"""

from __future__ import annotations

import asyncio
import hmac
import platform
import shutil
import socket
import sys
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel

from pallas.console.cli.ai_callback_settings import read_ai_env_key
from pallas.console.cli.ai_ops import managed_ai_root, resolve_ai_repo_root
from pallas.console.cli.ai_supervisor import (
    ai_runtime_status,
    is_loopback_host,
    probe_ai_health_at,
    resolve_ai_listen_port,
    resolve_configured_ai_endpoint,
    running_in_docker,
)
from pallas.console.cli.process_util import resolve_bash
from pallas.console.webui.extension_install import pip_package_installed, webui_extension_install_enabled
from pallas.console.webui.plugin_registry import loaded_extra_plugin_ids
from pallas.core.platform.ai_callback.ai_bearer import resolve_ai_bearer_token
from pallas.core.platform.plugin_runtime.plugin_identity import plugin_identity
from pallas.product.llm.media_assets import ai_media_assets_base, fetch_media_assets_status, media_asset_request

if TYPE_CHECKING:
    from pathlib import Path


class MediaReadinessCheck(BaseModel):
    id: str
    label: str
    status: Literal["ok", "missing", "failed", "unknown"]
    reason: str
    required: bool = True
    action: str | None = None


class MediaCapabilityReadiness(BaseModel):
    id: Literal["sing", "tts", "request", "play"]
    label: str
    state: Literal["ready", "missing", "stopped", "error", "unknown"]
    checks: list[MediaReadinessCheck]


class MediaReadinessData(BaseModel):
    mode: Literal["local", "connect"]
    capability_preparation_supported: bool = True
    capabilities: list[MediaCapabilityReadiness]
    preflight: list[MediaReadinessCheck]


def check(
    key: str,
    label: str,
    status: Literal["ok", "missing", "failed", "unknown"],
    reason: str,
    action: str | None = None,
    *,
    required: bool = True,
) -> MediaReadinessCheck:
    return MediaReadinessCheck(
        id=key, label=label, status=status, reason=reason, required=required, action=action if status != "ok" else None
    )


def local_preflight(root: Path | None, connect: bool, health_ok: bool) -> list[MediaReadinessCheck]:
    rows = [
        check("platform", "系统架构", "ok", f"{platform.system()} / {platform.machine()}", required=False),
    ]
    if connect:
        rows.append(check("deployment", "部署方式", "ok", "连接已有服务；运行时由宿主机或远端维护", required=False))
        return rows
    # These are observed facts only. No auto-install/bootstrap execution.
    for key, label, present, required in (
        ("git", "运行时源码获取工具", shutil.which("git") is not None, root is None),
        ("uv", "Python 依赖管理器", shutil.which("uv") is not None, True),
        ("bash", "运行时脚本", resolve_bash() is not None, True),
        ("ffmpeg", "音频处理工具", shutil.which("ffmpeg") is not None, False),
    ):
        rows.append(
            check(
                key,
                label,
                "ok" if present else "missing",
                "已检测到" if present else "当前 PATH 未检测到",
                "configure_runtime",
                required=required,
            )
        )
    target = root or managed_ai_root()
    while not target.exists() and target != target.parent:
        target = target.parent
    try:
        free = shutil.disk_usage(target).free
        # No invented minimum without the release/asset manifest.
        rows.append(
            check(
                "disk",
                "可用空间",
                "unknown" if free else "failed",
                f"剩余 {free / (1024**3):.1f} GiB；尚无完整安装包容量清单",
                "configure_runtime",
                required=False,
            )
        )
    except OSError:
        rows.append(check("disk", "可用空间", "unknown", "无法读取目标存储空间", required=False))
    rows.extend((
        check(
            "gpu",
            "GPU",
            "unknown",
            "已检测到 NVIDIA 工具；驱动、兼容版本和显存尚需确认"
            if shutil.which("nvidia-smi")
            else "未检测到 NVIDIA 工具；可使用 CPU",
            "configure_runtime",
            required=False,
        ),
        check("network", "网络与镜像", "unknown", "未试下载发行包或模型；不自动判定可下载", required=False),
        local_port_check(root, health_ok),
    ))
    return rows


def local_port_check(root: Path | None, health_ok: bool) -> MediaReadinessCheck:
    if health_ok:
        return check("port", "服务端口", "ok", "现有服务可达", required=False)
    port = resolve_ai_listen_port(root)
    if not 1 <= port <= 65535:
        return check("port", "服务端口", "failed", "媒体服务端口无效", "configure_runtime")
    try:
        # TCP connect only: no binding/reservation, no arbitrary host scanning.
        with socket.create_connection(("127.0.0.1", port), timeout=0.4):
            return check("port", "服务端口", "failed", "端口已有监听，但媒体健康检查未通过", "configure_runtime")
    except ConnectionRefusedError:
        return check("port", "服务端口", "ok", "未检测到本地回环监听；未预留端口")
    except OSError:
        return check("port", "服务端口", "unknown", "未能确认监听状态", "configure_runtime", required=False)


def installation_prerequisites(action: str) -> list[MediaReadinessCheck]:
    """Known prerequisites only; report the exact missing tool before download starts."""
    root = resolve_ai_repo_root()
    needs_git = action == "update" or (root is None and action in ("clone", "clone_and_bootstrap"))
    needs_bootstrap = action != "clone"
    rows = []
    for key, label, present, required in (
        ("git", "运行时源码获取工具", shutil.which("git") is not None, needs_git),
        ("uv", "Python 依赖管理器", shutil.which("uv") is not None, needs_bootstrap),
        ("bash", "运行时脚本", resolve_bash() is not None, needs_bootstrap),
    ):
        if required:
            rows.append(
                check(
                    key,
                    label,
                    "ok" if present else "missing",
                    "已检测到" if present else "安装前需补齐此工具",
                    "configure_runtime",
                )
            )
    return rows


def runtime_snapshot() -> tuple[bool, Path | None, dict[str, Any]]:
    root = resolve_ai_repo_root()
    host, port = resolve_configured_ai_endpoint()
    connect = running_in_docker() or not is_loopback_host(host)
    if root is not None and not connect:
        runtime = ai_runtime_status(ai_root=root)
    else:
        runtime = {"health": probe_ai_health_at(host, port), "services": {}, "callback": {}}
        # A separately managed service responding on localhost is still connection mode.
        connect = connect or bool(runtime["health"].get("ok"))
        root = None
    return connect, root, runtime


def plugin_snapshot() -> tuple[dict[str, MediaReadinessCheck], str | None]:
    loaded = set(loaded_extra_plugin_ids(["sing", "tts"]))
    installed = pip_package_installed("pallas-plugin-ai-media")
    checks = {}
    plugin_token = None
    for capability, label in (("sing", "唱歌"), ("tts", "牛牛说")):
        if capability not in loaded:
            action = "install_extension" if not installed and webui_extension_install_enabled() else "configure_runtime"
            checks[capability] = check(
                "extension",
                "Bot 插件",
                "missing",
                f"{label}插件已安装但尚未加载" if installed else f"未安装或加载{label}官方插件",
                action,
            )
            continue
        try:
            prefix = plugin_identity(capability).pip_module_prefix
            module = sys.modules.get(f"{prefix}.config") if prefix else None
            if module is None:
                raise RuntimeError("plugin config not loaded")
            cfg = getattr(module, f"get_{capability}_config")()
            enabled = getattr(cfg, f"{capability}_enable")
            checks[capability] = check(
                "extension",
                "Bot 插件",
                "ok" if enabled else "missing",
                "插件已加载并启用" if enabled else f"插件已加载；尚未启用{label}",
                f"enable_{capability}",
            )
        except (KeyError, AttributeError, RuntimeError, ValueError):
            checks[capability] = check("extension", "Bot 插件", "unknown", "无法核验插件运行配置")
    # Read the existing loaded configuration; never import a plugin as a side effect of a status request.
    try:
        tts_prefix = plugin_identity("tts").pip_module_prefix
        tts_module = sys.modules.get(f"{tts_prefix}.config") if tts_prefix else None
        if tts_module is not None:
            plugin_token = str(tts_module.tts_auth_headers().get("Authorization", "")).removeprefix("Bearer ").strip()
    except (KeyError, AttributeError, RuntimeError, ValueError):
        pass
    return checks, plugin_token


def redis_snapshot(root: Path | None) -> MediaReadinessCheck:
    if root is None or not (root / ".env").is_file():
        return check("redis", "任务队列", "unknown", "尚无本地队列连接配置，或由远端部署维护", "configure_runtime")
    # Only this configured runtime's broker is probed; never expose URL or auth errors.
    try:
        import redis

        url = read_ai_env_key(root, "REDIS_URL", "redis://127.0.0.1:6379/0")
        with redis.Redis.from_url(url, socket_connect_timeout=1, socket_timeout=1) as client:
            ok = client.ping() is True
        return check(
            "redis",
            "任务队列",
            "ok" if ok else "failed",
            "队列响应正常" if ok else "队列未返回预期响应",
            "configure_runtime",
        )
    except Exception:
        return check("redis", "任务队列", "failed", "队列连接检查失败", "configure_runtime")


def worker_check(root: Path | None, runtime: dict[str, Any], worker: str) -> MediaReadinessCheck:
    if root is None:
        return check(f"{worker}_worker", "执行进程", "unknown", "远端执行进程尚无独立探活结果")
    running = (runtime.get("services") or {}).get(worker, {}).get("running")
    if running is True:
        return check(f"{worker}_worker", "执行进程", "unknown", "本地托管进程存在；尚未确认执行队列可消费")
    return check(
        f"{worker}_worker",
        "执行进程",
        "failed" if running is False else "unknown",
        "未检测到运行中的执行进程",
        "start_runtime",
    )


def callback_check(root: Path | None, runtime: dict[str, Any]) -> MediaReadinessCheck:
    if root is None:
        return check("callback", "结果回调", "unknown", "远端回调地址及可达性尚无独立探活结果")
    callback = runtime.get("callback") or {}
    if callback.get("aligned") is False:
        return check("callback", "结果回调", "failed", "本地回调地址与 Bot 监听配置不一致", "align_callback")
    probe = callback.get("probe") or {}
    if probe.get("ok") is True and callback.get("aligned") is True:
        return check("callback", "结果回调", "unknown", "本地回调地址已对齐且 Bot 健康接口可达；尚未确认回调鉴权")
    if probe.get("ok") is False:
        return check("callback", "结果回调", "failed", "Bot 健康接口未通过回调地址探测", "align_callback")
    return check("callback", "结果回调", "unknown", "回调地址未完成探测", "align_callback")


def token_check(assets: dict[str, Any], plugin_token: str | None, bot_token: str) -> MediaReadinessCheck:
    if not bot_token:
        return check("token", "接口鉴权", "missing", "Bot 尚无媒体服务 Bearer 配置", "configure_token")
    if plugin_token is not None and (
        not plugin_token or not hmac.compare_digest(plugin_token.encode(), bot_token.encode())
    ):
        return check("token", "接口鉴权", "failed", "插件提交与 Bot 回调使用的凭据不一致", "configure_token")
    if assets.get("status_code") in (401, 403):
        return check("token", "接口鉴权", "failed", "媒体服务拒绝当前 Bearer", "configure_token")
    if assets.get("status_code") == 503:
        return check("token", "接口鉴权", "unknown", "媒体服务暂不可用或尚未配置鉴权", "configure_token")
    if assets.get("ok") is True and plugin_token:
        return check("token", "接口鉴权", "ok", "素材状态接口可访问，且插件与 Bot 回调凭据一致")
    return check("token", "接口鉴权", "unknown", "尚未完成媒体服务鉴权或插件凭据核验", "configure_token")


async def ncm_check() -> MediaReadinessCheck:
    try:
        url = ai_media_assets_base().rsplit("/media/assets", 1)[0] + "/ncm/login/status"
        response = await media_asset_request("GET", url, timeout_sec=3.0)
        if response.status_code == 200:
            body = response.json()
            if isinstance(body, dict) and isinstance(body.get("success"), bool):
                return check(
                    "ncm",
                    "网易云账号",
                    "ok" if body["success"] else "missing",
                    "已登录" if body["success"] else "未登录；部分歌曲可能不可用",
                    "login_ncm",
                    required=False,
                )
    except Exception:
        pass
    return check("ncm", "网易云账号", "unknown", "登录状态未确认", "login_ncm", required=False)


def aggregate_state(checks: list[MediaReadinessCheck]) -> Literal["ready", "missing", "stopped", "error", "unknown"]:
    required = [item for item in checks if item.required]
    if any(item.status == "missing" for item in required):
        return "missing"
    if any(item.status == "failed" for item in required if item.action != "start_runtime"):
        return "error"
    if any(item.status == "failed" for item in required):
        return "stopped"
    if any(item.status == "unknown" for item in required):
        return "unknown"
    return "ready"


async def media_readiness() -> MediaReadinessData:
    connect, root, runtime = await asyncio.to_thread(runtime_snapshot)
    health_ok = (runtime.get("health") or {}).get("ok") is True
    plugins, plugin_token = plugin_snapshot()
    bot_token = resolve_ai_bearer_token()
    # Skip expensive reads if the HTTP service is offline. No false "model missing" via empty dict.
    pending_tasks = [
        asyncio.to_thread(redis_snapshot, root),
        asyncio.to_thread(local_preflight, root, connect, health_ok),
    ]
    redis_row, preflight = await asyncio.gather(*pending_tasks)
    assets = await fetch_media_assets_status(timeout_sec=3.0) if health_ok else {}
    ncm = (
        await ncm_check()
        if health_ok and assets.get("ok")
        else check(
            "ncm",
            "网易云账号",
            "unknown",
            "登录状态未确认",
            "login_ncm",
            required=False,
        )
    )
    if health_ok:
        health = check("runtime", "媒体服务", "ok", "健康接口可达")
    elif not connect and root is None:
        health = check("runtime", "媒体服务", "missing", "尚未检测到本地运行时", "install_runtime")
    else:
        health = check(
            "runtime", "媒体服务", "failed", "健康接口未通过探测", "connect_runtime" if connect else "start_runtime"
        )
    common = [health, token_check(assets, plugin_token, bot_token), callback_check(root, runtime), redis_row]
    packages = assets.get("media_packages_enabled") or {} if assets.get("ok") else {}
    asset_rows = assets.get("assets") or {} if assets.get("ok") else {}
    capabilities = []
    for cap, label, package, worker, required_assets in (
        ("sing", "唱歌", "sing", "media", ("sing_pallas", "sing_pretrain")),
        ("tts", "牛牛说", "tts", "media", ("tts",)),
        ("request", "点歌", "sing", "fast", ()),
        ("play", "播放", "sing", "fast", ()),
    ):
        package_enabled = packages.get(package) if isinstance(packages, dict) else None
        rows = [*common, plugins[package], worker_check(root, runtime, worker)]
        rows.append(
            check(
                "dependencies",
                "服务依赖",
                "ok" if package_enabled is True else "missing" if package_enabled is False else "unknown",
                "媒体任务组件已启用"
                if package_enabled is True
                else "媒体任务组件未启用"
                if package_enabled is False
                else "依赖状态未知",
                "configure_runtime",
            )
        )
        if required_assets:
            ffmpeg_known = root is not None and shutil.which("ffmpeg") is not None
            rows.append(
                check(
                    "ffmpeg",
                    "音频处理工具",
                    "ok" if ffmpeg_known else "unknown",
                    "当前运行环境 PATH 已找到音频工具" if ffmpeg_known else "音频工具可用性尚未核实",
                    "configure_runtime",
                )
            )
        for asset in required_assets:
            ready = (
                asset_rows.get(asset, {}).get("ready")
                if isinstance(asset_rows, dict) and isinstance(asset_rows.get(asset), dict)
                else None
            )
            rows.append(
                check(
                    asset,
                    {"sing_pallas": "唱歌模型", "sing_pretrain": "预训练模型", "tts": "语音模型"}[asset],
                    "ok" if ready is True else "missing" if ready is False else "unknown",
                    "素材已就绪" if ready is True else "所需素材缺失" if ready is False else "素材状态未知",
                    "download_assets" if assets.get("download_allowed") is True else "connect_runtime",
                )
            )
        if cap in ("request", "play"):
            rows.append(ncm)
        capabilities.append(MediaCapabilityReadiness(id=cap, label=label, state=aggregate_state(rows), checks=rows))
    return MediaReadinessData(mode="connect" if connect else "local", capabilities=capabilities, preflight=preflight)

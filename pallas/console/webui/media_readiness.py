"""Read-only media readiness and installation preflight.

A healthy HTTP endpoint alone is not proof that media tasks can be executed.
Report unavailable evidence as unknown, especially for remote workers.
"""

from __future__ import annotations

import asyncio
import hmac
import platform
import shutil
import sys
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, Field

from pallas.console.cli.ai_ops import (
    managed_ai_root,
    resolve_ai_repo_root,
    supports_python_bootstrap,
    supports_python_ctl,
)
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
    reason_code: str | None = None
    capabilities: list[str] = Field(default_factory=list)


class MediaCapabilityReadiness(BaseModel):
    id: Literal["sing", "tts", "request", "play"]
    label: str
    state: Literal["ready", "missing", "stopped", "error", "unknown"]
    checks: list[MediaReadinessCheck]
    latest_failure_task_id: str | None = None
    probe_checked_at: float | None = None
    probe_expires_at: float | None = None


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
    reason_code: str | None = None,
    capabilities: list[str] | None = None,
) -> MediaReadinessCheck:
    return MediaReadinessCheck(
        id=key,
        label=label,
        status=status,
        reason=reason,
        required=required,
        action=action if status != "ok" else None,
        reason_code=reason_code or f"{key}_{status}",
        capabilities=capabilities or [],
    )


def tool_check_reason(key: str, present: bool) -> str:
    if present:
        return "已检测到"
    if key == "git":
        hint = "；也可安装 Git for Windows" if platform.system().lower() == "windows" else ""
        return "未检测到 Git，可尝试官方 Release 归档安装" + hint
    if platform.system().lower() == "windows":
        if key == "bash":
            return "未检测到 bash；请安装 Git for Windows，并使用 Git Bash（通常位于 Git\\bin）"
        if key in {"ffmpeg", "ffprobe"}:
            return f"未检测到 {key}；仅唱歌/TTS 需要，请安装 FFmpeg 并将其 bin 目录加入 PATH"
    if key in {"ffmpeg", "ffprobe"}:
        return f"未检测到 {key}；仅唱歌/TTS 需要，请安装 FFmpeg 并将其加入 PATH"
    return "当前 PATH 未检测到"


def local_preflight(root: Path | None, connect: bool, health_ok: bool) -> list[MediaReadinessCheck]:
    from pallas.console.webui.media_install_preflight import platform_check

    rows = [
        check("platform", "系统架构", "ok", f"{platform.system()} / {platform.machine()}", required=False)
        if connect
        else platform_check(required=False)
    ]
    if connect:
        rows.append(check("deployment", "部署方式", "ok", "连接已有服务；运行时由宿主机或远端维护", required=False))
        return rows
    # These are observed facts only. No auto-install/bootstrap execution.
    python_runtime = root is not None and supports_python_bootstrap(root) and supports_python_ctl(root)
    git_present = shutil.which("git") is not None
    bash_present = resolve_bash() is not None
    for key, label, present, required in (
        ("git", "运行时源码获取工具", git_present, False),
        ("uv", "Python 依赖管理器", shutil.which("uv") is not None, True),
        ("bash", "运行时脚本", bash_present, not python_runtime and (root is not None or git_present)),
        ("ffmpeg", "音频处理工具", shutil.which("ffmpeg") is not None, False),
        ("ffprobe", "音频媒体探测工具", shutil.which("ffprobe") is not None, False),
    ):
        rows.append(
            check(
                key,
                label,
                "ok" if present else "missing",
                "当前 AI Runtime 使用纯 Python 入口，无需 bash"
                if key == "bash" and python_runtime and not present
                else tool_check_reason(key, present),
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
    from pallas.console.webui.media_install_preflight import listener_check

    del health_ok
    row, _revision = listener_check(root, resolve_ai_listen_port(root), required=False)
    return row


def installation_prerequisites(action: str, *, connect: bool = False) -> list[MediaReadinessCheck]:
    """Known prerequisites only; report the exact missing tool before download starts."""
    if connect:
        return []
    root = resolve_ai_repo_root()
    git_present = shutil.which("git") is not None
    show_git = action == "update" or (root is None and action in ("clone", "clone_and_bootstrap"))
    python_runtime = root is not None and supports_python_bootstrap(root) and supports_python_ctl(root)
    needs_bootstrap = action != "clone"
    bash_required = needs_bootstrap and not python_runtime and (root is not None or git_present)
    rows = []
    for key, label, present, required in (
        ("git", "运行时源码获取工具", git_present, False),
        ("uv", "Python 依赖管理器", shutil.which("uv") is not None, needs_bootstrap),
        ("bash", "运行时脚本", resolve_bash() is not None, bash_required),
    ):
        if required or key == "git" and show_git or key == "bash" and needs_bootstrap:
            rows.append(
                check(
                    key,
                    label,
                    "ok" if present else "missing",
                    "当前 AI Runtime 使用纯 Python 入口，无需 bash"
                    if key == "bash" and python_runtime and not present
                    else tool_check_reason(key, present)
                    if not present
                    else "已检测到",
                    "configure_runtime",
                    required=required,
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
            action = (
                "restart_bot"
                if installed
                else "install_extension"
                if webui_extension_install_enabled()
                else "configure_runtime"
            )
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
    if root is None:
        return check("redis", "任务队列", "unknown", "尚无本地队列连接配置，或由远端部署维护", "configure_runtime")
    from pallas.console.cli.media_redis_install import local_media_redis, media_redis_reason

    try:
        choice = local_media_redis(root)
        reason = choice.public.reason_code
        if reason in {"redis_managed_verified", "redis_external_configured"}:
            status = "ok"
        elif reason in {
            "redis_external_required",
            "redis_package_unavailable",
            "redis_managed_create",
            "redis_deployment_managed",
        }:
            status = "unknown"
        else:
            status = "failed"
        return check(
            "redis", "任务队列", status, media_redis_reason(choice.public), "configure_runtime", reason_code=reason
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


def probe_check(key: str, label: str, status: str | None, action: str, *, required: bool = True) -> MediaReadinessCheck:
    return check(
        key,
        label,
        "ok" if status == "passed" else "failed" if status == "failed" else "unknown",
        "已通过短时探测" if status == "passed" else "探测未通过" if status == "failed" else "尚无有效探测证据",
        action,
        required=required,
    )


def latest_failure_tasks() -> dict[str, str]:
    from pallas.core.platform.ai_callback.media_task_ledger import latest_media_failures

    try:
        return latest_media_failures()
    except Exception:
        return {}


async def media_readiness(*, probe_data: dict[str, Any] | None = None) -> MediaReadinessData:
    connect, root, runtime = await asyncio.to_thread(runtime_snapshot)
    health_ok = (runtime.get("health") or {}).get("ok") is True
    from pallas.console.webui.media_plugin_readiness import plugin_effective_connection_checks
    from pallas.console.webui.media_probe_client import fetch_probe

    plugins, plugin_token = plugin_snapshot()
    expected_base = ai_media_assets_base().removesuffix("/api/media/assets")
    connections = plugin_effective_connection_checks(expected_base)

    bot_token = resolve_ai_bearer_token()
    # Skip expensive reads if the HTTP service is offline. No false "model missing" via empty dict.
    pending_tasks = [
        asyncio.to_thread(redis_snapshot, root),
        asyncio.to_thread(local_preflight, root, connect, health_ok),
        asyncio.to_thread(latest_failure_tasks),
    ]
    redis_row, preflight, failures = await asyncio.gather(*pending_tasks)
    if probe_data is None:
        probe_data = await fetch_probe() if health_ok else {}
    probe_rows = probe_data.get("capabilities", {})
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
    common = [health, token_check(assets, plugin_token, bot_token)]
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
        proof = probe_rows.get(cap, {})
        actual_queue = proof.get("queue_consumer")
        actual_callback = proof.get("callback")
        rows = [*common, plugins[package], connections[cap]]
        rows.extend((
            probe_check("api_auth", "API 鉴权", proof.get("api_auth"), "configure_token"),
            probe_check(f"{worker}_worker", "队列消费", actual_queue, "recheck")
            if actual_queue in {"passed", "failed"}
            else worker_check(root, runtime, worker),
            probe_check("callback", "回调鉴权", actual_callback, "recheck")
            if actual_callback in {"passed", "failed"}
            else callback_check(root, runtime),
            # Actual authenticated consumer evidence supersedes a mere TCP connection check.
            redis_row.model_copy(
                update={
                    "required": actual_queue != "passed",
                    "reason": (
                        f"下次启动前需处理：{redis_row.reason}"
                        if actual_queue == "passed" and redis_row.status != "ok"
                        else f"{redis_row.reason}；消费状态待验证"
                        if actual_queue not in {"passed", "failed"}
                        else redis_row.reason
                    ),
                }
            ),
            probe_check("capability_registered", "能力注册", proof.get("capability_registered"), "configure_runtime"),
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
            ),
        ))
        if required_assets:
            rows.extend((
                probe_check("ffmpeg", "音频处理工具", proof.get("audio_tools"), "configure_runtime"),
                probe_check("device", "推理设备", proof.get("device"), "configure_runtime"),
                probe_check("voice", "所选音色", proof.get("voice"), "select_models"),
                probe_check(
                    "asset_generation",
                    "运行中模型版本",
                    proof.get("asset_generation"),
                    "restart_runtime" if proof.get("asset_generation") == "failed" else "recheck",
                ),
                probe_check("model_inference", "实际推理", proof.get("model_inference"), "recheck", required=False),
            ))
        if cap == "tts":
            rows.append(probe_check("model_config", "语音模型配置", proof.get("model_config"), "select_models"))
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
            rows.extend((ncm, probe_check("source", "媒体来源", proof.get("source"), "recheck")))
        capabilities.append(
            MediaCapabilityReadiness(
                id=cap,
                label=label,
                state=aggregate_state(rows),
                checks=rows,
                latest_failure_task_id=failures.get(cap),
                probe_checked_at=probe_data.get("checked_at")
                if cap in probe_data.get("probed_capabilities", probe_rows)
                else None,
                probe_expires_at=probe_data.get("expires_at")
                if cap in probe_data.get("probed_capabilities", probe_rows)
                else None,
            )
        )
    return MediaReadinessData(mode="connect" if connect else "local", capabilities=capabilities, preflight=preflight)

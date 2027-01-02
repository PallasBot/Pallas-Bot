"""Read-only authority and resource checks for a media installation plan."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import socket
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import httpx
import psutil
from pydantic import BaseModel

from pallas.console.cli.ai_install import AI_REPO_GIT_URL, default_ai_clone_target, forbid_ai_clone
from pallas.console.cli.ai_ops import managed_ai_root, resolve_ai_repo_root, supports_managed_bootstrap_config
from pallas.console.cli.ai_release_archive import (
    ArchiveError,
    Release,
    archive_candidate,
    managed_release,
    probe_ai_release_archive,
)
from pallas.console.cli.ai_supervisor import is_managed_ai_root, resolve_configured_ai_endpoint
from pallas.console.cli.media_redis_install import MediaRedisPlan, configured_ai_redis, select_media_redis
from pallas.console.webui.media_readiness import (
    MediaReadinessCheck,
    check,
    installation_prerequisites,
    tool_check_reason,
)
from pallas.core.shared.utils.update_network import update_git_options, update_httpx_options

if TYPE_CHECKING:
    from pallas.console.cli.media_redis_install import MediaRedisDecision

_MANIFEST = "resource/media-assets-manifest.json"
_HEAD = re.compile(r"^[a-f0-9]{40}$")
_RESERVE = 256 * 1024**2


class DiskVolume(BaseModel):
    id: str
    free_bytes: int | None
    required_bytes: int | None
    download_bytes: int | None
    status: Literal["ok", "failed", "unknown"]


@dataclass
class AssetEstimate:
    check: MediaReadinessCheck
    download_bytes: int | None = None
    disk_bytes: int | None = None
    volumes: list[DiskVolume] = field(default_factory=list)


@dataclass
class InstallPreflight:
    checks: list[MediaReadinessCheck]
    revision: tuple[Any, ...]
    download_bytes: int | None = None
    disk_bytes: int | None = None
    disk_volumes: list[DiskVolume] = field(default_factory=list)
    manifest_version: str | None = None
    target_version: str | None = None
    manifest_digest: str | None = None
    redis: MediaRedisPlan | None = None
    redis_decision: MediaRedisDecision | None = field(default=None, repr=False)

    source_kind: Literal["git", "release_archive"] = "git"
    archive: Release | None = None
    installed_archive: Release | None = None

    @property
    def blockers(self) -> list[str]:
        return [row.reason for row in self.checks if row.required and row.status in {"missing", "failed"}]

    @property
    def warnings(self) -> list[str]:
        return [
            row.reason for row in self.checks if row.status == "unknown" or (not row.required and row.status != "ok")
        ]


def ancestor(path: Path) -> Path:
    while not path.exists() and path != path.parent:
        path = path.parent
    return path


def safe_path(root: Path, relative: Any) -> Path | None:
    if not isinstance(relative, str) or not relative or Path(relative).is_absolute():
        return None
    try:
        target = (root / relative).resolve()
        return target if target.is_relative_to(root.resolve()) else None
    except OSError:
        return None


def byte_count(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def estimate_assets(
    root: Path, manifest: dict[str, Any], capabilities: list[str], *, device: str | None = None
) -> AssetEstimate:
    """Peak per volume includes staged and retained candidates, not just compressed bytes."""
    grouped: dict[int, dict[str, Any]] = {}
    unknown = False
    download_unknown = False

    def add(path: Path, download: int | None, peak: int | None, *, lower_bound: int = 0) -> None:
        nonlocal unknown, download_unknown
        try:
            parent = ancestor(path)
            dev = parent.stat().st_dev
            free = shutil.disk_usage(parent).free
        except OSError:
            unknown = download_unknown = True
            return
        group = grouped.setdefault(dev, {"free": free, "download": 0, "peak": 0, "known": True, "download_known": True})
        if peak is None:
            unknown = True
            group["known"] = False
        if download is None:
            download_unknown = True
            group["download_known"] = False
        group["download"] += download or 0
        group["peak"] += peak if peak is not None else max(download or 0, lower_bound)

    mapping, assets = manifest.get("capabilities"), manifest.get("assets")
    if not isinstance(mapping, dict) or not isinstance(assets, dict):
        mapping, assets, unknown, download_unknown = {}, {}, True, True
    selected: set[str] = set()
    for capability in capabilities:
        ids = mapping.get(capability)
        if not isinstance(ids, list) or not all(isinstance(x, str) for x in ids):
            unknown = download_unknown = True
        else:
            selected.update(ids)
    for asset_id in sorted(selected):
        spec = assets.get(asset_id)
        if not isinstance(spec, dict):
            unknown = download_unknown = True
            continue
        storage = safe_path(root, spec.get("storage_path")) if "storage_path" in spec else root
        staging = safe_path(root, spec.get("staging_path")) if "staging_path" in spec else storage
        if storage is None or staging is None:
            unknown = download_unknown = True
            continue
        marker = safe_path(root, spec.get("marker"))
        # A bounded versioned installation receipt matches the publisher manifest,
        # but does not constitute independent rehash/inference proof.
        asset_rev = spec.get("revision")
        expected_sha = spec.get("sha256")
        if isinstance(asset_rev, str) and isinstance(expected_sha, str) and marker is not None:
            try:
                receipt = json.loads(marker.read_text()) if marker.is_file() and marker.stat().st_size <= 4096 else {}
                installed = (
                    isinstance(receipt, dict)
                    and receipt.get("manifest_version") == 1
                    and receipt.get("asset_id") == asset_id
                    and receipt.get("revision") == asset_rev
                    and receipt.get("sha256") == expected_sha
                    and receipt.get("verified") is True
                    and receipt.get("download_bytes") == spec.get("download_bytes")
                )
            except (OSError, UnicodeError, ValueError):
                installed = False
            if installed:
                continue
        if marker is not None and marker.exists():
            # Legacy markers do not prove a particular asset version; no exact missing size.
            add(storage, None, None)
            continue
        dl = byte_count(spec.get("download_bytes"))
        installed = byte_count(spec.get("installed_bytes"))
        peak = byte_count(spec.get("required_disk_bytes"))
        if dl is not None and installed is not None:
            peak = max(peak or 0, dl + installed * 2)
        if staging == storage:
            add(storage, dl, peak)
        else:
            add(staging, dl, dl)
            add(storage, 0, None if peak is None or dl is None else max(peak - dl, 0))
    if device is not None:
        runtime = manifest.get("runtime")
        spec = runtime.get(device, {}) if isinstance(runtime, dict) else {}
        dl = byte_count(spec.get("download_bytes"))
        installed = byte_count(spec.get("installed_bytes"))
        peak = byte_count(spec.get("required_disk_bytes"))
        if dl is not None and installed is not None:
            peak = max(peak or 0, dl + installed * 2)
        # Download field counts missing asset archives, not pip/cache network traffic.
        add(root, 0, peak, lower_bound=dl or 0)
    if not grouped:
        add(root, None if download_unknown else 0, None if unknown else 0)
    volumes = []
    for idx, group in enumerate(grouped.values(), 1):
        peak = group["peak"] + max(_RESERVE, group["peak"] // 10)
        insufficient = group["free"] < peak
        volumes.append(
            DiskVolume(
                id=f"volume_{idx}",
                free_bytes=group["free"],
                required_bytes=peak if group["known"] else None,
                download_bytes=group["download"] if group["download_known"] and not download_unknown else None,
                status="failed" if insufficient else "ok" if group["known"] else "unknown",
            )
        )
    insufficient = any(v.status == "failed" for v in volumes)
    status = "failed" if insufficient else "unknown" if unknown or not volumes else "ok"
    row = check(
        "disk",
        "磁盘空间",
        status,
        "磁盘可用空间不足" if insufficient else "安装包容量尚未完整确认" if unknown else "已核对各存储卷峰值空间",
        "free_disk",
        reason_code="disk_insufficient" if insufficient else f"disk_{status}",
        capabilities=capabilities,
    )
    return AssetEstimate(
        row,
        None if download_unknown else sum(v.download_bytes or 0 for v in volumes),
        None if unknown else sum(v.required_bytes or 0 for v in volumes),
        volumes,
    )


def read_manifest(root: Path) -> tuple[dict[str, Any], str | None, str | None]:
    path = safe_path(root, _MANIFEST)
    try:
        if path is None or not path.is_file() or path.stat().st_size > 1024**2:
            return {}, None, None
        raw = path.read_bytes()
        return parse_manifest(raw)
    except (OSError, ValueError, UnicodeError):
        return {}, None, None


def parse_manifest(raw: bytes) -> tuple[dict[str, Any], str | None, str | None]:
    try:
        obj = json.loads(raw)
        if not isinstance(obj, dict) or obj.get("manifest_version") != 1:
            return {}, None, None
        revision = obj.get("revision")
        if not isinstance(revision, str) or not re.fullmatch(r"[a-zA-Z0-9._-]{1,64}", revision):
            return {}, None, None
        return obj, revision, hashlib.sha256(raw).hexdigest()
    except (ValueError, UnicodeError):
        return {}, None, None


def fetch_manifest(version: str | None) -> tuple[dict[str, Any], str | None, str | None]:
    if not version or not _HEAD.fullmatch(version):
        return {}, None, None

    url = f"https://raw.githubusercontent.com/PallasBot/Pallas-Bot-AI/{version}/{_MANIFEST}"
    try:
        with httpx.Client(**update_httpx_options(), timeout=5, follow_redirects=False) as client:
            with client.stream("GET", url) as response:
                if response.status_code != 200:
                    return {}, None, None
                raw = bytearray()
                for chunk in response.iter_bytes(65536):
                    raw.extend(chunk)
                    if len(raw) > 1024**2:
                        return {}, None, None
                return parse_manifest(bytes(raw))
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, OSError, ImportError, RecursionError):
        return {}, None, None


def git_read(root: Path, *args: str) -> str | None:
    if not shutil.which("git"):
        return None
    try:
        cp = subprocess.run(
            ["git", *args],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"},
        )
        return cp.stdout.strip() if cp.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def source_version(
    root: Path | None, action: str, plan: InstallPreflight | None = None
) -> tuple[MediaReadinessCheck, str | None]:
    use_archive = archive_candidate(root) if root else not shutil.which("git")
    if use_archive:
        if plan is not None:
            plan.source_kind = "release_archive"
        local = managed_release(root) if root else None
        if root and not local:
            return check("source", "发行来源", "failed", "无法确认受管归档收据和入口", "configure_source"), None
        try:
            release = local if local and action != "update" else probe_ai_release_archive()
        except ArchiveError as exc:
            return check("source", "发行来源", "failed", str(exc), "configure_source"), None
        if plan is not None:
            plan.archive = release
            plan.installed_archive = local
        return check("source", "发行来源", "ok", f"已确认官方归档 {release.tag}"), release.commit
    if root and action == "update" and (root / ".git").exists() and not shutil.which("git"):
        return check("source", "发行来源", "failed", "当前目录为 Git 仓库，更新前请安装 Git", "configure_source"), None
    return git_source_version(root, action)


def git_source_version(root: Path | None, action: str) -> tuple[MediaReadinessCheck, str | None]:
    if root is not None and action != "update":
        head = git_read(root, "rev-parse", "HEAD") if (root / ".git").exists() else None
        head = head if head and _HEAD.fullmatch(head) else None
        return check(
            "source",
            "发行来源",
            "ok" if head else "unknown",
            "已读取本地版本" if head else "本地源码版本未确认",
            "configure_source",
        ), head if head and _HEAD.fullmatch(head) else None
    ref = "HEAD"
    if root is not None:
        remote = git_read(root, "remote", "get-url", "origin")
        if remote not in {AI_REPO_GIT_URL, AI_REPO_GIT_URL.removesuffix(".git")}:
            return check(
                "source", "发行来源", "failed", "安装源不是受允许的官方仓库，请手工更新", "configure_source"
            ), None
        branch = git_read(root, "rev-parse", "--abbrev-ref", "@{u}")
        if not branch or not branch.startswith("origin/"):
            return check("source", "发行来源", "failed", "未能确认受允许的更新分支", "configure_source"), None
        ref = "refs/heads/" + branch.removeprefix("origin/")
    head = official_git_head(ref)
    if head and _HEAD.fullmatch(head):
        return check("source", "发行来源", "ok", "官方发行版本可达"), head
    return check("source", "发行来源", "failed", "未能确认官方发行版本，请检查网络与安装源", "configure_source"), None


def official_git_head(ref: str) -> str | None:
    env = {
        key: value
        for key, value in os.environ.items()
        if key.lower()
        in {"path", "systemroot", "temp", "tmp", "pathext", "http_proxy", "https_proxy", "all_proxy", "no_proxy"}
    }
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
        GIT_OPTIONAL_LOCKS="0",
        HOME=str(Path.home()),
    )
    try:
        options, env = update_git_options(env)
        cp = subprocess.run(
            [
                "git",
                *options,
                "-c",
                "credential.helper=",
                "-c",
                "http.followRedirects=false",
                "ls-remote",
                AI_REPO_GIT_URL,
                ref,
            ],
            cwd=Path(Path.home().anchor),
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
            env=env,
        )
        return cp.stdout.split()[0] if cp.returncode == 0 and cp.stdout.split() else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def verified_source(root: Path, *, archive: Release | None = None) -> str | None:
    if archive:
        return archive.commit if managed_release(root) == Release(archive.tag, archive.commit) else None
    if not (root / ".git").exists():
        return None
    head = git_read(root, "rev-parse", "HEAD")
    if (
        head
        and _HEAD.fullmatch(head)
        and git_read(root, "remote", "get-url", "origin") in {AI_REPO_GIT_URL, AI_REPO_GIT_URL.removesuffix(".git")}
        and git_read(root, "status", "--porcelain", "--untracked-files=no") == ""
    ):
        return head
    return None


def owned_service_process(root: Path, name: str, proc: psutil.Process) -> bool:
    pidfile = root / "logs" / f"{name}.pid"
    expected = "uvicorn" if name == "api" else "celery"
    try:
        if not is_managed_ai_root(root) or not pidfile.is_file():
            return False
        if pidfile.read_text().strip() != str(proc.pid):
            return False
        if pidfile.stat().st_mtime + 1 < proc.create_time():
            return False
        cwd = Path(proc.cwd()).resolve()
        if cwd != root.resolve():
            return False
        args = proc.cmdline()
        if name == "api":
            # ctl.sh uses a Python launcher that writes the native PID on Windows
            # and Linux, rather than the Git Bash wrapper's pseudo-PID.
            for index, arg in enumerate(args[:-2]):
                if arg == "-m" and args[index + 1] == "app.run_api_with_pid":
                    return (cwd / args[index + 2]).resolve() == pidfile.resolve()
            return any(Path(arg).name.split(".")[0] == expected for arg in args) and any(
                arg.startswith("app.") for arg in args
            )
        # The official worker invocation supplies both the queue and native PID file.
        expected_pid = any(
            arg.startswith("--pidfile=") and (cwd / arg.split("=", 1)[1]).resolve() == pidfile.resolve() for arg in args
        )
        expected_queue = any(
            arg == "-Q" and index + 1 < len(args) and args[index + 1] == name for index, arg in enumerate(args)
        )
        return (
            any(Path(arg).name.split(".")[0] == expected for arg in args)
            and "app.core.celery" in args
            and "worker" in args
            and expected_pid
            and expected_queue
        )
    except (OSError, psutil.Error):
        return False


def listener_check(root: Path | None, port: int, *, required: bool) -> tuple[MediaReadinessCheck, tuple[Any, ...]]:
    if not 1 <= port <= 65535:
        return check("port", "服务端口", "failed", "端口无效", "configure_runtime", required=required), (
            port,
            "invalid",
        )
    try:
        listeners = [
            x for x in psutil.net_connections(kind="tcp") if x.status == psutil.CONN_LISTEN and x.laddr.port == port
        ]
        if not listeners:
            # Some hosts omit other users' sockets. Confirm loopback is not currently reachable.
            for host in ("127.0.0.1", "::1"):
                try:
                    with socket.create_connection((host, port), timeout=0.3):
                        return check(
                            "port", "服务端口", "failed", "端口有监听但归属未确认", "release_port", required=required
                        ), (port, "unowned")
                except OSError:
                    pass
            return check("port", "服务端口", "ok", "当前未检测到监听；未预留端口", required=required), (port, "free")
        owners = []
        owned = root is not None and is_managed_ai_root(root)
        for listener in listeners:
            if listener.pid is None:
                owned = False
                continue
            proc = psutil.Process(listener.pid)
            owners.append((proc.pid, proc.create_time()))
            owned = owned and owned_service_process(root, "api", proc)
        return check(
            "port",
            "服务端口",
            "ok" if owned else "failed",
            "监听归属受管运行时" if owned else "端口被其他或未确认进程占用",
            "release_port",
            required=required,
        ), (port, tuple(sorted(owners)), bool(owned))
    except (OSError, psutil.Error):
        return check(
            "port",
            "服务端口",
            "failed" if required else "unknown",
            "无法核对监听进程归属",
            "release_port",
            required=required,
        ), (port, "unknown")


def runtime_check(root: Path | None, *, no_start: bool) -> tuple[MediaReadinessCheck, tuple[Any, ...]]:
    records = []
    conflict = False
    if root is not None:
        for name in ("api", "media", "fast"):
            pidfile = root / "logs" / f"{name}.pid"
            try:
                if not pidfile.is_file():
                    continue
                raw = pidfile.read_text().strip()
                if not raw.isdigit():
                    conflict = True
                    continue
                proc = psutil.Process(int(raw))
                if not proc.is_running():
                    continue
                owned = owned_service_process(root, name, proc)
                records.append((name, proc.pid, proc.create_time(), owned))
                conflict |= not owned
            except psutil.NoSuchProcess:
                continue
            except (OSError, psutil.Error):
                conflict = True
    status = "failed" if conflict else "ok"
    return check(
        "runtime_instance",
        "运行实例",
        status,
        "存在未确认归属的运行进程" if conflict else "已有受管实例" if records else "未检测到运行实例",
        "connect_existing",
        required=not no_start,
    ), tuple(records) + (conflict,)


def device_check(gpu: bool, capabilities: list[str], cuda_min: int | None = None) -> MediaReadinessCheck:
    if not gpu:
        return check("device", "设备", "ok", "选择 CPU 运行时", capabilities=capabilities)
    # NVML verifies a usable NVIDIA driver and devices, but cannot claim torch/CUDA
    # compatibility in an environment not yet installed.
    try:
        import pynvml

        pynvml.nvmlInit()
        try:
            devices = pynvml.nvmlDeviceGetCount()
            if devices <= 0:
                raise RuntimeError
            cuda_api = pynvml.nvmlSystemGetCudaDriverVersion_v2()
            if cuda_min is not None and cuda_api < cuda_min:
                return check(
                    "device",
                    "设备",
                    "failed",
                    "NVIDIA 驱动版本无法支持所选 GPU 运行时",
                    "configure_device",
                    capabilities=capabilities,
                )
        finally:
            pynvml.nvmlShutdown()
    except Exception:
        return check(
            "device", "设备", "failed", "未检测到可用 NVIDIA 驱动和设备", "configure_device", capabilities=capabilities
        )
    return check(
        "device",
        "设备",
        "unknown",
        "已确认 NVIDIA 驱动和设备；待安装后验证 CUDA/PyTorch 兼容",
        "configure_device",
        capabilities=capabilities,
    )


def platform_check(*, required: bool = True) -> MediaReadinessCheck:
    system, machine = platform.system(), platform.machine().lower()
    supported = system in {"Linux", "Windows"} and machine in {"amd64", "x86_64"}
    return check(
        "platform",
        "系统架构",
        "ok" if supported else "failed",
        f"{system} / {machine}" if supported else "当前平台架构暂无自动安装验证",
        "configure_runtime",
        required=required,
    )


def install_preflight(
    *, action: str, use_gpu: bool, no_start: bool, prepare_capabilities: list[str], prepare_media_token: bool = False
) -> InstallPreflight:
    root = resolve_ai_repo_root()
    target = root or default_ai_clone_target()
    caps = sorted(set(prepare_capabilities))
    external = forbid_ai_clone(read_only=True)
    checks = [] if external else installation_prerequisites(action)
    if external:
        checks.append(
            check(
                "ownership", "部署归属", "failed", "当前部署应连接已有媒体服务", "connect_existing", capabilities=caps
            )
        )
        return InstallPreflight(
            checks,
            ("external",),
            redis=MediaRedisPlan(source="external_required", reason_code="redis_external_required"),
        )
    machine = platform.machine().lower()
    checks.append(platform_check())
    managed = is_managed_ai_root(root)
    invalid_owner = action == "update" and not managed or root is None and target.exists()
    if action == "bootstrap" and root is None:
        invalid_owner = True
    if prepare_media_token and (target.resolve() != managed_ai_root().resolve() or (root is not None and not managed)):
        invalid_owner = True
    checks.append(
        check(
            "ownership",
            "部署归属",
            "failed" if invalid_owner else "ok" if managed or root is None else "unknown",
            "目标目录或运行时归属不符合安装条件"
            if invalid_owner
            else "受控安装目标"
            if managed or root is None
            else "手工源码目录；不会接管外部实例",
            "connect_existing" if invalid_owner else "configure_runtime",
        )
    )
    parent = ancestor(target)
    writable = parent.is_dir() and os.access(parent, os.W_OK | os.X_OK)
    checks.append(
        check(
            "permissions",
            "目录权限",
            "ok" if writable else "failed",
            "目标路径可访问" if writable else "目标路径不可写入或访问",
            "configure_permissions",
        )
    )
    if prepare_media_token and root is not None and not supports_managed_bootstrap_config(root):
        checks.append(
            check(
                "managed_config",
                "受控启动配置",
                "failed",
                "当前 AI 版本不支持安全配置事务；请先更新源码或手工配置",
                "configure_source",
                reason_code="managed_config_unsupported",
                capabilities=caps,
            )
        )
    if action != "clone":
        needs_audio_tools = bool({"sing", "tts"} & set(caps))
        for key, label in (("ffmpeg", "音频编码工具"), ("ffprobe", "音频媒体探测工具")):
            present = shutil.which(key) is not None
            checks.append(
                check(
                    key,
                    label,
                    "ok" if present else "missing",
                    tool_check_reason(key, present),
                    "configure_runtime",
                    required=needs_audio_tools,
                    capabilities=caps,
                )
            )
    from pallas.console.cli.ai_callback_settings import read_ai_env_key

    host, port = resolve_configured_ai_endpoint(read_only=True)
    if root:
        raw_port = read_ai_env_key(root, "UVICORN_PORT", str(port))
        port = int(raw_port) if raw_port.isdigit() else -1
    port_row, listener = listener_check(root, port, required=action != "clone" and not no_start)
    checks.append(port_row)
    instance, instance_revision = runtime_check(root, no_start=no_start or action == "clone")
    checks.append(instance)
    redis = select_media_redis(
        root,
        target=target,
        allow_managed=target.resolve() == managed_ai_root().resolve() and not invalid_owner,
        host=host,
    )
    reason = redis.public.reason_code
    native_requires_confirmation = action != "clone" and (
        redis.public.source == "will_create"
        and (not prepare_media_token or no_start)
        or reason == "redis_managed_restart"
        and no_start
        and prepare_media_token
    )
    if action != "clone" and redis.connection is not None:
        if (
            redis.public.source == "managed"
            and not prepare_media_token
            and configured_ai_redis(root) != redis.connection.url
        ):
            native_requires_confirmation = True
        if redis.public.source == "managed" and root is not None and not supports_managed_bootstrap_config(root):
            native_requires_confirmation = True
    if native_requires_confirmation:
        reason = "redis_not_confirmed"
        redis.public.reason_code = reason
    required = prepare_media_token or (action != "clone" and not no_start)
    from pallas.console.cli.media_redis_install import media_redis_reason

    blocking = reason in {"redis_configuration_conflict", "redis_config_invalid", "redis_managed_recheck"} or (
        reason == "redis_not_confirmed" and required
    )
    status = "ok" if redis.ready else "failed" if blocking or reason == "redis_connection_failed" else "missing"
    checks.append(
        check(
            "redis",
            "队列来源",
            status,
            media_redis_reason(redis.public),
            "configure_runtime",
            required=required or blocking,
            capabilities=caps,
            reason_code=reason,
        )
    )
    result = InstallPreflight(checks, (), redis=redis.public, redis_decision=redis)
    source, version = source_version(root, action, result)
    checks.append(source)
    manifest, manifest_version, digest = read_manifest(root) if root and action != "update" else fetch_manifest(version)
    if action != "clone":
        runtime = manifest.get("runtime")
        gpu_spec = runtime.get("gpu", {}) if isinstance(runtime, dict) else {}
        cuda_min = byte_count(gpu_spec.get("cuda_driver_api_min")) if isinstance(gpu_spec, dict) else None
        checks.append(device_check(use_gpu, caps, cuda_min))
    budget = estimate_assets(
        target, manifest, caps, device=("gpu" if use_gpu else "cpu") if action != "clone" else None
    )
    checks.append(budget.check)
    checks.append(
        check(
            "models",
            "所选模型",
            "ok" if manifest_version and all(cap in manifest.get("capabilities", {}) for cap in caps) else "unknown",
            "所选能力存在版本清单" if manifest_version else "所选模型缺失量与版本尚未确认",
            "select_models",
            required=False,
            capabilities=caps,
        )
    )
    result.revision = (
        str(target),
        result.source_kind,
        result.archive.tag if result.archive else None,
        result.archive.sha256 if result.archive else None,
        (result.installed_archive.tag, result.installed_archive.commit) if result.installed_archive else None,
        managed,
        platform.system(),
        machine,
        writable,
        listener,
        instance_revision,
        redis.revision,
        version,
        digest,
        tuple((row.id, row.status, row.reason_code) for row in checks),
        tuple((v.id, v.required_bytes, v.status) for v in budget.volumes),
    )
    result.download_bytes = budget.download_bytes
    result.disk_bytes = budget.disk_bytes
    result.disk_volumes = budget.volumes
    result.manifest_version = manifest_version
    result.target_version = version
    result.manifest_digest = digest
    return result

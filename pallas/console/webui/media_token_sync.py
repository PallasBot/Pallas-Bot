"""Explicit, fill-only credential alignment for the Bot's managed local media runtime."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import socket
import stat
import tempfile
import time
import tomllib
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
import psutil
from dotenv.parser import parse_stream
from pydantic import BaseModel

from pallas.console.cli.ai_ops import (
    default_bot_callback_host,
    default_bot_callback_port,
    managed_ai_root,
    resolve_ai_repo_root,
    supports_managed_bootstrap_config,
)
from pallas.console.cli.ai_supervisor import (
    is_loopback_host,
    is_managed_ai_root,
    resolve_ai_listen_port,
    resolve_configured_ai_endpoint,
    running_in_docker,
    service_running,
)
from pallas.console.webui.ai_install_writeback import ai_extension_config_path
from pallas.core.foundation.config import repo_settings
from pallas.core.foundation.config.webui_export_toml import (
    rebuild_webui_json_sections,
    render_webui_export_toml,
    repo_webui_export_toml_path,
)
from pallas.core.foundation.fs_lock import interprocess_file_lock
from pallas.core.foundation.paths import PROJECT_ROOT

_AI_KEYS = frozenset(("PALLAS_AI_API_TOKEN", "API_BEARER_TOKEN"))
_BOT_KEYS = _AI_KEYS | {"TTS_API_TOKEN"}
_VALID_TOKEN = re.compile(r"^[A-Za-z0-9._~+/=-]{1,300}$")


class MediaTokenSyncResult(BaseModel):
    changed: bool
    generated: bool
    restart_required: bool


class MediaTokenSyncError(RuntimeError):
    def __init__(self, message: str, *, status_code: int = 409):
        super().__init__(message)
        self.status_code = status_code


def media_token_config_lock(path: Path | None = None):
    config_path = path or ai_extension_config_path()
    return interprocess_file_lock(config_path.with_name("media_token_sync.lock"))


@dataclass(frozen=True, repr=False)
class Snapshot:
    path: Path
    content: bytes | None
    mode: int | None

    @classmethod
    def capture(cls, path: Path) -> Snapshot:
        try:
            old_stat = path.lstat()
        except FileNotFoundError:
            return cls(path, None, None)
        if not stat.S_ISREG(old_stat.st_mode):
            raise MediaTokenSyncError("凭据配置不是普通文件；请先检查存储路径")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as fh:
            info = os.fstat(fh.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise MediaTokenSyncError("凭据配置不是普通文件；请先检查存储路径")
            return cls(path, fh.read(), stat.S_IMODE(info.st_mode))


def parse_json_doc(snapshot: Snapshot) -> dict[str, Any]:
    data = json.loads(snapshot.content) if snapshot.content is not None else {}
    if not isinstance(data, dict):
        raise MediaTokenSyncError("配置格式无效；请先修复配置")
    return data


def as_token(value: Any) -> str:
    if value is None or value == "":
        return ""
    if not isinstance(value, str):
        raise MediaTokenSyncError("已有媒体凭据格式无效；请先检查配置")
    value = value.strip()
    if value and _VALID_TOKEN.fullmatch(value) is None:
        raise MediaTokenSyncError("已有媒体凭据格式不支持自动对齐；请手动核对")
    return value


def token_values(mapping: dict[str, Any], keys: frozenset[str]) -> set[str]:
    return {token for key, raw in mapping.items() if key.upper() in keys and (token := as_token(raw))}


def dotenv_tokens(text: str, keys: frozenset[str]) -> set[str]:
    values = set()
    for binding in parse_stream(StringIO(text)):
        if binding.error:
            raise MediaTokenSyncError("环境文件格式无效；请先检查配置")
        if binding.key and binding.key.upper() in keys:
            token = as_token(binding.value)
            if token:
                values.add(token)
    return values


def fill_ai_dotenv(text: str, token: str) -> str:
    """Fill only empty aliases, preserve unrelated lines and existing values."""
    chunks: list[str] = []
    found_primary = False
    for binding in parse_stream(StringIO(text)):
        if binding.key and binding.key.upper() in _AI_KEYS:
            found_primary |= binding.key.upper() == "PALLAS_AI_API_TOKEN"
            if not as_token(binding.value):
                # Token syntax is validated before rewriting, no shell metacharacters.
                chunks.append(f"{binding.key}={token}\n")
                continue
        chunks.append(binding.original.string)
    result = "".join(chunks)
    if not found_primary:
        result = result.rstrip("\n") + f"\nPALLAS_AI_API_TOKEN={token}\n"
    return result


def align_template_port(text: str, port: int, *, new: bool) -> str:
    """A new sidecar must start on the exact port already selected by Bot."""
    inherited = [value.strip() for key, value in os.environ.items() if key.upper() == "UVICORN_PORT"]
    if any(not value.isdigit() or int(value) != port for value in inherited):
        raise MediaTokenSyncError("媒体运行时环境端口与 Bot 连接设置不一致")
    bindings = list(parse_stream(StringIO(text)))
    declared = [binding for binding in bindings if binding.key and binding.key.upper() == "UVICORN_PORT"]
    if not new:
        if any(not (value := str(binding.value or "").strip()).isdigit() or int(value) != port for binding in declared):
            raise MediaTokenSyncError("媒体运行时端口与 Bot 连接设置不一致")
        if not declared and not inherited and port != 9099:
            raise MediaTokenSyncError("现有媒体运行时未配置该端口；请先对齐连接地址")
        return text
    # We are constructing the first .env, not changing an existing service port.
    chunks = [
        f"{binding.key}={port}\n" if binding.key and binding.key.upper() == "UVICORN_PORT" else binding.original.string
        for binding in bindings
    ]
    result = "".join(chunks)
    if not declared:
        result = result.rstrip("\n") + f"\nUVICORN_PORT={port}\n"
    return result


def prepare_bootstrap_dotenv(text: str) -> str:
    """Journal the explicitly approved callback and worker configuration before bootstrap."""
    host = default_bot_callback_host()
    port = default_bot_callback_port()
    bindings = list(parse_stream(StringIO(text)))
    declared: dict[str, str] = {}
    wanted = {"CALLBACK_HOST": host, "CALLBACK_PORT": str(port), "CELERY_TASK_PACKAGES": "all"}
    for binding in bindings:
        key = (binding.key or "").upper()
        if key not in wanted:
            continue
        if key in declared or binding.error:
            raise MediaTokenSyncError("媒体启动配置不明确；请先核对")
        declared[key] = (binding.value or "").strip()
    if declared.get("CALLBACK_HOST") not in (None, "", "localhost"):
        wanted["CALLBACK_HOST"] = declared["CALLBACK_HOST"]
    if not 1 <= port <= 65535 or re.fullmatch(r"[A-Za-z0-9._:-]{1,253}", wanted["CALLBACK_HOST"]) is None:
        raise MediaTokenSyncError("媒体回调连接配置无效；请先核对")
    for key, value in os.environ.items():
        if key.upper() in wanted and value != wanted[key.upper()]:
            raise MediaTokenSyncError("媒体启动环境覆盖与配置不一致；请先核对")
    chunks = []
    for binding in bindings:
        key = (binding.key or "").upper()
        if key in wanted:
            chunks.append(f"{key}={wanted[key]}\n")
        else:
            chunks.append(binding.original.string)
    result = "".join(chunks)
    for key in wanted:
        if key not in declared:
            result = result.rstrip("\n") + f"\n{key}={wanted[key]}\n"
    return result


def prepare_redis_dotenv(text: str, url: str, *, new: bool) -> str:
    """Keep explicit AI Redis; only fill an absent value or the first template."""
    from pallas.console.cli.media_redis_install import checked_url

    value = checked_url(url)
    if not value:
        raise MediaTokenSyncError("媒体队列配置无效")
    bindings = list(parse_stream(StringIO(text)))
    found = [binding for binding in bindings if (binding.key or "").upper() == "REDIS_URL"]
    if len(found) > 1 or any(binding.error for binding in bindings):
        raise MediaTokenSyncError("媒体队列配置不明确")
    if not new and found and checked_url(found[0].value or "") not in {"", value}:
        raise MediaTokenSyncError("媒体队列配置已有其它修改；未覆盖")
    if not new and found and checked_url(found[0].value or "") == value:
        return text
    # Dotenv single quotes keep URL data literal. The prepared bootstrap uses
    # dotenv and the effective child environment rather than shell expansion.
    escaped = value.replace(chr(92), chr(92) * 2).replace("'", chr(92) + "'")
    line = f"REDIS_URL='{escaped}'\n"
    result = "".join(line if binding in found else binding.original.string for binding in bindings)
    if not found:
        result = result.rstrip("\n") + "\n" + line
    return result


def legacy_tokens() -> set[str]:
    """Include shadowed legacy values to avoid silently changing the operator's intent."""
    path = repo_settings.repo_config_path()
    values: set[str] = set()
    if path.is_file():
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        env = data.get("env", {})
        if not isinstance(env, dict):
            raise MediaTokenSyncError("Bot 配置格式无效；请先修复配置")
        values |= token_values(env, _BOT_KEYS)
    base = repo_settings.repo_env_path()
    for env_path in (base, base.with_name(f".env.{repo_settings.nonebot_repo_dotenv_environment()}")):
        if env_path.is_file():
            values |= dotenv_tokens(env_path.read_text(encoding="utf-8"), _BOT_KEYS)
    values |= token_values(dict(os.environ), _BOT_KEYS)
    return values


def sync_parent_directory(path: Path) -> None:
    if os.name == "posix":
        fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def private_replace(path: Path, content: bytes, mode: int = 0o600) -> None:
    """Atomic replace using a same-directory private tempfile, with no credential logging."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        Path(tmp).chmod(mode)
        Path(tmp).replace(path)
        sync_parent_directory(path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def token_recovery_root() -> Path:
    # The WebUI file manager can read arbitrary project-root files, including
    # hidden names. Recovery material belongs outside that publicly served tree.
    return Path.home() / ".pallas-media-recovery"


def token_recovery_path(extension_path: Path) -> Path:
    root = token_recovery_root()
    if root.resolve().is_relative_to(PROJECT_ROOT.resolve()):
        raise MediaTokenSyncError("无法隔离凭据恢复材料；未修改配置", status_code=503)
    return root / f"{path_digest(extension_path)}.bin"


def private_recovery_directory(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or (
        os.name == "posix" and (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077)
    ):
        raise MediaTokenSyncError("无法安全保存凭据恢复材料；未修改配置", status_code=503)


def windows_private_bytes(data: bytes, *, decrypt: bool) -> bytes:
    """Windows chmod does not enforce ACLs; protect recovery material for the current user."""
    import ctypes
    from ctypes import wintypes

    class DataBlob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]

    crypt32 = ctypes.windll.crypt32  # type: ignore[attr-defined]
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    buffer = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    source = DataBlob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    output = DataBlob()
    fn = crypt32.CryptUnprotectData if decrypt else crypt32.CryptProtectData
    fn.argtypes = [
        ctypes.POINTER(DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(DataBlob),
    ]
    fn.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    if not fn(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(output)):
        raise OSError("credential recovery protection unavailable")
    try:
        return ctypes.string_at(output.data, output.size)
    finally:
        kernel32.LocalFree(output.data)


def journal_payload(data: dict[str, Any]) -> bytes:
    content = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
    return windows_private_bytes(content, decrypt=False) if os.name == "nt" else content


def load_token_recovery(path: Path) -> dict[str, Any] | None:
    if not path.exists() and not path.is_symlink():
        return None
    private_recovery_directory(path.parent)
    snapshot = Snapshot.capture(path)
    if snapshot.content is None or (os.name == "posix" and (snapshot.mode or 0) & 0o077):
        raise MediaTokenSyncError("凭据恢复材料权限无效；请先检查", status_code=503)
    try:
        content = windows_private_bytes(snapshot.content, decrypt=True) if os.name == "nt" else snapshot.content
        raw = json.loads(content)
        if not isinstance(raw, dict) or raw.get("version") != 1 or not isinstance(raw.get("files"), list):
            raise ValueError("unsupported journal")
        return raw
    except Exception:
        raise MediaTokenSyncError("凭据恢复材料无法核验；请先检查", status_code=503) from None


def recovery_process_state(root: Path, port: int) -> dict[str, Any]:
    workers: dict[str, Any] = {}
    for name in ("api", "media", "fast"):
        running = service_running(root, name)
        identity = None
        if running:
            try:
                pid = int((root / "logs" / f"{name}.pid").read_text().strip())
                identity = [pid, psutil.Process(pid).create_time()]
            except (OSError, ValueError, psutil.Error):
                pass
        workers[name] = {"running": running, "identity": identity}
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            listener = True
    except ConnectionRefusedError:
        listener = False
    return {"workers": workers, "listener": listener}


def recovery_targets(root: Path) -> dict[str, Path]:
    return {
        "ai_env": root / ".env",
        "bot_extension": ai_extension_config_path(),
        "bot_webui": repo_settings.repo_webui_settings_path(),
        "bot_export": repo_webui_export_toml_path(),
    }


def path_digest(path: Path) -> str:
    return hashlib.sha256(os.fsencode(path.resolve())).hexdigest()


def encode_bytes(content: bytes | None) -> str | None:
    return base64.b64encode(content).decode("ascii") if content is not None else None


def decode_bytes(content: str | None) -> bytes | None:
    return base64.b64decode(content, validate=True) if content is not None else None


def prepare_token_recovery(
    path: Path,
    root: Path,
    port: int,
    changes: list[tuple[Snapshot, bytes]],
    *,
    recovery_id: str | None,
    token: str,
    generated: bool,
    process_changed: bool,
    prepare_bootstrap_config: bool = False,
) -> dict[str, Any]:
    files = []
    targets = recovery_targets(root)
    for snapshot, content in changes:
        if snapshot.content == content:
            continue
        target = next(name for name, candidate in targets.items() if candidate == snapshot.path)
        files.append({
            "target": target,
            "path_digest": path_digest(snapshot.path),
            "before": encode_bytes(snapshot.content),
            "before_sha256": hashlib.sha256(snapshot.content).hexdigest() if snapshot.content is not None else None,
            "before_mode": snapshot.mode,
            "after": encode_bytes(content),
            "after_sha256": hashlib.sha256(content).hexdigest(),
        })
    data = {
        "version": 1,
        "recovery_id": recovery_id,
        "created_at": time.time(),
        "root_digest": path_digest(root),
        "port": port,
        "process_state": recovery_process_state(root, port),
        "process_before": os.environ.get("TTS_API_TOKEN"),
        "process_after": token if process_changed else os.environ.get("TTS_API_TOKEN"),
        "generated": generated,
        "prepare_bootstrap_config": prepare_bootstrap_config,
        "files": files,
        "committed": False,
    }
    guard_running_service(root, port, token, generated=generated)
    private_recovery_directory(path.parent)
    private_replace(path, journal_payload(data))
    return data


def matches_snapshot(snapshot: Snapshot, content: bytes | None, mode: int | None) -> bool:
    return snapshot.content == content and (content is None or os.name != "posix" or snapshot.mode == mode)


def read_recovery_changes(
    root: Path, port: int, data: dict[str, Any]
) -> list[tuple[Snapshot, bytes | None, int | None, bytes]]:
    if data.get("root_digest") != path_digest(root) or data.get("port") != port:
        raise MediaTokenSyncError("凭据恢复目标已变化；请先核对配置")
    targets = recovery_targets(root)
    changes = []
    seen = set()
    for entry in data["files"]:
        name = entry["target"]
        if name in seen or name not in targets:
            raise MediaTokenSyncError("凭据恢复材料无效；请先检查", status_code=503)
        seen.add(name)
        target = targets[name]
        if entry["path_digest"] != path_digest(target):
            raise MediaTokenSyncError("凭据恢复目标已变化；请先核对配置")
        current = Snapshot.capture(target)
        before, after = decode_bytes(entry["before"]), decode_bytes(entry["after"])
        before_sha256 = hashlib.sha256(before).hexdigest() if before is not None else None
        if (
            before_sha256 != entry["before_sha256"]
            or after is None
            or hashlib.sha256(after).hexdigest() != entry["after_sha256"]
        ):
            raise MediaTokenSyncError("凭据恢复材料无效；请先检查", status_code=503)
        mode = entry["before_mode"]
        if not (matches_snapshot(current, before, mode) or matches_snapshot(current, after, 0o600)):
            raise MediaTokenSyncError("凭据文件已有其它修改；未覆盖，请先人工核对")
        changes.append((current, before, mode, after))
    current_token = os.environ.get("TTS_API_TOKEN")
    if current_token not in (data["process_before"], data["process_after"]):
        raise MediaTokenSyncError("运行环境已有其它修改；未覆盖，请先人工核对")
    return changes


def restore_process_token(value: str | None) -> None:
    if value is None:
        os.environ.pop("TTS_API_TOKEN", None)
    else:
        os.environ["TTS_API_TOKEN"] = value


def clear_token_recovery(path: Path, data: dict[str, Any]) -> None:
    # Mark committed before removing, so a crash during deletion cannot replay writes.
    data["committed"] = True
    private_replace(path, journal_payload(data))
    path.unlink(missing_ok=True)
    sync_parent_directory(path)


def apply_token_recovery(root: Path, port: int, data: dict[str, Any], *, rollback: bool = False) -> bool:
    if recovery_process_state(root, port) != data["process_state"]:
        raise MediaTokenSyncError("媒体运行状态已有变化；请先核对进程后恢复")
    changes = read_recovery_changes(root, port, data)
    changed = False
    for current, before, mode, after in reversed(changes) if rollback else changes:
        # Recheck each file immediately before replacement, not just at plan loading.
        if Snapshot.capture(current.path) != current:
            raise MediaTokenSyncError("凭据文件已有其它修改；未覆盖，请先人工核对")
        content, file_mode = (before, mode) if rollback else (after, 0o600)
        if matches_snapshot(current, content, file_mode):
            continue
        if content is None:
            current.path.unlink(missing_ok=True)
            sync_parent_directory(current.path)
        else:
            private_replace(current.path, content, file_mode or 0o600)
        changed = True
    wanted = data["process_before"] if rollback else data["process_after"]
    if os.environ.get("TTS_API_TOKEN") not in (data["process_before"], data["process_after"]):
        raise MediaTokenSyncError("运行环境已有其它修改；未覆盖，请先人工核对")
    if os.environ.get("TTS_API_TOKEN") != wanted:
        restore_process_token(wanted)
        changed = True
    repo_settings.clear_merged_repo_settings_cache()
    return changed


def finish_or_restore_media_token(*, ai_root: Path | None, recovery_id: str, rollback: bool) -> bool:
    from pallas.console.cli.media_redis_install import media_redis_operation_lock

    root = ai_root or resolve_ai_repo_root()
    try:
        port = validate_local_target(root, {})
        assert root is not None
        path = token_recovery_path(ai_extension_config_path())
        with (
            media_redis_operation_lock(),
            media_token_config_lock(),
            repo_settings.repo_webui_settings_lock(repo_settings.repo_webui_settings_path()),
        ):
            data = load_token_recovery(path)
            if data is None:
                return False
            if data.get("recovery_id") != recovery_id:
                raise MediaTokenSyncError("凭据恢复任务归属不一致；请先核对")
            if data.get("committed"):
                path.unlink(missing_ok=True)
                return False
            if rollback:
                changed = apply_token_recovery(root, port, data, rollback=True)
            else:
                changes = read_recovery_changes(root, port, data)
                if any(not matches_snapshot(current, after, 0o600) for current, _, _, after in changes):
                    raise MediaTokenSyncError("凭据同步尚未完成，请先核对")
                changed = False
            clear_token_recovery(path, data)
            return changed
    except MediaTokenSyncError:
        raise
    except Exception:
        raise MediaTokenSyncError("无法核验凭据恢复材料；请先人工核对", status_code=503) from None


def media_token_recovery_status(*, ai_root: Path | None = None, recovery_id: str) -> dict[str, bool]:
    """Expose only transaction existence and safe rollback/finish eligibility."""
    root = ai_root or resolve_ai_repo_root()
    result = {"pending": False, "can_rollback": False, "can_finish": False}
    try:
        path = token_recovery_path(ai_extension_config_path())
        if not path.exists() and not path.is_symlink():
            return result
        result["pending"] = True
        port = validate_local_target(root, {})
        assert root is not None
        data = load_token_recovery(path)
        if data is None or data.get("committed"):
            return {"pending": False, "can_rollback": False, "can_finish": False}
        if data.get("recovery_id") != recovery_id:
            return result
        with (
            media_token_config_lock(),
            repo_settings.repo_webui_settings_lock(repo_settings.repo_webui_settings_path()),
        ):
            data = load_token_recovery(path)
            if data is None or data.get("committed"):
                return {"pending": False, "can_rollback": False, "can_finish": False}
            if data.get("recovery_id") != recovery_id:
                return result
            changes = read_recovery_changes(root, port, data)
            result["can_finish"] = all(matches_snapshot(current, after, 0o600) for current, _, _, after in changes)
            result["can_rollback"] = recovery_process_state(root, port) == data["process_state"]
        return result
    except Exception:
        # An unreadable or mismatched private journal cannot authorize writes.
        return {"pending": True, "can_rollback": False, "can_finish": False}


def recover_media_token_sync(*, ai_root: Path | None = None, recovery_id: str) -> bool:
    """Rollback a matching deferred install transaction, never start or stop a process."""
    return finish_or_restore_media_token(ai_root=ai_root, recovery_id=recovery_id, rollback=True)


def finish_media_token_sync(*, ai_root: Path | None = None, recovery_id: str) -> bool:
    """Release private backups only after the caller verifies installation succeeded."""
    return finish_or_restore_media_token(ai_root=ai_root, recovery_id=recovery_id, rollback=False)


def validate_local_target(root: Path | None, ext: dict[str, Any]) -> int:
    if (
        running_in_docker()
        or root is None
        or root.resolve() != managed_ai_root().resolve()
        or not is_managed_ai_root(root)
    ):
        raise MediaTokenSyncError("仅本机托管媒体服务支持自动对齐凭据；远端请手动配置")
    if (root / ".env").is_symlink() or ai_extension_config_path().is_symlink():
        raise MediaTokenSyncError("凭据配置不是普通文件；请先检查存储路径")
    host, configured_port = resolve_configured_ai_endpoint()
    port = resolve_ai_listen_port(root)
    if not is_loopback_host(host) or configured_port != port or not 1 <= port <= 65535:
        raise MediaTokenSyncError("媒体服务连接地址与本机托管运行时不一致；请先核对地址")
    # Process environment is also used by plugin subprocesses, independent of the repo-settings cache.
    env_host = os.environ.get("AI_SERVER_HOST", "").strip()
    env_port = os.environ.get("AI_SERVER_PORT", "").strip()
    if env_host and not is_loopback_host(env_host) or env_port and (not env_port.isdigit() or int(env_port) != port):
        raise MediaTokenSyncError("媒体插件环境地址与本机托管运行时不一致；请先核对地址")
    existing = ext.get("base_url")
    if existing:
        if not isinstance(existing, str):
            raise MediaTokenSyncError("媒体连接配置格式无效")
        parsed = urlparse(existing if "://" in existing else "http://" + existing)
        if (
            parsed.scheme != "http"
            or parsed.username
            or parsed.password
            or not parsed.hostname
            or not is_loopback_host(parsed.hostname)
            or (parsed.port or 9099) != port
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            raise MediaTokenSyncError("媒体连接配置指向其它服务；请先核对地址")
    return port


def guard_running_service(root: Path, port: int, token: str, *, generated: bool) -> None:
    """Never introduce a credential the currently running service has not accepted."""
    try:
        workers_running = any(service_running(root, name) for name in ("api", "media", "fast"))
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                listener_running = True
        except ConnectionRefusedError:
            listener_running = False
        if not workers_running and not listener_running:
            return
        if not generated and listener_running:
            # An unprotected success is not proof that the running sidecar uses this value.
            url = f"http://127.0.0.1:{port}/api/media/tasks/runtime"
            with httpx.Client(timeout=2.0, trust_env=False, follow_redirects=False) as client:
                with client.stream("GET", url, headers={}) as response:
                    protected = response.status_code in (401, 403)
                if protected:
                    with client.stream("GET", url, headers={"Authorization": f"Bearer {token}"}) as response:
                        if response.status_code == 200:
                            return
        raise MediaTokenSyncError("本机媒体服务仍在运行，无法确认现有凭据有效；请先停止服务再对齐")
    except MediaTokenSyncError:
        raise
    except Exception:
        raise MediaTokenSyncError("无法核验本机媒体服务运行状态；请先停止服务再对齐") from None


def align_managed_media_token(
    *,
    ai_root: Path | None = None,
    recovery_id: str | None = None,
    prepare_bootstrap_config: bool = False,
    redis_url: str | None = None,
) -> MediaTokenSyncResult:
    """Explicit local operation: never rotate existing values or start/stop processes."""
    from pallas.console.cli.media_redis_install import media_redis_operation_lock

    root = ai_root or resolve_ai_repo_root()
    # Validate deployment before creating files/locks, including local source vs remote settings.
    try:
        validate_local_target(root, {})
        assert root is not None
        if prepare_bootstrap_config and not supports_managed_bootstrap_config(root):
            raise MediaTokenSyncError("当前媒体源码不支持受控配置安装；请先更新或使用旧版手动安装")
        ext_path = ai_extension_config_path()
        webui_path = repo_settings.repo_webui_settings_path()
        with (
            media_redis_operation_lock(),
            media_token_config_lock(ext_path),
            repo_settings.repo_webui_settings_lock(webui_path),
        ):
            recovery_path = token_recovery_path(ext_path)
            pending = load_token_recovery(recovery_path)
            if pending is not None:
                if pending.get("committed"):
                    recovery_path.unlink(missing_ok=True)
                else:
                    if (
                        pending.get("recovery_id") != recovery_id
                        or bool(pending.get("prepare_bootstrap_config")) != prepare_bootstrap_config
                    ):
                        raise MediaTokenSyncError("存在未完成的凭据恢复任务；请先核对")
                    port = validate_local_target(root, parse_json_doc(Snapshot.capture(ext_path)))
                    if time.time() - float(pending["created_at"]) > 7 * 86400:
                        raise MediaTokenSyncError("凭据恢复材料已超过自动恢复期限；请先人工核对")
                    guard_running_service(
                        root,
                        port,
                        as_token(pending["process_after"]),
                        generated=bool(pending["generated"]),
                    )
                    if redis_url is not None:
                        from pallas.console.cli.media_redis_install import checked_url

                        for entry in pending["files"]:
                            if entry["target"] == "ai_env":
                                after = decode_bytes(entry["after"])
                                if after is None or not any(
                                    (binding.key or "").upper() == "REDIS_URL"
                                    and checked_url(binding.value or "") == redis_url
                                    for binding in parse_stream(StringIO(after.decode("utf-8")))
                                ):
                                    raise MediaTokenSyncError("媒体队列配置已有其它修改；请先核对")
                    changed = apply_token_recovery(root, port, pending)
                    if recovery_id is None:
                        clear_token_recovery(recovery_path, pending)
                    return MediaTokenSyncResult(
                        changed=changed or bool(pending["files"]),
                        generated=bool(pending["generated"]),
                        restart_required=any(entry["target"] == "ai_env" for entry in pending["files"]),
                    )
            extension = Snapshot.capture(ext_path)
            ext = parse_json_doc(extension)
            port = validate_local_target(root, ext)
            webui = Snapshot.capture(webui_path)
            doc = parse_json_doc(webui)
            env = doc.get("env", {})
            if not isinstance(env, dict):
                raise MediaTokenSyncError("Bot 配置格式无效；请先修复配置")
            sidecar = Snapshot.capture(root / ".env")
            export = Snapshot.capture(repo_webui_export_toml_path())
            if sidecar.content is None:
                template = Snapshot.capture(root / ".env.example")
                if template.content is None:
                    raise MediaTokenSyncError("媒体运行时环境模板不存在")
                ai_text = template.content.decode("utf-8")
                if dotenv_tokens(ai_text, _AI_KEYS):
                    raise MediaTokenSyncError("环境模板含非空媒体凭据；请手动核对")
            else:
                ai_text = sidecar.content.decode("utf-8")

            known = dotenv_tokens(ai_text, _AI_KEYS) | token_values(env, _BOT_KEYS) | legacy_tokens()
            ext_token = as_token(ext.get("token"))
            if ext_token:
                known.add(ext_token)
            if len(known) > 1:
                raise MediaTokenSyncError("媒体凭据存在不同的既有值；未覆盖，需手动核对")
            generated = not known
            token = next(iter(known)) if known else secrets.token_urlsafe(32)

            # Compute all writes before touching any target.
            ai_text = align_template_port(ai_text, port, new=sidecar.content is None)
            ai_text = fill_ai_dotenv(ai_text, token)
            if prepare_bootstrap_config:
                ai_text = prepare_bootstrap_dotenv(ai_text)
            if redis_url is not None:
                ai_text = prepare_redis_dotenv(ai_text, redis_url, new=sidecar.content is None)
            ai_payload = ai_text.encode("utf-8")
            ext_payload = extension.content
            if not ext_token or not ext.get("base_url"):
                ext.setdefault("base_url", f"http://127.0.0.1:{port}")
                if not ext.get("base_url"):
                    ext["base_url"] = f"http://127.0.0.1:{port}"
                if not ext_token:
                    ext["token"] = token
                ext_payload = (json.dumps(ext, ensure_ascii=False, indent=2) + "\n").encode()
            plugin_keys = [key for key in env if key.upper() == "TTS_API_TOKEN"]
            plugin_changed = False
            if not plugin_keys:
                env["TTS_API_TOKEN"] = token
                plugin_changed = True
            else:
                for key in plugin_keys:
                    if not as_token(env[key]):
                        env[key] = token
                        plugin_changed = True
            # Include the default connection writeback in the same transaction, so
            # bootstrap cannot leave a later unjournaled configuration change.
            host_keys = {key.upper() for key in env}
            if not {"AI_SERVER_HOST", "AI_SERVER_PORT"} & host_keys:
                env["AI_SERVER_HOST"] = os.environ.get("AI_SERVER_HOST", "").strip() or "127.0.0.1"
                env["AI_SERVER_PORT"] = str(port)
                plugin_changed = True
            changes = [(sidecar, ai_payload)]
            if plugin_changed:
                doc["env"] = env
                doc["sections"] = rebuild_webui_json_sections(env)
                changes.extend((
                    (webui, (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode()),
                    (export, render_webui_export_toml(env, doc["sections"], source_path=webui_path).encode()),
                ))
            if ext_payload is not None:
                changes.append((extension, ext_payload))
            process_changed = not os.environ.get("TTS_API_TOKEN", "").strip()
            changed = False
            if process_changed or any(snapshot.content != content for snapshot, content in changes):
                pending = prepare_token_recovery(
                    recovery_path,
                    root,
                    port,
                    changes,
                    recovery_id=recovery_id,
                    token=token,
                    generated=generated,
                    process_changed=process_changed,
                    prepare_bootstrap_config=prepare_bootstrap_config,
                )
                try:
                    changed = apply_token_recovery(root, port, pending)
                except Exception:
                    try:
                        apply_token_recovery(root, port, pending, rollback=True)
                        clear_token_recovery(recovery_path, pending)
                    except Exception:
                        raise MediaTokenSyncError(
                            "凭据同步未能全部恢复；未启动服务，请先核对配置再重试",
                            status_code=503,
                        ) from None
                    raise MediaTokenSyncError(
                        "凭据同步失败，本次修改已恢复；未启动服务",
                        status_code=503,
                    ) from None
                if recovery_id is None:
                    clear_token_recovery(recovery_path, pending)
            return MediaTokenSyncResult(
                changed=changed or process_changed,
                generated=generated,
                restart_required=sidecar.content != ai_payload,
            )
    except MediaTokenSyncError:
        raise
    except Exception:
        # Never send paths, raw errors, or credentials back to the API/SSE.
        repo_settings.clear_merged_repo_settings_cache()
        raise MediaTokenSyncError("无法读取或同步媒体凭据配置；请先核对配置", status_code=503) from None

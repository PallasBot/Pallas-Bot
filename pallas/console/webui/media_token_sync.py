"""Explicit, fill-only credential alignment for the Bot's managed local media runtime."""

from __future__ import annotations

import json
import os
import re
import secrets
import socket
import stat
import tempfile
import tomllib
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from dotenv.parser import parse_stream
from pydantic import BaseModel

from pallas.console.cli.ai_ops import managed_ai_root, resolve_ai_repo_root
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
    finally:
        Path(tmp).unlink(missing_ok=True)


def commit_snapshots(changes: list[tuple[Snapshot, bytes]]) -> bool:
    """Rollback only our writes; detect out-of-band changes rather than overwrite them."""
    applied: list[tuple[Snapshot, bytes]] = []
    try:
        for snapshot, content in changes:
            if snapshot.content == content:
                continue
            current = Snapshot.capture(snapshot.path)
            if current.content != snapshot.content:
                raise MediaTokenSyncError("配置在同步期间发生变化；请重试")
            private_replace(snapshot.path, content)
            applied.append((snapshot, content))
        return bool(applied)
    except Exception:
        restored = True
        for snapshot, written in reversed(applied):
            try:
                if Snapshot.capture(snapshot.path).content != written:
                    restored = False
                    continue
                if snapshot.content is None:
                    snapshot.path.unlink(missing_ok=True)
                else:
                    private_replace(snapshot.path, snapshot.content, snapshot.mode or 0o600)
            except Exception:
                restored = False
        if not restored:
            # A crash/failed rollback leaves matching partial values; retry can detect/reuse them.
            raise MediaTokenSyncError(
                "凭据同步未能全部恢复；未启动服务，请先核对配置再重试",
                status_code=503,
            ) from None
        raise MediaTokenSyncError("凭据同步失败，本次修改已恢复；未启动服务", status_code=503) from None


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


def align_managed_media_token(*, ai_root: Path | None = None) -> MediaTokenSyncResult:
    """Explicit local operation: never rotate existing values or start/stop processes."""
    root = ai_root or resolve_ai_repo_root()
    # Validate deployment before creating files/locks, including local source vs remote settings.
    try:
        validate_local_target(root, {})
        assert root is not None
        ext_path = ai_extension_config_path()
        webui_path = repo_settings.repo_webui_settings_path()
        with media_token_config_lock(ext_path), repo_settings.repo_webui_settings_lock(webui_path):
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
            ai_payload = fill_ai_dotenv(ai_text, token).encode("utf-8")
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
            if process_changed or any(snapshot.content != content for snapshot, content in changes):
                guard_running_service(root, port, token, generated=generated)
            changed = commit_snapshots(changes)
            repo_settings.clear_merged_repo_settings_cache()
            # Plugin reads the process environment dynamically. Fill blanks only.
            if process_changed:
                os.environ["TTS_API_TOKEN"] = token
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

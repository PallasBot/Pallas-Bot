"""Local, authenticated settings for the AI sidecar's independent Redis connection."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import os
import re
import secrets
import stat
import tempfile
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import Literal
from urllib.parse import unquote, urlsplit

import redis
from dotenv.parser import parse_stream
from pydantic import BaseModel, Field

from pallas.console.cli.ai_ops import has_ai_ctl_entry, managed_ai_root, resolve_ai_repo_root, sibling_ai_root
from pallas.console.cli.ai_supervisor import (
    is_loopback_host,
    resolve_ai_listen_port,
    resolve_configured_ai_endpoint,
    running_in_docker,
)
from pallas.console.cli.media_redis_install import checked_url, local_media_redis
from pallas.console.cli.media_redis_runtime import MediaRedisError
from pallas.console.webui.ai_install_writeback import ai_extension_config_path
from pallas.console.webui.media_token_sync import (
    media_token_config_lock,
    recovery_process_state,
    sync_parent_directory,
    token_recovery_path,
)
from pallas.core.foundation.paths import DATA_ROOT, PROJECT_ROOT
from pallas.core.platform.ai_callback.media_task_ledger import list_media_tasks

_MAX_ENV = 1024 * 1024
_REVISION_KEY = secrets.token_bytes(32)
_AUTHORITY = re.compile(r"^[a-zA-Z0-9_.:-]+$")
_ASSIGNMENT = re.compile(
    r"(?P<prefix>\s*(?:export[^\S\r\n]+)?REDIS_URL[^\S\r\n]*=[^\S\r\n]*)"
    r"""(?:'(?:[^'\\\r\n]|\\.)*'|"(?:[^"\\\r\n]|\\.)*"|[^#\r\n]*?)"""
    r"(?P<suffix>(?:[ \t]+#[^\r\n]*)?[ \t]*(?:\r?\n)?)\Z",
    re.IGNORECASE,
)


class RedisEndpoint(BaseModel):
    scheme: Literal["redis", "rediss", "unix"]
    host: str | None = None
    port: int | None = None
    db: int | None = None
    has_auth: bool = False


class RedisSettingsSnapshot(BaseModel):
    source: Literal["file", "environment", "managed", "unconfigured", "remote"]
    reason_code: str
    conflict_sources: list[str] = Field(default_factory=list)
    editable: bool = False
    readonly_reason: str | None = None
    endpoint: RedisEndpoint | None = None
    revision: str = ""
    connection_ok: bool | None = None
    consumers_ok: bool | None = None
    running: bool | None = None
    restart_required: bool = False


class RedisProbeResult(BaseModel):
    ok: bool
    reason_code: str
    endpoint: RedisEndpoint | None = None


@dataclass(frozen=True, repr=False)
class EnvFile:
    stamp: tuple[int, int, int, int] | None
    content: bytes

    @classmethod
    def read(cls, path: Path) -> EnvFile:
        try:
            expected = path.lstat()
        except FileNotFoundError:
            return cls(None, b"")
        if not stat.S_ISREG(expected.st_mode) or expected.st_nlink != 1 or expected.st_size > _MAX_ENV:
            raise MediaRedisError("redis_config_invalid")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != (expected.st_dev, expected.st_ino):
                raise MediaRedisError("redis_config_invalid")
            content = stream.read(_MAX_ENV + 1)
            if len(content) > _MAX_ENV or info.st_mtime_ns != os.fstat(stream.fileno()).st_mtime_ns:
                raise MediaRedisError("redis_config_invalid")
        stamp = (info.st_dev, info.st_ino, info.st_mtime_ns, stat.S_IMODE(info.st_mode))
        return cls(stamp, content)


@dataclass(frozen=True, repr=False)
class Settings:
    snapshot: RedisSettingsSnapshot
    root: Path | None = None
    before: EnvFile | None = None
    url: str | None = None


def masked_endpoint(url: str | None) -> RedisEndpoint | None:
    if not url:
        return None
    try:
        parsed = urlsplit(url)
        if parsed.scheme == "unix":
            return RedisEndpoint(scheme="unix", has_auth=parsed.password is not None)
        if parsed.scheme not in {"redis", "rediss"} or not parsed.hostname or not _AUTHORITY.fullmatch(parsed.hostname):
            return None
        db_raw = parsed.path.removeprefix("/")
        return RedisEndpoint(
            scheme=parsed.scheme,
            host=parsed.hostname,
            port=parsed.port or 6379,
            db=int(db_raw or "0") if not db_raw or db_raw.isascii() and db_raw.isdigit() and len(db_raw) <= 9 else None,
            has_auth=parsed.password is not None or parsed.username is not None,
        )
    except ValueError:
        return None


def local_directory_trusted(path: Path) -> bool:
    """当前用户拥有目录；POSIX 下共享可写目标须有不可被他人穿越的父目录。"""
    if os.name != "posix":
        return True
    try:
        info = path.stat()
        if info.st_uid != os.geteuid():
            return False
        if not (info.st_mode & 0o022):
            return True
        for parent in path.parents:
            parent_info = parent.stat()
            if parent_info.st_uid == os.geteuid() and (parent_info.st_mode & 0o011) == 0:
                return True
    except OSError:
        return False
    return False


def local_settings_root() -> tuple[Path | None, str]:
    root = resolve_ai_repo_root()
    host, port = resolve_configured_ai_endpoint(read_only=True)
    if running_in_docker() or not is_loopback_host(host) or not is_loopback_host(os.environ.get("AI_SERVER_HOST", "")):
        return None, "redis_deployment_managed"
    if root is None:
        # Missing runtime is not authority to invent a writable directory.
        return None, "redis_external_required"
    managed = DATA_ROOT / "runtimes" / "pallas-bot-ai"
    sibling = PROJECT_ROOT.parent / "Pallas-Bot-AI"
    from pallas.console.cli.ai_ops import management_settings

    settings = management_settings()
    trusted = next((p for p in (managed, sibling) if p == root), None)
    if settings.get("managed") and settings.get("selected") == str(root):
        trusted = root
    if trusted is None or root not in {managed_ai_root(), sibling_ai_root()}:
        return None, "redis_target_untrusted"
    try:
        if trusted.is_symlink() or trusted.resolve(strict=True) != trusted or not trusted.is_dir():
            return None, "redis_target_untrusted"
        if not local_directory_trusted(trusted):
            return None, "redis_target_untrusted"
        if not has_ai_ctl_entry(root) or resolve_ai_listen_port(root) != port:
            return None, "redis_target_untrusted"
    except OSError:
        return None, "redis_target_untrusted"
    return root, ""


def runtime_running(root: Path) -> bool | None:
    """Refused local API port and known worker PID state, never a remote request."""
    try:
        logs = root / "logs"
        if logs.is_symlink() or (logs.exists() and not logs.is_dir()):
            return None
        for role in ("api", "media", "fast"):
            marker = logs / f"{role}.pid"
            try:
                info = marker.lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_size > 64:
                return None
            raw = marker.read_text(encoding="ascii").strip()
            if not raw.isdigit() or int(raw) <= 0:
                return None
        state = recovery_process_state(root, resolve_ai_listen_port(root))
        return bool(state["listener"] or any(row["running"] for row in state["workers"].values()))
    except (OSError, ValueError):
        return None


def read_settings(*, probe: bool = False) -> Settings:
    root, why = local_settings_root()
    if root is None:
        return Settings(
            RedisSettingsSnapshot(
                source="remote" if why == "redis_deployment_managed" else "unconfigured",
                reason_code=why,
                readonly_reason=why,
            )
        )
    try:
        before = EnvFile.read(root / ".env")
        decision = local_media_redis(root, probe=False)
        connection_ok = None
        checked_reason = decision.public.reason_code
        if probe and decision.connection is not None:
            checked = local_media_redis(root)
            checked_reason = checked.public.reason_code
            connection_ok = (
                False
                if checked_reason == "redis_connection_failed"
                else True
                if checked_reason in {"redis_external_configured", "redis_managed_verified"}
                else None
            )
        source = {
            "ai_file": "file",
            "file": "file",
            "environment": "environment",
            "managed": "managed",
            "unconfigured": "unconfigured",
            "remote": "remote",
        }[decision.config_source]
        url = decision.connection.url if decision.connection else None
        why = decision.public.reason_code
        conflict = list(decision.public.conflict_sources)
        revision = hmac.new(
            _REVISION_KEY,
            repr((str(root), before.stamp, decision.revision)).encode() + b"\0" + before.content,
            hashlib.sha256,
        ).hexdigest()
        running = runtime_running(root)
        readonly = None
        if conflict or why == "redis_config_invalid":
            readonly = why
        elif source in {"environment", "managed", "remote"}:
            readonly = f"redis_{source}_maintained"
        elif url and not standard_url(url):
            readonly = "redis_special_connection"
        elif recovery_pending():
            readonly = "redis_recovery_pending"
        elif running is None:
            readonly = "redis_runtime_unknown"
        elif running:
            readonly = "redis_runtime_running"
        return Settings(
            RedisSettingsSnapshot(
                source=source,
                reason_code=checked_reason,
                conflict_sources=conflict,
                editable=readonly is None,
                readonly_reason=readonly,
                endpoint=masked_endpoint(url),
                revision=revision,
                connection_ok=connection_ok,
                running=running,
            ),
            root,
            before,
            url,
        )
    except (KeyError, OSError, MediaRedisError, UnicodeError, ValueError):
        return Settings(
            RedisSettingsSnapshot(
                source="unconfigured",
                reason_code="redis_config_invalid",
                readonly_reason="redis_config_invalid",
            )
        )


def standard_url(url: str) -> bool:
    try:
        parsed = urlsplit(checked_url(url))
        return (
            parsed.scheme in {"redis", "rediss"}
            and not parsed.query
            and not parsed.fragment
            and "?" not in url
            and "#" not in url
            and re.fullmatch(r"/?[0-9]{0,9}", parsed.path) is not None
            and not any(ch in url for ch in "\\${}")
            and all(ord(ch) >= 32 for ch in unquote(url))
        )
    except (MediaRedisError, ValueError):
        return False


def candidate_target(url: str) -> tuple[str, RedisEndpoint]:
    if not standard_url(url):
        raise MediaRedisError("redis_config_invalid")
    endpoint = masked_endpoint(url)
    if endpoint is None or not endpoint.host:
        raise MediaRedisError("redis_config_invalid")
    try:
        ip = ipaddress.ip_address("127.0.0.1" if endpoint.host == "localhost" else endpoint.host)
        allowed = {
            ipaddress.ip_address(x.strip())
            for x in os.environ.get("PALLAS_MEDIA_REDIS_ALLOWED_IPS", "").split(",")
            if x.strip()
        }
    except ValueError:
        raise MediaRedisError("redis_target_forbidden") from None
    if not ip.is_loopback and ip not in allowed:
        raise MediaRedisError("redis_target_forbidden")
    return str(ip), endpoint


class FixedAddressConnection(redis.Connection):
    """Resolve no workstation DNS for a submitted address; retain host for TLS SNI."""

    def __init__(self, *, connect_address: str, **kwargs):
        self.connect_address = connect_address
        super().__init__(**kwargs)

    def _connect(self):
        host = self.host
        self.host = self.connect_address
        try:
            return super()._connect()
        finally:
            self.host = host


class FixedAddressTlsConnection(redis.SSLConnection, FixedAddressConnection):
    pass


def broker_client(url: str, *, candidate: bool):
    endpoint = masked_endpoint(url)
    if endpoint is None or endpoint.host is None or not standard_url(url):
        raise MediaRedisError("redis_special_connection")
    if candidate:
        address, _ = candidate_target(url)
    else:
        address = "127.0.0.1" if endpoint.host == "localhost" else endpoint.host
    parsed = urlsplit(url)
    tls = endpoint.scheme == "rediss"
    pool = redis.ConnectionPool(
        connection_class=FixedAddressTlsConnection if tls else FixedAddressConnection,
        host=endpoint.host,
        connect_address=address,
        port=endpoint.port,
        db=endpoint.db,
        username=unquote(parsed.username) if parsed.username is not None else None,
        password=unquote(parsed.password) if parsed.password is not None else None,
        socket_connect_timeout=0.8,
        socket_timeout=0.8,
        protocol=2,
        decode_responses=True,
        lib_name=None,
        lib_version=None,
        **({"ssl_cert_reqs": "required", "ssl_check_hostname": True} if tls else {}),
    )
    return redis.Redis.from_pool(pool)


def probe_redis_connection(url: str, *, candidate: bool) -> RedisProbeResult:
    endpoint = candidate_target(url)[1] if candidate else masked_endpoint(url)
    try:
        with broker_client(url, candidate=candidate) as client:
            ok = client.ping() is True
    except MediaRedisError:
        raise
    except Exception:
        ok = False
    return RedisProbeResult(
        ok=ok, reason_code="redis_external_configured" if ok else "redis_connection_failed", endpoint=endpoint
    )


def recovery_pending() -> bool:
    # A committed but not yet removed journal is deliberately treated as busy.
    path = token_recovery_path(ai_extension_config_path(read_only=True))
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def check_revision(settings: Settings, revision: str) -> None:
    if not settings.snapshot.revision or not hmac.compare_digest(settings.snapshot.revision, revision):
        raise MediaRedisError("redis_revision_stale")
    if not settings.snapshot.editable:
        raise MediaRedisError(settings.snapshot.readonly_reason or "redis_settings_readonly")


def candidate_probe(url: str | None, revision: str | None) -> RedisProbeResult:
    settings = read_settings()
    if url is not None:
        check_revision(settings, revision or "")
        return probe_redis_connection(url, candidate=True)
    if not settings.url or settings.snapshot.conflict_sources:
        raise MediaRedisError("redis_settings_readonly")
    return probe_redis_connection(settings.url, candidate=False)


def replace_redis_line(original: bytes, url: str) -> bytes:
    text = original.decode("utf-8")
    bindings = list(parse_stream(StringIO(text)))
    found = [b for b in bindings if (b.key or "").upper() == "REDIS_URL"]
    if len(found) > 1 or any(b.error for b in bindings):
        raise MediaRedisError("redis_config_invalid")
    newline = "\r\n" if "\r\n" in text else "\n"
    escaped = url.replace("'", "\\'")
    line = f"REDIS_URL='{escaped}'"
    if found:
        raw = found[0].original.string
        match = _ASSIGNMENT.fullmatch(raw)
        if match is None:
            raise MediaRedisError("redis_config_invalid")
        prefix, suffix = match.group("prefix", "suffix")
        line = f"{prefix}'{escaped}'{suffix}"
        result = "".join(line if b is found[0] else b.original.string for b in bindings)
    else:
        result = text + (newline if text and not text.endswith("\n") else "") + line + newline
    values = [b.value for b in parse_stream(StringIO(result)) if (b.key or "").upper() == "REDIS_URL"]
    if values != [url]:
        raise MediaRedisError("redis_config_invalid")
    return result.encode("utf-8")


def write_env(path: Path, before: EnvFile, updated: bytes) -> None:
    def replace(expected: EnvFile, content: bytes) -> tuple[int, int]:
        fd, name = tempfile.mkstemp(dir=path.parent, prefix=".redis-env-")
        tmp = Path(name)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            tmp.chmod(before.stamp[3] if before.stamp else 0o600)
            info = tmp.stat()
            if EnvFile.read(path) != expected:
                raise MediaRedisError("redis_revision_stale")
            tmp.replace(path)
            return info.st_dev, info.st_ino
        finally:
            tmp.unlink(missing_ok=True)

    identity = replace(before, updated)
    try:
        sync_parent_directory(path)
        live = EnvFile.read(path)
        if not live.stamp or live.stamp[:2] != identity or live.content != updated:
            raise MediaRedisError("redis_revision_stale")
    except (MediaRedisError, OSError):
        try:
            live = EnvFile.read(path)
            if live.stamp and live.stamp[:2] == identity and live.content == updated:
                if before.stamp is None:
                    if EnvFile.read(path) == live:
                        path.unlink()
                else:
                    replace(live, before.content)
                sync_parent_directory(path)
        except (MediaRedisError, OSError):
            raise MediaRedisError("redis_write_recheck") from None
        raise MediaRedisError("redis_write_recheck") from None


def save_connection(url: str, revision: str) -> RedisSettingsSnapshot:
    from pallas.console.cli.media_redis_install import media_redis_operation_lock
    from pallas.console.cli.media_redis_runtime import verify_media_redis_drained

    candidate_target(url)
    with media_redis_operation_lock(), media_token_config_lock():
        settings = read_settings()
        check_revision(settings, revision)
        assert settings.root is not None
        assert settings.before is not None
        if recovery_pending():
            raise MediaRedisError("redis_recovery_pending")
        if list_media_tasks(state="active", limit=1)["total"]:
            raise MediaRedisError("redis_tasks_pending")
        if not probe_redis_connection(url, candidate=True).ok:
            raise MediaRedisError("redis_connection_failed")
        if settings.url == url:
            return settings.snapshot.model_copy(update={"connection_ok": True})
        if settings.url:
            try:
                with broker_client(settings.url, candidate=False) as client:
                    old_endpoint = masked_endpoint(settings.url)
                    assert old_endpoint is not None
                    verify_media_redis_drained(client, client_db=old_endpoint.db)
            except MediaRedisError:
                raise
            except Exception:
                raise MediaRedisError("redis_drain_unknown") from None
        latest = read_settings()
        check_revision(latest, revision)
        if list_media_tasks(state="active", limit=1)["total"]:
            raise MediaRedisError("redis_tasks_pending")
        updated = replace_redis_line(settings.before.content, url)
        write_env(settings.root / ".env", settings.before, updated)
        return read_settings().snapshot.model_copy(update={"connection_ok": True, "restart_required": True})

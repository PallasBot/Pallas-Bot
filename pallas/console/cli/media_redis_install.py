"""Read-only selection of the media runtime's Redis, not the Bot's broker."""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
from contextlib import nullcontext
from dataclasses import dataclass, field
from io import StringIO
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit

from dotenv.parser import parse_stream
from pydantic import BaseModel

from pallas.console.cli.media_redis_package import materialize_redis_binary, verified_platform_package
from pallas.console.cli.media_redis_runtime import (
    MediaRedisConnection,
    MediaRedisError,
    MediaRedisRuntime,
    explicit_redis_choice,
    native_supported,
)

if TYPE_CHECKING:
    from pathlib import Path

    from pallas.console.cli.media_redis_package import PlatformPackage


class MediaRedisPlan(BaseModel):
    source: Literal["external", "will_create", "managed", "needs_recheck", "external_required"]
    reason_code: str
    package_version: str | None = None


@dataclass(frozen=True)
class MediaRedisDecision:
    public: MediaRedisPlan
    revision: tuple[Any, ...]
    connection: MediaRedisConnection | None = field(default=None, repr=False)
    package: PlatformPackage | None = None

    @property
    def ready(self) -> bool:
        return self.public.reason_code in {
            "redis_external_configured",
            "redis_managed_verified",
            "redis_managed_create",
            "redis_managed_restart",
        }


def url_digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def checked_url(value: str) -> str:
    url = value.strip()
    if not url:
        return ""
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme not in {"redis", "rediss", "unix"}
            or (parsed.scheme != "unix" and (not parsed.hostname or parsed.port == 0))
            or (parsed.scheme == "unix" and not parsed.path)
            or "${" in url
            or any(char.isspace() or ord(char) < 32 for char in url)
        ):
            raise ValueError
    except ValueError:
        raise MediaRedisError("redis_config_invalid") from None
    return url


def configured_ai_redis(root: Path | None) -> str:
    if root is None:
        return ""
    path = root / ".env"
    if not (path.exists() or path.is_symlink()):
        return ""
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > 1024 * 1024:
            raise ValueError
        values = []
        for binding in parse_stream(StringIO(path.read_text(encoding="utf-8"))):
            if binding.error:
                raise ValueError
            if (binding.key or "").upper() == "REDIS_URL":
                values.append(checked_url(binding.value or ""))
        if len(values) > 1:
            raise ValueError
        return values[0] if values else ""
    except (OSError, ValueError, UnicodeError):
        raise MediaRedisError("redis_config_invalid") from None


def ai_dotenv_revision(root: Path | None) -> tuple[Any, ...]:
    if root is None:
        return ("missing",)
    path = root / ".env"
    if not (path.exists() or path.is_symlink()):
        return ("missing",)
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > 1024 * 1024:
            raise ValueError
        return (info.st_dev, info.st_ino, info.st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest())
    except (OSError, ValueError):
        raise MediaRedisError("redis_config_invalid") from None


def inherited_ai_redis() -> tuple[str, str]:
    """Generic REDIS_URL is inherited by AI, but is not AI-only authority.

    The existing AI-specific PALLAS_REDIS_URL override is explicit. Even then,
    a different actual inherited REDIS_URL must not silently win.
    """
    return checked_url(os.environ.get("REDIS_URL", "")), checked_url(os.environ.get("PALLAS_REDIS_URL", ""))


def ping_external(url: str) -> bool:
    try:
        import redis

        with redis.Redis.from_url(url, socket_connect_timeout=1, socket_timeout=1) as client:
            return client.ping() is True
    except Exception:
        return False


def select_media_redis(
    root: Path | None, *, target: Path, allow_managed: bool, host: str = "127.0.0.1", docker: bool = False
) -> MediaRedisDecision:
    """No writes, downloads, or new connections to an inferred default broker."""
    # Bind the reviewed target/parent identity without making the target directory.
    ancestor = target
    while not ancestor.exists() and ancestor != ancestor.parent:
        ancestor = ancestor.parent
    try:
        stat_result = ancestor.stat()
        revision: tuple[Any, ...] = (str(target.absolute()), stat_result.st_dev, stat_result.st_ino)
    except OSError:
        revision = (str(target.absolute()), "target_unknown")

    def decision(
        source: Literal["external", "will_create", "managed", "needs_recheck", "external_required"],
        reason: str,
        connection: MediaRedisConnection | None = None,
        package: PlatformPackage | None = None,
    ) -> MediaRedisDecision:
        public = MediaRedisPlan(source=source, reason_code=reason, package_version=package.version if package else None)
        return MediaRedisDecision(
            public, (*revision, source, reason, package.revision if package else ()), connection, package
        )

    try:
        env_revision = ai_dotenv_revision(root)
        configured = configured_ai_redis(root)
        inherited, ai_override = inherited_ai_redis()
        if env_revision != ai_dotenv_revision(root):
            raise MediaRedisError("redis_config_invalid")
        revision += (env_revision, *(url_digest(value) for value in (configured, inherited, ai_override)))
        explicit = explicit_redis_choice(configured, ai_override)
        if explicit is not None:
            explicit_redis_choice(explicit.url, inherited)
    except MediaRedisError as exc:
        return decision("needs_recheck", str(exc))
    if root is not None:
        state_dir = root / ".pallas-media-redis"
        if state_dir.exists() or state_dir.is_symlink():
            try:
                if not allow_managed:
                    raise MediaRedisError("redis_managed_recheck")
                service = MediaRedisRuntime(root, host=host, docker=docker)
                inspection = service.inspect()
                revision += inspection.revision
                if inspection.connection is not None and (
                    explicit is None or explicit.url == inspection.connection.url
                ):
                    if inherited and inherited != inspection.connection.url:
                        return decision("needs_recheck", "redis_configuration_conflict")
                    package = verified_platform_package()
                    # Existing ownership evidence does not authenticate arbitrary
                    # binary bytes. Only the pinned platform package may be started/reused.
                    if (
                        package is None
                        or inspection.binary_version != package.server_version
                        or inspection.revision[-1] != package.redis.member_sha256
                        or inspection.dependency_sha256 != package.dependency.member_sha256
                        or inspection.phase == "starting"
                    ):
                        return decision("needs_recheck", "redis_managed_recheck")
                    return decision(
                        "managed",
                        "redis_managed_verified" if inspection.running else "redis_managed_restart",
                        inspection.connection,
                        package,
                    )
            except (MediaRedisError, OSError):
                return decision("needs_recheck", "redis_managed_recheck")
    if explicit is not None:
        return decision(
            "external",
            "redis_external_configured" if ping_external(explicit.url) else "redis_connection_failed",
            explicit,
        )
    if inherited:
        # REDIS_URL may have come from the Bot's repo/global config. Never adopt it.
        return decision("external_required", "redis_external_required")
    if not allow_managed or docker or not native_supported():
        return decision("external_required", "redis_external_required")
    # For new roots, allow a confirmed clone to establish the marker. Existing
    # roots must already have the marker and strict ownership.
    try:
        if root is not None:
            MediaRedisRuntime(root, host=host, docker=docker)
        if target.absolute() != target.resolve() or not ancestor.is_dir() or not os.access(ancestor, os.W_OK | os.X_OK):
            raise MediaRedisError("redis_managed_recheck")
        if shutil.disk_usage(ancestor).free < 128 * 1024**2:
            return decision("external_required", "redis_package_unavailable")
    except (MediaRedisError, OSError):
        return decision("external_required", "redis_external_required")
    package = verified_platform_package()
    if package is None:
        return decision("external_required", "redis_package_unavailable")
    return decision("will_create", "redis_managed_create", package=package)


@dataclass(frozen=True)
class PreparedMediaRedis:
    connection: MediaRedisConnection
    decision: MediaRedisPlan
    created: bool = False


def local_media_redis(root: Path) -> MediaRedisDecision:
    from pallas.console.cli.ai_ops import managed_ai_root
    from pallas.console.cli.ai_supervisor import resolve_configured_ai_endpoint, running_in_docker

    host, _ = resolve_configured_ai_endpoint(read_only=True)
    return select_media_redis(
        root,
        target=root,
        allow_managed=root.resolve() == managed_ai_root().resolve(),
        host=host,
        docker=running_in_docker(),
    )


def same_selection(left: MediaRedisDecision, right: MediaRedisDecision, *, just_cloned: bool = False) -> bool:
    # Only the caller that just created/verified an official checkout can
    # replace the confirmed ancestor inode with its new managed directory inode.
    left_revision = left.revision[3:] if just_cloned else left.revision
    right_revision = right.revision[3:] if just_cloned else right.revision
    return (
        left.revision[:1] == right.revision[:1]
        and left.public == right.public
        and left.connection == right.connection
        and left.package == right.package
        and left_revision == right_revision
    )


def prepare_install_redis(
    root: Path,
    *,
    expected: MediaRedisDecision,
    confirmed_creation: bool,
    allow_start: bool,
    coordinator_locked: bool = False,
) -> PreparedMediaRedis:
    """Shared CLI/WebUI mutation; caller must have durably recorded its intent."""
    from pallas.console.cli.ai_supervisor import resolve_configured_ai_endpoint, running_in_docker

    live = local_media_redis(root)
    if not same_selection(live, expected) or not live.ready:
        raise MediaRedisError("redis_plan_stale")
    if live.connection is not None and live.connection.source == "external":
        return PreparedMediaRedis(live.connection, live.public)
    if live.public.source == "will_create" and (not confirmed_creation or not allow_start):
        raise MediaRedisError("redis_not_confirmed")
    if live.public.reason_code == "redis_managed_restart" and not allow_start:
        raise MediaRedisError("redis_not_confirmed")
    host, _ = resolve_configured_ai_endpoint(read_only=True)
    if live.package is None:
        raise MediaRedisError("redis_package_unavailable")
    service = MediaRedisRuntime(root, host=host, docker=running_in_docker())
    with nullcontext() if coordinator_locked else service.install_lock():
        again = local_media_redis(root)
        if not same_selection(live, again):
            raise MediaRedisError("redis_plan_stale")
        if live.public.source == "will_create":
            if not confirmed_creation or not allow_start:
                raise MediaRedisError("redis_not_confirmed")
            with materialize_redis_binary(live.package, target=root) as binary:
                # No other source may have appeared while downloading.
                if not same_selection(live, local_media_redis(root)):
                    raise MediaRedisError("redis_plan_stale")
                connection = service.start(binary)
            created = True
        else:
            if live.connection is None:
                raise MediaRedisError("redis_managed_recheck")
            if live.public.reason_code == "redis_managed_restart" and not allow_start:
                raise MediaRedisError("redis_not_confirmed")
            connection = service.start(live.package.staged_binary(), configured_url=live.connection.url)
            created = False
        if connection.source != "managed":
            raise MediaRedisError("redis_plan_stale")
        checked = service.inspect()
        if not checked.running or checked.connection != connection:
            raise MediaRedisError("redis_managed_recheck")
        return PreparedMediaRedis(
            connection,
            MediaRedisPlan(
                source="managed", reason_code="redis_managed_verified", package_version=live.package.version
            ),
            created,
        )


def media_redis_coordination(root: Path, decision: MediaRedisDecision):
    """Keep this lock through the actual AI child mutation."""
    if decision.public.source not in {"managed", "will_create"}:
        return nullcontext()
    from pallas.console.cli.ai_supervisor import resolve_configured_ai_endpoint, running_in_docker

    host, _ = resolve_configured_ai_endpoint(read_only=True)
    return MediaRedisRuntime(root, host=host, docker=running_in_docker()).install_lock()


def ai_redis_environment(env: dict[str, str], connection: MediaRedisConnection | None) -> dict[str, str]:
    """Pass Redis only into the child, never mutate Bot's environment."""
    env = dict(env)
    env["PALLAS_SKIP_REDIS"] = "1"
    if connection is not None:
        env["REDIS_URL"] = connection.url
        env["PALLAS_REDIS_URL"] = connection.url
    else:
        env.pop("REDIS_URL", None)
        env.pop("PALLAS_REDIS_URL", None)
    return env


def redis_bootstrap_connection(root: Path) -> MediaRedisConnection:
    """Normal runtime starts may reuse a known instance but may never provision one."""
    decision = local_media_redis(root)
    if (
        not decision.ready
        or decision.public.source == "will_create"
        or decision.connection is None
        or (decision.public.source == "managed" and configured_ai_redis(root) != decision.connection.url)
    ):
        raise MediaRedisError("redis_not_confirmed")
    return prepare_install_redis(root, expected=decision, confirmed_creation=False, allow_start=True).connection

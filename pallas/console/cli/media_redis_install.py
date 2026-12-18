"""Read-only selection of the media runtime's Redis, not the Bot's broker."""

from __future__ import annotations

import hashlib
import os
import stat
from dataclasses import dataclass, field
from io import StringIO
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit

from dotenv.parser import parse_stream
from pydantic import BaseModel

from pallas.console.cli.media_redis_runtime import (
    MediaRedisConnection,
    MediaRedisError,
    MediaRedisRuntime,
    explicit_redis_choice,
    native_supported,
)

if TYPE_CHECKING:
    from pathlib import Path


class MediaRedisPlan(BaseModel):
    source: Literal["external", "will_create", "managed", "needs_recheck", "external_required"]
    reason_code: str
    package_version: str | None = None


@dataclass(frozen=True)
class MediaRedisDecision:
    public: MediaRedisPlan
    revision: tuple[Any, ...]
    connection: MediaRedisConnection | None = field(default=None, repr=False)

    @property
    def ready(self) -> bool:
        return self.public.reason_code in {
            "redis_external_configured",
            "redis_managed_verified",
            "redis_managed_create",
        }


def verified_platform_package() -> None:
    """No native distribution is eligible until a validated package pin is shipped."""
    return None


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
        version: str | None = None,
    ) -> MediaRedisDecision:
        public = MediaRedisPlan(source=source, reason_code=reason, package_version=version)
        return MediaRedisDecision(public, (*revision, source, reason, version), connection)

    try:
        configured = configured_ai_redis(root)
        inherited, ai_override = inherited_ai_redis()
        revision += tuple(url_digest(value) for value in (configured, inherited, ai_override))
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
                if explicit is None or (
                    inspection.connection is not None and explicit.url == inspection.connection.url
                ):
                    if inspection.connection is None or not inspection.running:
                        return decision("needs_recheck", "redis_managed_recheck")
                    if inherited and inherited != inspection.connection.url:
                        return decision("needs_recheck", "redis_configuration_conflict")
                    return decision("managed", "redis_managed_verified", inspection.connection)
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
    # The future platform package must be authenticated in the pinned manifest.
    # Existing system commands or arbitrary ENV paths are not trusted packages.
    return decision("external_required", "redis_package_unavailable")

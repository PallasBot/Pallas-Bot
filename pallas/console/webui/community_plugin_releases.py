"""Official community-index release versions for store display."""

from __future__ import annotations

import asyncio
import json
import re
import time
from typing import TYPE_CHECKING, Any

import httpx
from nonebot import logger

from pallas.core.foundation.fs_lock import atomic_write_text, interprocess_file_lock
from pallas.core.foundation.paths import PROJECT_ROOT

from .community_plugin_index import INDEX_FETCH_TIMEOUT_S

if TYPE_CHECKING:
    from pathlib import Path

LATEST_RELEASES_URL = "https://raw.githubusercontent.com/PallasBot/community-plugin-index/results/latest-releases.json"
LATEST_RELEASES_CACHE_REL = "data/pallas_config/community_plugin_latest_releases.json"
LATEST_RELEASES_REFRESH_INTERVAL_S = 60 * 60
MAX_LATEST_RELEASES_BYTES = 1024 * 1024

_PLUGIN_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_VERSION_RE = re.compile(r"^(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)$")
_TAG_RE = re.compile(r"^v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)$")
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
_OWNER_RE = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?"
_REPOSITORY_RE = r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,99}"
_RELEASE_REPOSITORY_RE = re.compile(rf"^https://github\.com/({_OWNER_RE})/({_REPOSITORY_RE})$")
_INDEX_REPOSITORY_RE = re.compile(
    rf"^https://github\.com/({_OWNER_RE})/({_REPOSITORY_RE}?)(?:\.git)?/?$",
    re.IGNORECASE,
)

_refresh_generation = 0
_last_started_ns = 0
_refresh_task: asyncio.Task[None] | None = None


class CommunityReleaseError(Exception):
    """Invalid or unavailable official release snapshot."""


def _validate_release(plugin_id: object, raw: object) -> dict[str, str]:
    if not isinstance(plugin_id, str) or not _PLUGIN_ID_RE.fullmatch(plugin_id):
        raise CommunityReleaseError("Release snapshot contains an invalid plugin ID")
    if not isinstance(raw, dict) or set(raw) != {"repository", "version", "tag", "commit"}:
        raise CommunityReleaseError(f"Release snapshot entry [{plugin_id}] has an invalid shape")
    repository = raw.get("repository")
    version = raw.get("version")
    tag = raw.get("tag")
    commit = raw.get("commit")
    if not isinstance(repository, str) or not _RELEASE_REPOSITORY_RE.fullmatch(repository):
        raise CommunityReleaseError(f"Release snapshot entry [{plugin_id}] has an invalid repository")
    if not isinstance(version, str) or not _VERSION_RE.fullmatch(version):
        raise CommunityReleaseError(f"Release snapshot entry [{plugin_id}] has an invalid version")
    if not isinstance(tag, str) or not _TAG_RE.fullmatch(tag):
        raise CommunityReleaseError(f"Release snapshot entry [{plugin_id}] has an invalid tag")
    if tag != f"v{version}":
        raise CommunityReleaseError(f"Release snapshot entry [{plugin_id}] has mismatched tag and version")
    if not isinstance(commit, str) or not _COMMIT_RE.fullmatch(commit):
        raise CommunityReleaseError(f"Release snapshot entry [{plugin_id}] has an invalid commit")
    return {"repository": repository, "version": version, "tag": tag, "commit": commit}


def parse_latest_releases_document(raw: object) -> dict[str, dict[str, str]]:
    if (
        not isinstance(raw, dict)
        or set(raw) != {"schema_version", "plugins"}
        or type(raw.get("schema_version")) is not int
        or raw["schema_version"] != 2
        or not isinstance(raw.get("plugins"), dict)
    ):
        raise CommunityReleaseError("Release snapshot does not match schema v2")
    return {plugin_id: _validate_release(plugin_id, item) for plugin_id, item in raw["plugins"].items()}


def _repository_identity(raw: object, *, allow_git_suffix: bool) -> tuple[str, str] | None:
    if not isinstance(raw, str):
        return None
    pattern = _INDEX_REPOSITORY_RE if allow_git_suffix else _RELEASE_REPOSITORY_RE
    match = pattern.fullmatch(raw.strip())
    if not match:
        return None
    owner, repository = match.groups()
    if allow_git_suffix and repository.lower().endswith(".git"):
        repository = repository[:-4]
    if not repository:
        return None
    return owner.casefold(), repository.casefold()


def _version_tuple(raw: object) -> tuple[str, str, str] | None:
    if not isinstance(raw, str) or not _VERSION_RE.fullmatch(raw):
        return None
    major, minor, patch = raw.split(".")
    return major, minor, patch


def _version_is_lower(candidate: tuple[str, str, str], baseline: tuple[str, str, str]) -> bool:
    for candidate_part, baseline_part in zip(candidate, baseline, strict=True):
        if len(candidate_part) != len(baseline_part):
            return len(candidate_part) < len(baseline_part)
        if candidate_part != baseline_part:
            return candidate_part < baseline_part
    return False


def apply_latest_release_versions(
    plugins: list[dict[str, Any]],
    latest_releases: dict[str, dict[str, str]],
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for entry in plugins:
        plugin_id = entry.get("plugin_id")
        release = latest_releases.get(plugin_id) if isinstance(plugin_id, str) else None
        if isinstance(release, dict):
            try:
                validated = _validate_release(plugin_id, release)
            except CommunityReleaseError:
                validated = None
            if validated is not None and _repository_identity(
                entry.get("repository_url"), allow_git_suffix=True
            ) == _repository_identity(validated["repository"], allow_git_suffix=False):
                baseline = _version_tuple(entry.get("version"))
                release_version = _version_tuple(validated["version"])
                if (
                    baseline is not None
                    and release_version is not None
                    and _version_is_lower(release_version, baseline)
                ):
                    result.append(entry)
                    continue
                result.append({**entry, "version": validated["version"]})
                continue
        result.append(entry)
    return result


def _cache_path() -> Path:
    return PROJECT_ROOT / LATEST_RELEASES_CACHE_REL


def _read_cached_snapshot() -> tuple[dict[str, dict[str, str]], int] | None:
    path = _cache_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if (
        not isinstance(raw, dict)
        or set(raw) != {"source", "fetched_at_ns", "snapshot"}
        or raw.get("source") != LATEST_RELEASES_URL
        or type(raw.get("fetched_at_ns")) is not int
        or raw["fetched_at_ns"] < 0
        or raw["fetched_at_ns"] > time.time_ns()
    ):
        return None
    try:
        releases = parse_latest_releases_document(raw.get("snapshot"))
    except CommunityReleaseError:
        logger.warning("Cached community release snapshot at path [{}] is invalid", path)
        return None
    return releases, raw["fetched_at_ns"]


def load_cached_latest_releases() -> dict[str, dict[str, str]]:
    cached = _read_cached_snapshot()
    return cached[0] if cached is not None else {}


async def fetch_latest_releases() -> dict[str, dict[str, str]]:
    try:
        async with httpx.AsyncClient(timeout=INDEX_FETCH_TIMEOUT_S, follow_redirects=False) as client:
            async with client.stream("GET", LATEST_RELEASES_URL) as response:
                if 300 <= response.status_code < 400:
                    raise CommunityReleaseError("Official release snapshot redirects are not accepted")
                response.raise_for_status()
                content_length = response.headers.get("content-length")
                if content_length is not None:
                    try:
                        declared_size = int(content_length)
                    except ValueError as exc:
                        raise CommunityReleaseError("Official release snapshot has invalid Content-Length") from exc
                    if declared_size < 0 or declared_size > MAX_LATEST_RELEASES_BYTES:
                        raise CommunityReleaseError("Official release snapshot exceeds the size limit")
                chunks: list[bytes] = []
                body_size = 0
                async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                    body_size += len(chunk)
                    if body_size > MAX_LATEST_RELEASES_BYTES:
                        raise CommunityReleaseError("Official release snapshot exceeds the size limit")
                    chunks.append(chunk)
                raw = json.loads(b"".join(chunks))
    except httpx.HTTPError as exc:
        raise CommunityReleaseError("Official release snapshot request failed") from exc
    except (json.JSONDecodeError, ValueError) as exc:
        raise CommunityReleaseError("Official release snapshot is not valid JSON") from exc
    return parse_latest_releases_document(raw)


def _write_cached_snapshot(releases: dict[str, dict[str, str]], fetched_at_ns: int) -> bool:
    path = _cache_path()
    payload = {
        "source": LATEST_RELEASES_URL,
        "fetched_at_ns": fetched_at_ns,
        "snapshot": {"schema_version": 2, "plugins": releases},
    }
    try:
        with interprocess_file_lock(path.with_suffix(path.suffix + ".lock")):
            previous = _read_cached_snapshot()
            if previous is not None and previous[1] > fetched_at_ns:
                return False
            atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    except OSError as exc:
        logger.warning("Community release snapshot cache could not be written: [{}]", exc)
        return False
    return True


async def refresh_latest_releases() -> dict[str, dict[str, str]]:
    global _last_started_ns, _refresh_generation

    _refresh_generation += 1
    generation = _refresh_generation
    _last_started_ns = max(time.time_ns(), _last_started_ns + 1)
    fetched_at_ns = _last_started_ns
    try:
        releases = await fetch_latest_releases()
    except Exception as exc:  # noqa: BLE001 — snapshot failures must not fail the store.
        logger.warning("Community release snapshot refresh failed: [{}]", exc)
        return load_cached_latest_releases()
    if generation != _refresh_generation:
        return load_cached_latest_releases()
    if not _write_cached_snapshot(releases, fetched_at_ns):
        cached = load_cached_latest_releases()
        if cached:
            return cached
    return releases


async def _refresh_latest_releases_in_background() -> None:
    await refresh_latest_releases()


def schedule_latest_releases_refresh(*, force: bool = False) -> None:
    global _refresh_task

    cached = _read_cached_snapshot()
    if (
        not force
        and cached is not None
        and time.time_ns() - cached[1] < LATEST_RELEASES_REFRESH_INTERVAL_S * 1_000_000_000
    ):
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    if _refresh_task is not None and not _refresh_task.done() and _refresh_task.get_loop() is loop:
        return
    _refresh_task = loop.create_task(_refresh_latest_releases_in_background())

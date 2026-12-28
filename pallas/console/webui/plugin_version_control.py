"""插件版本目录、兼容性筛选与版本锁定。"""

from __future__ import annotations

import asyncio
import copy
import json
import re
import time
from itertools import starmap
from operator import itemgetter
from typing import Any

import httpx
from nonebot import logger
from packaging.version import InvalidVersion, Version

from pallas.core.foundation.fs_lock import atomic_write_text, interprocess_file_lock
from pallas.core.foundation.paths import plugin_data_dir
from pallas.core.shared.utils.git_mirror import canonical_github_https_url

_PREFERENCES_FILENAME = "plugin_version_preferences.json"
_CACHE_TTL_S = 300.0
_FETCH_TIMEOUT_S = 15.0
_MAX_CONCURRENT_FETCHES = 6
_MAX_VERSIONS = 60
_RELEASE_TAG_RE = re.compile(r"^v?(\d+\.\d+\.\d+)$")
_PACKAGE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
_GIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_HEADING_RE = re.compile(r"^##\s+", re.MULTILINE)

_cache: dict[tuple[str, ...], tuple[float, Any]] = {}


class PluginVersionError(Exception):
    def __init__(self, detail: str, *, status_code: int = 400) -> None:
        self.detail = detail
        self.status_code = status_code
        super().__init__(detail)


def clear_version_caches() -> None:
    _cache.clear()


def preferences_path():
    return plugin_data_dir("pb_webui") / _PREFERENCES_FILENAME


def _empty_preferences() -> dict[str, Any]:
    return {"schema_version": 1, "locks": {}}


def load_version_preferences() -> dict[str, Any]:
    path = preferences_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return _empty_preferences()
    if not isinstance(raw, dict) or raw.get("schema_version") != 1 or not isinstance(raw.get("locks"), dict):
        return _empty_preferences()
    return raw


def _lock_key(kind: str, target: str) -> str:
    return f"{kind}:{target}"


def get_version_lock(kind: str, target: str) -> dict[str, Any] | None:
    raw = load_version_preferences()["locks"].get(_lock_key(kind, target))
    if not isinstance(raw, dict) or not str(raw.get("version") or "").strip():
        return None
    return dict(raw)


def list_version_locks() -> dict[str, dict[str, Any]]:
    locks = load_version_preferences().get("locks") or {}
    return {str(k): dict(v) for k, v in locks.items() if isinstance(v, dict)}


def set_version_lock(
    kind: str,
    target: str,
    version: str,
    *,
    ref: str | None = None,
    lock: bool = True,
) -> dict[str, Any] | None:
    key = _lock_key(kind, target)
    path = preferences_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with interprocess_file_lock(path.with_suffix(path.suffix + ".lock")):
        prefs = load_version_preferences()
        locks = prefs["locks"]
        if not lock:
            locks.pop(key, None)
        else:
            locks[key] = {
                "kind": kind,
                "target": target,
                "version": (version or "").strip(),
                "ref": (ref or "").strip() or None,
                "locked_at": time.time(),
            }
        atomic_write_text(path, json.dumps(prefs, ensure_ascii=False, indent=2) + "\n")
    return get_version_lock(kind, target)


def clear_version_locks(kind: str | None = None, target: str | None = None) -> None:
    path = preferences_path()
    if not path.exists():
        return
    with interprocess_file_lock(path.with_suffix(path.suffix + ".lock")):
        prefs = load_version_preferences()
        locks = prefs["locks"]
        if kind is None:
            locks.clear()
        elif target is None:
            for key in [k for k in locks if k.startswith(f"{kind}:")]:
                locks.pop(key, None)
        else:
            locks.pop(_lock_key(kind, target), None)
        atomic_write_text(path, json.dumps(prefs, ensure_ascii=False, indent=2) + "\n")


def parse_min_pallas_version(keywords: object) -> str | None:
    if isinstance(keywords, list):
        raw = ",".join(str(item) for item in keywords)
    else:
        raw = str(keywords or "")
    parsed: list[tuple[Version, str]] = []
    invalid: list[str] = []
    for item in raw.split(","):
        key, separator, value = item.partition("=")
        if separator and key.strip() == "min_pallas_version" and value.strip():
            clean = value.strip()
            parsed_version = _parse_version(clean)
            if parsed_version is None:
                invalid.append(clean)
            else:
                parsed.append((parsed_version, clean))
    if parsed:
        return max(parsed, key=itemgetter(0))[1]
    return invalid[0] if invalid else None


def is_patch_update(installed: object, latest: object) -> bool:
    old = _parse_version(str(installed or "").strip().removeprefix("v"))
    new = _parse_version(str(latest or "").strip().removeprefix("v"))
    if old is None or new is None:
        return False
    return new > old and old.major == new.major and old.minor == new.minor


def pick_patch_version(versions: object, installed_version: object) -> dict[str, Any] | None:
    installed = _parse_version(str(installed_version or "").strip().removeprefix("v"))
    if installed is None or not isinstance(versions, list):
        return None
    candidates: list[tuple[Version, dict[str, Any]]] = []
    for entry in versions:
        if not isinstance(entry, dict):
            continue
        if entry.get("compatibility") in ("incompatible", "invalid"):
            continue
        candidate = _parse_version(str(entry.get("version") or "").strip().removeprefix("v"))
        if candidate is None:
            continue
        if is_patch_update(installed, candidate):
            candidates.append((candidate, entry))
    if not candidates:
        return None
    return max(candidates, key=itemgetter(0))[1]


def current_bot_version() -> str:
    from pallas import __version__, runtime_overlay_version

    return runtime_overlay_version() or __version__


def compatibility_for_min(minimum: str | None) -> str:
    if not minimum:
        return "unknown"
    try:
        required = Version(minimum)
    except InvalidVersion:
        return "invalid"

    try:
        current = Version(current_bot_version())
    except InvalidVersion:
        return "invalid"
    return "compatible" if current >= required else "incompatible"


def _parse_version(raw: str) -> Version | None:
    try:
        return Version(raw)
    except InvalidVersion:
        return None


def _cache_get(key: tuple[str, ...]) -> Any | None:
    item = _cache.get(key)
    if item is None:
        return None
    inserted, value = item
    if time.monotonic() - inserted > _CACHE_TTL_S:
        _cache.pop(key, None)
        return None
    return copy.deepcopy(value)


def _cache_set(key: tuple[str, ...], value: Any) -> None:
    _cache[key] = (time.monotonic(), copy.deepcopy(value))


async def fetch_json(url: str) -> Any:
    async with httpx.AsyncClient(timeout=_FETCH_TIMEOUT_S, follow_redirects=False) as client:
        response = await client.get(url, headers={"Accept": "application/json"})
        response.raise_for_status()
        return response.json()


async def fetch_text(url: str) -> str | None:
    async with httpx.AsyncClient(timeout=_FETCH_TIMEOUT_S, follow_redirects=False) as client:
        response = await client.get(url)
        if response.status_code != 200:
            return None
        return response.text


def validate_package_name(package: str) -> str:
    name = (package or "").strip()
    if not _PACKAGE_NAME_RE.fullmatch(name):
        raise PluginVersionError(f"非法插件包名：{package}")
    return name


async def fetch_official_release_info(
    package: str,
    version: str | None = None,
    *,
    refresh: bool = False,
) -> dict[str, Any] | None:
    name = validate_package_name(package)
    key = ("pypi-info", name, (version or "").strip())
    if not refresh:
        cached = _cache_get(key)
        if cached is not None:
            return cached
    url = f"https://pypi.org/pypi/{name}/{version}/json" if version else f"https://pypi.org/pypi/{name}/json"
    try:
        data = await fetch_json(url)
    except Exception as exc:  # noqa: BLE001
        logger.debug("PyPI metadata request failed for [{}] version [{}]: [{}]", name, version or "latest", exc)
        return None
    info = data.get("info") if isinstance(data, dict) else None
    if not isinstance(info, dict):
        return None
    _cache_set(key, info)
    return copy.deepcopy(info)


async def fetch_official_releases_document(package: str, *, refresh: bool = False) -> dict[str, Any] | None:
    name = validate_package_name(package)
    key = ("pypi-releases", name)
    if not refresh:
        cached = _cache_get(key)
        if cached is not None:
            return cached
    try:
        data = await fetch_json(f"https://pypi.org/pypi/{name}/json")
    except Exception as exc:  # noqa: BLE001
        logger.debug("PyPI releases request failed for package [{}]: [{}]", name, exc)
        return None
    if not isinstance(data, dict) or not isinstance(data.get("releases"), dict):
        return None
    _cache_set(key, data)
    return copy.deepcopy(data)


def _release_published_at(files: object) -> str | None:
    if not isinstance(files, list) or not files:
        return None
    for item in files:
        if isinstance(item, dict) and item.get("upload_time_iso_8601"):
            return str(item["upload_time_iso_8601"])
    return None


def _entry_compatibility(entry: dict[str, Any]) -> str:
    return compatibility_for_min(entry.get("min_pallas_version"))


def _finalize_versions(
    entries: list[dict[str, Any]],
    *,
    installed_version: str | None,
    current_ref: str | None,
    lock: dict[str, Any] | None,
) -> dict[str, Any]:
    installed_parsed = _parse_version(installed_version or "")
    for entry in entries:
        version = _parse_version(str(entry.get("version") or ""))
        entry["installed"] = bool(
            installed_version
            and (
                str(entry.get("version") or "") == installed_version
                or (current_ref and str(entry.get("commit") or "") == current_ref)
            )
        )
        entry["locked"] = bool(lock and str(lock.get("version") or "") == str(entry.get("version") or ""))
        if installed_parsed is not None and version is not None:
            entry["downgrade"] = version < installed_parsed
            entry["upgrade"] = version > installed_parsed
        else:
            entry["downgrade"] = False
            entry["upgrade"] = False
    entries.sort(key=lambda item: _parse_version(str(item.get("version") or "")) or Version("0"), reverse=True)
    for index, entry in enumerate(entries):
        entry["latest"] = index == 0
        entry["recommended"] = False
    latest_version = str(entries[0]["version"]) if entries else None
    recommended = next((item for item in entries if item["compatibility"] == "compatible"), None)
    if recommended is None:
        recommended = next((item for item in entries if item["compatibility"] == "unknown"), None)
    if recommended is not None:
        recommended["recommended"] = True
    return {
        "versions": entries,
        "latest_version": latest_version,
        "recommended_version": str(recommended["version"]) if recommended else None,
    }


async def get_official_versions(package: str, *, refresh: bool = False) -> dict[str, Any]:
    name = validate_package_name(package)
    bot_version = current_bot_version()
    key = ("official-versions", name, bot_version)
    if not refresh:
        cached = _cache_get(key)
        if cached is not None:
            return cached

    document = await fetch_official_releases_document(name, refresh=refresh)
    error = None
    if document is None:
        error = "PyPI 版本列表获取失败"
        releases: dict[str, Any] = {}
    else:
        releases = document.get("releases") or {}
    candidates: list[tuple[Version, str, object]] = []
    for raw_version, files in releases.items():
        parsed = _parse_version(str(raw_version))
        if parsed is None or parsed.is_prerelease or parsed.is_devrelease:
            continue
        if (
            isinstance(files, list)
            and files
            and all(bool(item.get("yanked")) for item in files if isinstance(item, dict))
        ):
            continue
        candidates.append((parsed, str(raw_version), files))
    candidates.sort(key=itemgetter(0), reverse=True)
    candidates = candidates[:_MAX_VERSIONS]
    semaphore = asyncio.Semaphore(_MAX_CONCURRENT_FETCHES)

    async def build_candidate(parsed: Version, raw_version: str, files: object) -> dict[str, Any]:
        async with semaphore:
            info = await fetch_official_release_info(name, raw_version, refresh=refresh)
        minimum = parse_min_pallas_version((info or {}).get("keywords"))
        entry = {
            "version": raw_version,
            "ref": None,
            "tag": None,
            "commit": None,
            "published_at": _release_published_at(files),
            "min_pallas_version": minimum,
            "summary": str((info or {}).get("summary") or "").strip(),
            "yanked": isinstance(files, list)
            and all(bool(item.get("yanked")) for item in files if isinstance(item, dict))
            if isinstance(files, list) and files
            else False,
        }
        entry["compatibility"] = _entry_compatibility(entry)
        entry["compatible"] = (
            True
            if entry["compatibility"] == "compatible"
            else False
            if entry["compatibility"] == "incompatible"
            else None
        )
        return entry

    entries = await asyncio.gather(*starmap(build_candidate, candidates))
    try:
        import importlib.metadata

        installed_version = importlib.metadata.version(name)
    except Exception:  # noqa: BLE001
        installed_version = None
    lock = get_version_lock("official", name)
    finalized = _finalize_versions(
        list(entries),
        installed_version=installed_version,
        current_ref=None,
        lock=lock,
    )
    payload = {
        "kind": "official",
        "id": name,
        "package": name,
        "plugin_id": None,
        "bot_version": bot_version,
        "current_version": installed_version,
        "current_ref": None,
        "installed": installed_version is not None,
        "lock": lock,
        "error": error,
        **finalized,
    }
    _cache_set(key, payload)
    return payload


async def recommended_official_patch_version(package: str, installed_version: object) -> dict[str, Any] | None:
    payload = await get_official_versions(validate_package_name(package))
    return pick_patch_version(payload.get("versions"), installed_version)


async def recommended_official_version(package: str) -> dict[str, Any] | None:
    name = validate_package_name(package)
    info = await fetch_official_release_info(name)
    latest_version = str((info or {}).get("version") or "").strip()
    if latest_version:
        minimum = parse_min_pallas_version((info or {}).get("keywords"))
        compatibility = compatibility_for_min(minimum)
        if compatibility not in ("incompatible", "invalid"):
            return {
                "version": latest_version,
                "min_pallas_version": minimum,
                "compatibility": compatibility,
                "compatible": True if compatibility == "compatible" else None,
            }
    document = await fetch_official_releases_document(name)
    if document is None:
        return None
    candidates: list[tuple[Version, str]] = []
    for raw_version, files in (document.get("releases") or {}).items():
        parsed = _parse_version(str(raw_version))
        if parsed is None or parsed.is_prerelease or parsed.is_devrelease:
            continue
        if (
            isinstance(files, list)
            and files
            and all(bool(item.get("yanked")) for item in files if isinstance(item, dict))
        ):
            continue
        if str(raw_version) == latest_version:
            continue
        candidates.append((parsed, str(raw_version)))
    candidates.sort(key=itemgetter(0), reverse=True)
    for _parsed, raw_version in candidates[:_MAX_VERSIONS]:
        release_info = await fetch_official_release_info(name, raw_version)
        minimum = parse_min_pallas_version((release_info or {}).get("keywords"))
        compatibility = compatibility_for_min(minimum)
        if compatibility == "invalid":
            continue
        if compatibility == "incompatible":
            continue
        return {
            "version": raw_version,
            "min_pallas_version": minimum,
            "compatibility": compatibility,
            "compatible": True if compatibility == "compatible" else None,
        }
    return None


async def official_selected_entry(
    package: str,
    version: str | None = None,
    *,
    refresh: bool = False,
) -> tuple[dict[str, Any], dict[str, Any]]:
    name = validate_package_name(package)
    if version:
        payload = await get_official_versions(name, refresh=refresh)
        entry = next((item for item in payload["versions"] if item["version"] == version), None)
        if entry is None:
            info = await fetch_official_release_info(name, version)
            if info is None:
                raise PluginVersionError(f"未找到 {name} 的版本 {version}", status_code=404)
            entry = {
                "version": version,
                "min_pallas_version": parse_min_pallas_version(info.get("keywords")),
            }
            entry["compatibility"] = _entry_compatibility(entry)
            entry["compatible"] = (
                True
                if entry["compatibility"] == "compatible"
                else False
                if entry["compatibility"] == "incompatible"
                else None
            )
        return payload, entry
    payload = await get_official_versions(name, refresh=refresh)
    recommended = next((item for item in payload["versions"] if item["recommended"]), None)
    if recommended is None:
        raise PluginVersionError(
            f"{name} 没有适用于当前 Pallas-Bot {payload['bot_version']} 的兼容版本",
            status_code=409,
        )
    return payload, recommended


def _repository_source_url(repository_url: str | None) -> str | None:
    if not repository_url:
        return None
    canonical = canonical_github_https_url(repository_url)
    return canonical.rstrip("/") if canonical else None


def _raw_url(repo_url: str, ref: str, path: str) -> str | None:
    canonical = _repository_source_url(repo_url)
    if not canonical:
        return None
    repo_path = canonical.removeprefix("https://github.com/")
    if not repo_path:
        return None
    return f"https://raw.githubusercontent.com/{repo_path}/{ref}/{path}"


async def resolve_community_repository(plugin_id: str, repository_url: str | None = None) -> str:
    from pallas.console.webui.community_plugin_install import (
        local_plugin_installed,
        plugin_install_path,
        run_git_command,
        validate_git_repository,
    )

    if repository_url:
        return validate_git_repository(repository_url)
    if local_plugin_installed(plugin_id):
        dest = plugin_install_path(plugin_id)
        if (dest / ".git").exists():
            code, out, _err = await run_git_command(15.0, "remote", "get-url", "origin", cwd=str(dest))
            if code == 0 and out.strip():
                return validate_git_repository(out.strip())
    raise PluginVersionError(f"无法确定插件 {plugin_id} 的仓库地址")


async def _community_tags(repository_url: str) -> list[tuple[Version, str, str]]:
    from pallas.console.webui.community_plugin_install import run_git_command

    code, out, err = await run_git_command(20.0, "ls-remote", "--tags", repository_url)
    if code != 0:
        raise PluginVersionError(f"读取远端版本失败：{(err or out or '无输出')[-500:]}", status_code=502)
    tags: dict[str, str] = {}
    peeled: dict[str, str] = {}
    for line in out.splitlines():
        sha, separator, remote_ref = line.partition("\t")
        if not separator or not remote_ref.startswith("refs/tags/"):
            continue
        tag = remote_ref.removeprefix("refs/tags/")
        if tag.endswith("^{}"):
            peeled[tag[:-3]] = sha.strip()
        else:
            tags[tag] = sha.strip()
    versions: list[tuple[Version, str, str]] = []
    for tag, sha in tags.items():
        match = _RELEASE_TAG_RE.fullmatch(tag)
        if not match:
            continue
        parsed = _parse_version(match.group(1))
        if parsed is None or parsed.is_prerelease or parsed.is_devrelease:
            continue
        versions.append((parsed, tag, peeled.get(tag, sha)))
    versions.sort(key=itemgetter(0), reverse=True)
    return versions[:_MAX_VERSIONS]


async def _community_version_entry(
    repository_url: str,
    tag: str,
    commit: str,
    semaphore: asyncio.Semaphore,
) -> dict[str, Any]:
    fallback_version = tag.removeprefix("v")
    version = fallback_version
    minimum = None
    raw_url = _raw_url(repository_url, tag, "pyproject.toml")
    if raw_url:
        async with semaphore:
            text = None
            try:
                text = await fetch_text(raw_url)
            except Exception:  # noqa: BLE001
                text = None
        if text:
            import tomllib

            try:
                project = tomllib.loads(text).get("project") or {}
                version = str(project.get("version") or version).strip() or version
                minimum = parse_min_pallas_version(project.get("keywords"))
            except tomllib.TOMLDecodeError:
                pass
    entry = {
        "version": version,
        "tag": tag,
        "ref": tag,
        "commit": commit,
        "published_at": None,
        "min_pallas_version": minimum,
        "summary": "",
    }
    entry["compatibility"] = _entry_compatibility(entry)
    entry["compatible"] = (
        True if entry["compatibility"] == "compatible" else False if entry["compatibility"] == "incompatible" else None
    )
    return entry


async def _local_community_ref(plugin_id: str) -> tuple[str | None, str | None]:
    from pallas.console.webui.community_plugin_install import (
        local_plugin_installed,
        plugin_install_path,
        run_git_command,
    )
    from pallas.console.webui.plugin_catalog.version import local_plugin_declared_version

    dest = plugin_install_path(plugin_id)
    version = local_plugin_declared_version(dest) if local_plugin_installed(plugin_id) else None
    commit = None
    if local_plugin_installed(plugin_id) and (dest / ".git").exists():
        code, out, _err = await run_git_command(15.0, "rev-parse", "HEAD", cwd=str(dest))
        if code == 0:
            commit = out.strip() or None
    return version, commit


async def get_community_versions(
    plugin_id: str,
    repository_url: str | None = None,
    *,
    refresh: bool = False,
) -> dict[str, Any]:
    from pallas.console.webui.community_plugin_install import (
        CommunityPluginInstallError,
        validate_git_repository,
        validate_plugin_id,
    )

    try:
        pid = validate_plugin_id(plugin_id)
    except CommunityPluginInstallError as exc:
        raise PluginVersionError(exc.detail, status_code=exc.status_code) from exc
    try:
        repo = await resolve_community_repository(pid, repository_url)
        repo = validate_git_repository(repo)
    except CommunityPluginInstallError as exc:
        raise PluginVersionError(exc.detail, status_code=exc.status_code) from exc
    bot_version = current_bot_version()
    key = ("community-versions", pid, repo, bot_version)
    if not refresh:
        cached = _cache_get(key)
        if cached is not None:
            return cached

    error = None
    entries: list[dict[str, Any]] = []
    try:
        tags = await _community_tags(repo)
    except PluginVersionError as exc:
        tags = []
        error = exc.detail
    semaphore = asyncio.Semaphore(_MAX_CONCURRENT_FETCHES)
    entries = list(
        await asyncio.gather(*(_community_version_entry(repo, tag, commit, semaphore) for _parsed, tag, commit in tags))
    )
    current_version, current_commit = await _local_community_ref(pid)
    lock = get_version_lock("community", pid)
    finalized = _finalize_versions(
        entries,
        installed_version=current_version,
        current_ref=current_commit,
        lock=lock,
    )
    payload = {
        "kind": "community",
        "id": pid,
        "package": None,
        "plugin_id": pid,
        "repository_url": repo,
        "bot_version": bot_version,
        "current_version": current_version,
        "current_ref": current_commit[:12] if current_commit else None,
        "current_commit": current_commit,
        "installed": current_version is not None or current_commit is not None,
        "lock": lock,
        "error": error,
        **finalized,
    }
    _cache_set(key, payload)
    return payload


async def recommended_community_patch_version(
    plugin_id: str,
    installed_version: object,
    repository_url: str | None = None,
) -> dict[str, Any] | None:
    payload = await get_community_versions(plugin_id, repository_url)
    return pick_patch_version(payload.get("versions"), installed_version)


async def recommended_community_version(
    plugin_id: str,
    repository_url: str | None = None,
) -> tuple[dict[str, Any] | None, str]:
    repo = await resolve_community_repository(plugin_id, repository_url)
    try:
        tags = await _community_tags(repo)
    except PluginVersionError:
        return None, repo
    if not tags:
        return None, repo
    semaphore = asyncio.Semaphore(1)
    for _parsed, tag, commit in tags:
        entry = await _community_version_entry(repo, tag, commit, semaphore)
        if entry.get("compatibility") in ("compatible", "unknown"):
            return entry, repo
    return None, repo


async def ensure_community_version_compatible(
    plugin_id: str,
    repository_url: str,
    version: str,
    *,
    ref: str | None = None,
    allow_incompatible: bool = False,
) -> str:
    repo = await resolve_community_repository(plugin_id, repository_url)
    wanted = (version or "").strip().removeprefix("v")
    tags = await _community_tags(repo)
    match = next(
        (item for item in tags if (ref and item[1] == ref) or item[1].removeprefix("v") == wanted),
        None,
    )
    if match is None:
        raise PluginVersionError(f"插件 {plugin_id} 未找到版本 {version}", status_code=404)
    _parsed, tag, commit = match
    entry = await _community_version_entry(repo, tag, commit, asyncio.Semaphore(1))
    compatibility = entry.get("compatibility")
    entry_version = str(entry.get("version") or tag)
    if compatibility == "invalid":
        raise PluginVersionError(f"插件 {plugin_id} 的版本 {entry_version} 兼容声明无效", status_code=409)
    if compatibility == "incompatible" and not allow_incompatible:
        minimum = entry.get("min_pallas_version") or "未知"
        raise PluginVersionError(
            f"插件 {plugin_id} {entry_version} 需要 Pallas-Bot >= {minimum}，当前版本为 {current_bot_version()}",
            status_code=409,
        )
    if compatibility == "unknown":
        return f"版本 {entry_version} 未声明最低 Pallas-Bot 版本，兼容性未验证。"
    if compatibility == "incompatible":
        return f"已忽略 {plugin_id} {entry_version} 的兼容性限制。"
    return ""


async def get_version_changelog(
    kind: str,
    target: str,
    version: str,
    repository_url: str | None = None,
) -> dict[str, Any]:
    from pallas.core.platform.bot_runtime.plugin_matrix import official_extension_repo_url

    if kind == "official":
        repo = official_extension_repo_url(validate_package_name(target))
    elif kind == "community":
        repo = await resolve_community_repository(target, repository_url)
    else:
        raise PluginVersionError("kind 须为 official 或 community")
    if not repo:
        raise PluginVersionError("插件仓库地址不可用", status_code=404)
    clean_version = (version or "").strip().removeprefix("v")
    if not clean_version:
        raise PluginVersionError("缺少版本号")
    candidates = [f"v{clean_version}", clean_version]
    markdown = ""
    for tag in candidates:
        url = _raw_url(repo, tag, "CHANGELOG.md")
        if not url:
            continue
        try:
            raw = await fetch_text(url)
        except Exception:  # noqa: BLE001
            raw = None
        if not raw:
            continue
        markdown = extract_version_section(raw, clean_version)
        if markdown:
            return {"kind": kind, "id": target, "version": clean_version, "tag": tag, "markdown": markdown}
    raise PluginVersionError(f"未找到 {target} {clean_version} 的更新日志", status_code=404)


def extract_version_section(markdown: str, version: str) -> str:
    pattern = re.compile(
        rf"^##\s+\[?v?{re.escape(version)}\]?(?:\([^)]*\))?(?:\s*[-–—].*)?\s*$",
        re.MULTILINE,
    )
    match = pattern.search(markdown)
    if match is None:
        return ""
    rest = markdown[match.end() :]
    next_heading = _HEADING_RE.search(rest)
    section = rest[: next_heading.start()] if next_heading else rest
    return f"## {version}\n{section.strip()}\n"


def lock_payload(kind: str, target: str, version: str, *, ref: str | None = None, lock: bool = True) -> dict[str, Any]:
    if kind not in ("official", "community"):
        raise PluginVersionError("kind 须为 official 或 community")
    clean_version = (version or "").strip()
    if lock and not clean_version:
        raise PluginVersionError("锁定时缺少版本号")
    current = set_version_lock(kind, target, clean_version, ref=ref, lock=lock)
    return {"kind": kind, "target": target, "lock": current}

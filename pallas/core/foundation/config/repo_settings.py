"""仓库配置：pallas.toml 与 webui.json 合并读写。"""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import stat
import tomllib
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from nonebot.log import logger

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

from pallas.core.foundation.fs_lock import atomic_write_text, interprocess_file_lock
from pallas.core.foundation.paths import PROJECT_ROOT as _REPO_ROOT

_log = logging.getLogger(__name__)
settings_change_hook: ContextVar[Any] = ContextVar("settings_change_hook", default=None)
_write_revision: ContextVar[list[str] | None] = ContextVar("settings_revision", default=None)


class SettingsConflictError(ValueError):
    def __init__(self):
        super().__init__("配置已被其他操作修改，请刷新后核对再保存")


def settings_version() -> str:
    return ",".join(f"{mtime}:{size}" for mtime, size in repo_settings_disk_revision()) or "initial"


@contextmanager
def guard_settings_version(expected: str | None) -> Generator[list[str], None, None]:
    version = [settings_version()]
    if expected is not None and expected != version[0]:
        raise SettingsConflictError
    token = _write_revision.set(version)
    try:
        yield version
    finally:
        _write_revision.reset(token)


_original_environment: dict[str, str | None] = {}


def repo_root() -> Path:
    return _REPO_ROOT


def repo_config_path() -> Path:
    return _REPO_ROOT / "config" / "pallas.toml"


AUTO_LOCAL_PLUGINS_DIR = "local/plugins"


def read_bootstrap_extra_plugin_dirs() -> list[str]:
    """``[bootstrap].extra_plugin_dirs``：站点自有插件目录。"""
    data = _load_toml_file(repo_config_path())
    raw: object | None = None
    bootstrap = data.get("bootstrap")
    if isinstance(bootstrap, dict):
        raw = bootstrap.get("extra_plugin_dirs")
    if not isinstance(raw, list):
        top = data.get("extra_plugin_dirs")
        if isinstance(top, list):
            _log.warning(
                "config/pallas.toml: extra_plugin_dirs 应写在 [bootstrap] 段内，"
                "当前写在文件顶层仍会被读取，请迁入 [bootstrap] 以免后续版本不再兼容"
            )
            raw = top
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        s = str(item).strip().replace("\\", "/").rstrip("/").removeprefix("./")
        if not s or s in seen:
            continue
        seen.add(s)
        out.append(s)
    return out


def local_plugins_dir_has_packages() -> bool:
    root = _REPO_ROOT / AUTO_LOCAL_PLUGINS_DIR
    if not root.is_dir():
        return False
    for entry in root.iterdir():
        if entry.is_dir() and (entry / "__init__.py").is_file():
            return True
    return False


def resolve_extra_plugin_dirs() -> list[str]:
    """配置项 + 存在有效插件包时自动纳入 ``local/plugins``。"""
    dirs = read_bootstrap_extra_plugin_dirs()
    want = AUTO_LOCAL_PLUGINS_DIR
    normalized = {d.replace("\\", "/").rstrip("/").removeprefix("./") for d in dirs}
    if want not in normalized and local_plugins_dir_has_packages():
        return [*dirs, want]
    return dirs


def normalize_load_bundled_extra_mode(raw: bool | str | None) -> str:
    if isinstance(raw, bool):
        return "true" if raw else "false"
    if raw is None:
        return read_bootstrap_load_bundled_extra_plugins_mode()
    s = str(raw).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return "true"
    if s in ("0", "false", "no", "off"):
        return "false"
    if s == "auto":
        return "auto"
    return "false"


def read_bootstrap_load_bundled_extra_plugins_mode() -> str:
    """``[bootstrap].load_bundled_extra_plugins``：``true`` / ``false`` / ``auto``，默认 ``auto``。"""
    env = (os.environ.get("PALLAS_LOAD_BUNDLED_EXTRA") or "").strip().lower()
    if env in ("1", "true", "yes", "on"):
        return "true"
    if env in ("0", "false", "no", "off"):
        return "false"
    if env == "auto":
        return "auto"
    data = _load_toml_file(repo_config_path())
    bootstrap = data.get("bootstrap")
    if not isinstance(bootstrap, dict):
        return "auto"
    raw = bootstrap.get("load_bundled_extra_plugins")
    if isinstance(raw, bool):
        return "true" if raw else "false"
    if raw is None:
        return "auto"
    return normalize_load_bundled_extra_mode(raw)


def read_bootstrap_load_bundled_extra_plugins() -> bool:
    """兼容旧逻辑：仅 ``true`` 时为真。"""
    return read_bootstrap_load_bundled_extra_plugins_mode() == "true"


def repo_webui_settings_path() -> Path:
    return _REPO_ROOT / "data" / "pallas_config" / "webui.json"


@contextmanager
def repo_webui_settings_lock(path: Path | None = None) -> Generator[None, None, None]:
    """保护对 ``webui.json`` 的完整读改写事务。"""
    settings_path = path or repo_webui_settings_path()
    lock_path = settings_path.with_suffix(settings_path.suffix + ".lock")
    with interprocess_file_lock(lock_path):
        yield


def repo_env_path() -> Path:
    """遗留 ``.env`` 路径。"""
    return _REPO_ROOT / ".env"


def nonebot_repo_dotenv_environment() -> str:
    raw = os.environ.get("ENVIRONMENT") or os.environ.get("environment") or "prod"
    s = str(raw).strip()
    return s or "prod"


def repo_layered_dotenv_files_exist() -> bool:
    """是否存在任一磁盘配置源。"""
    return repo_settings_files_exist()


def repo_settings_files_exist() -> bool:
    layered = _REPO_ROOT / f".env.{nonebot_repo_dotenv_environment()}"
    webui = repo_webui_settings_path()
    if repo_config_path().is_file():
        return True
    if webui.is_file():
        try:
            data = json.loads(webui.read_text(encoding="utf-8"))
            env = data.get("env") if isinstance(data, dict) else None
            if isinstance(env, dict) and env:
                return True
        except (json.JSONDecodeError, OSError):
            return True
    return repo_env_path().is_file() or layered.is_file()


def env_value_to_str(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False)
    if v is None:
        return ""
    return str(v)


def _load_toml_file(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _flatten_bootstrap(bootstrap: Any) -> dict[str, str]:
    if not isinstance(bootstrap, dict):
        return {}
    out: dict[str, str] = {}
    scalar_map = {
        "host": "HOST",
        "port": "PORT",
        "db_backend": "DB_BACKEND",
        "access_token": "ACCESS_TOKEN",
        "environment": "ENVIRONMENT",
        "log_level": "LOG_LEVEL",
    }
    for key, env_key in scalar_map.items():
        if key in bootstrap and bootstrap[key] is not None:
            out[env_key] = env_value_to_str(bootstrap[key])
    if "superusers" in bootstrap and bootstrap["superusers"] is not None:
        out["SUPERUSERS"] = env_value_to_str(bootstrap["superusers"])
    for block_name, prefix in (("mongo", "MONGO_"), ("postgres", "PG_")):
        block = bootstrap.get(block_name)
        if not isinstance(block, dict):
            continue
        for k, v in block.items():
            if v is None:
                continue
            suffix = "DB" if k == "db" else k.upper()
            out[f"{prefix}{suffix}"] = env_value_to_str(v)
    return out


def _flatten_env_section(section: Any) -> dict[str, str]:
    if not isinstance(section, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in section.items():
        if not k or v is None:
            continue
        out[str(k).upper()] = env_value_to_str(v)
    return out


def _flatten_corpus(section: Any) -> dict[str, str]:
    if not isinstance(section, dict):
        return {}
    key_map = {
        "merge_order": "PALLAS_CORPUS_MERGE_ORDER",
        "merge_strategy": "PALLAS_CORPUS_MERGE_STRATEGY",
        "fed_enabled": "PALLAS_CORPUS_FED_ENABLED",
        "community_enabled": "PALLAS_CORPUS_COMMUNITY_ENABLED",
        "auto_enroll": "PALLAS_CORPUS_AUTO_ENROLL",
        "fed_contribute": "PALLAS_CORPUS_FED_CONTRIBUTE",
        "community_contribute": "PALLAS_CORPUS_COMMUNITY_CONTRIBUTE",
        "on_remote_failure": "PALLAS_CORPUS_ON_REMOTE_FAILURE",
    }
    out: dict[str, str] = {}
    for k, env_key in key_map.items():
        if k in section and section[k] is not None:
            out[env_key] = env_value_to_str(section[k])
    community = section.get("community")
    if isinstance(community, dict):
        if community.get("api_base") is not None:
            out["PALLAS_CORPUS_COMMUNITY_API_BASE"] = env_value_to_str(community["api_base"])
        if community.get("token") is not None:
            out["PALLAS_CORPUS_TOKEN"] = env_value_to_str(community["token"])
    return out


def _flatten_control_plane(section: Any) -> dict[str, str]:
    if not isinstance(section, dict):
        return {}
    key_map = {
        "enabled": "PALLAS_CONTROL_PLANE_ENABLED",
        "bootstrap_url": "PALLAS_CONTROL_PLANE_BOOTSTRAP_URL",
        "instance_secret": "PALLAS_INSTANCE_SECRET",
        "federate_id": "PALLAS_FEDERATE_ID",
        "ingress_enabled": "PALLAS_FEDERATE_INGRESS_ENABLED",
        "redis_prefix": "PALLAS_FEDERATE_REDIS_PREFIX",
    }
    out: dict[str, str] = {}
    for k, env_key in key_map.items():
        if k in section and section[k] is not None:
            out[env_key] = env_value_to_str(section[k])
    coord = section.get("coord")
    if isinstance(coord, dict):
        if coord.get("redis_url") is not None:
            out["PALLAS_FEDERATE_COORD_REDIS_URL"] = env_value_to_str(coord["redis_url"])
        if coord.get("redis_prefix") is not None:
            out["PALLAS_FEDERATE_REDIS_PREFIX"] = env_value_to_str(coord["redis_prefix"])
        if coord.get("claim_ttl_sec") is not None:
            out["PALLAS_FEDERATE_CLAIM_TTL_SEC"] = env_value_to_str(coord["claim_ttl_sec"])
    return out


def _flatten_community_stats(section: Any) -> dict[str, str]:
    if not isinstance(section, dict):
        return {}
    key_map = {
        "enabled": "PALLAS_COMMUNITY_STATS_ENABLED",
        "endpoint": "PALLAS_COMMUNITY_STATS_ENDPOINT",
        "token": "PALLAS_COMMUNITY_STATS_TOKEN",
        "interval_sec": "PALLAS_COMMUNITY_STATS_INTERVAL_SEC",
        "roster_public_qq": "PALLAS_COMMUNITY_STATS_ROSTER_PUBLIC_QQ",
        "roster_public_profile": "PALLAS_COMMUNITY_STATS_ROSTER_PUBLIC_PROFILE",
    }
    out: dict[str, str] = {}
    for k, env_key in key_map.items():
        if k in section and section[k] is not None:
            out[env_key] = env_value_to_str(section[k])
    return out


def _load_pallas_toml_upper() -> dict[str, str]:
    data = _load_toml_file(repo_config_path())
    merged: dict[str, str] = {}
    merged.update(_flatten_bootstrap(data.get("bootstrap")))
    merged.update(_flatten_community_stats(data.get("community_stats")))
    merged.update(_flatten_control_plane(data.get("control_plane")))
    merged.update(_flatten_corpus(data.get("corpus")))
    merged.update(_flatten_env_section(data.get("env")))
    return merged


def _load_webui_json_upper() -> dict[str, str]:
    path = repo_webui_settings_path()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    if not isinstance(data, dict):
        return {}
    env = data.get("env")
    if not isinstance(env, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in env.items():
        if not k:
            continue
        out[str(k).upper()] = "" if v is None else str(v)
    return out


def _load_legacy_dotenv_upper() -> dict[str, str]:
    from dotenv import dotenv_values

    merged: dict[str, str] = {}
    root = repo_env_path()
    env_name = nonebot_repo_dotenv_environment()
    layered = _REPO_ROOT / f".env.{env_name}"
    if root.is_file():
        for k, v in (dotenv_values(root) or {}).items():
            if k:
                merged[str(k).upper()] = "" if v is None else str(v)
    if layered.is_file():
        for k, v in (dotenv_values(layered) or {}).items():
            if k:
                merged[str(k).upper()] = "" if v is None else str(v)
    return merged


def repo_settings_disk_revision() -> tuple[tuple[int, int], ...]:
    """各磁盘配置源的 (mtime_ns, size)；hub 写入 webui.json 后 worker 可据此失效缓存。"""
    parts: list[tuple[int, int]] = []
    for path in (
        repo_config_path(),
        repo_webui_settings_path(),
        repo_env_path(),
        _REPO_ROOT / f".env.{nonebot_repo_dotenv_environment()}",
    ):
        try:
            st = path.stat()
        except OSError as exc:
            if exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.EBADF, errno.ELOOP) and getattr(
                exc, "winerror", None
            ) not in (21, 123, 1921):
                raise
            continue
        except ValueError:
            continue
        if stat.S_ISREG(st.st_mode):
            parts.append((st.st_mtime_ns, st.st_size))
    return tuple(parts)


_merged_settings_cache: tuple[tuple[tuple[int, int], ...], dict[str, str]] | None = None
_loop_settings: dict[asyncio.AbstractEventLoop, dict[str, str]] = {}
_loop_revisions: dict[asyncio.AbstractEventLoop, tuple[tuple[int, int], ...]] = {}


def runtime_settings_revision() -> tuple[tuple[int, int], ...]:
    """运行时读者共享本轮快照；保存与并发校验仍直接读磁盘。"""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return repo_settings_disk_revision()
    revisions = _loop_revisions
    if loop not in revisions:
        revisions[loop] = repo_settings_disk_revision()
        loop.call_soon(revisions.pop, loop, None)
    return revisions[loop]


def clear_merged_repo_settings_cache() -> None:
    global _merged_settings_cache, _loop_settings, _loop_revisions
    # 替换容器，避免写入前已开始的读取回填新一轮缓存。
    _loop_settings = {}
    _loop_revisions = {}
    _merged_settings_cache = None


def merged_repo_settings_upper() -> dict[str, str]:
    """合并磁盘配置，键名为大写；同进程内按磁盘 revision 缓存，避免热路径反复读盘。"""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return read_merged_settings_by_revision()
    snapshots = _loop_settings
    if loop not in snapshots:
        snapshots[loop] = read_merged_settings_by_revision()
        loop.call_soon(snapshots.pop, loop, None)
    return snapshots[loop]


def read_merged_settings_by_revision() -> dict[str, str]:
    global _merged_settings_cache
    cached = _merged_settings_cache
    rev = runtime_settings_revision()
    if cached is not None and cached[0] == rev:
        return cached[1]
    merged: dict[str, str] = {}
    for part in (_load_pallas_toml_upper, _load_legacy_dotenv_upper, _load_webui_json_upper):
        merged.update(part())
    _merged_settings_cache = (rev, merged)
    return merged


def merged_repo_dotenv_upper() -> dict[str, str]:
    """兼容旧名。"""
    return merged_repo_settings_upper()


def repo_env_setting_sources_upper() -> dict[str, str]:
    """Return the effective source of each disk/environment setting key."""
    sources: dict[str, str] = {}
    for name, loader in (
        ("pallas_toml", _load_pallas_toml_upper),
        ("legacy_env", _load_legacy_dotenv_upper),
        ("webui", _load_webui_json_upper),
    ):
        try:
            values = loader()
        except (OSError, ValueError):
            continue
        for key in values:
            sources[str(key).upper()] = name
    for key in os.environ:
        sources.setdefault(str(key).upper(), "process_env")
    return sources


def repo_env_raw_value(key_upper: str) -> str | None:
    key = (key_upper or "").strip().upper()
    if not key:
        return None
    merged = merged_repo_settings_upper()
    if key in merged:
        return merged[key]
    if key in os.environ:
        return os.environ.get(key)
    return None


def _merge_repo_setting_sources(
    config_text: str | None,
    dotenv_texts: list[str | None],
    webui_text: str | None,
) -> dict[str, str]:
    merged: dict[str, str] = {}
    if config_text is not None:
        config = tomllib.loads(config_text)
        if "env" in config and not isinstance(config["env"], dict):
            raise ValueError("invalid pallas.toml env settings shape")
        merged.update(_flatten_bootstrap(config.get("bootstrap")))
        merged.update(_flatten_community_stats(config.get("community_stats")))
        merged.update(_flatten_control_plane(config.get("control_plane")))
        merged.update(_flatten_corpus(config.get("corpus")))
        merged.update(_flatten_env_section(config.get("env")))
    if any(text is not None for text in dotenv_texts):
        from io import StringIO

        from dotenv import dotenv_values

        for text in dotenv_texts:
            if text is None:
                continue
            for env_key, value in (dotenv_values(stream=StringIO(text)) or {}).items():
                if env_key:
                    merged[str(env_key).upper()] = "" if value is None else str(value)
    if webui_text is not None:
        webui = json.loads(webui_text)
        if not isinstance(webui, dict) or ("env" in webui and not isinstance(webui["env"], dict)):
            raise ValueError("invalid webui settings shape")
        env = webui.get("env")
        if isinstance(env, dict):
            for env_key, value in env.items():
                if env_key:
                    merged[str(env_key).upper()] = "" if value is None else str(value)
    return merged


def repo_env_raw_value_fresh(key_upper: str) -> str | None:
    """Read the requested setting from current disk sources without process caches or environment fallback."""
    key = (key_upper or "").strip().upper()
    if not key:
        return None
    config_path = repo_config_path()
    webui_path = repo_webui_settings_path()
    dotenv_paths = (
        repo_env_path(),
        _REPO_ROOT / f".env.{nonebot_repo_dotenv_environment()}",
    )

    def read_source(path: Path) -> str | None:
        try:
            fd = os.open(
                str(path),
                os.O_RDONLY | getattr(os, "O_NONBLOCK", 0),
            )
        except FileNotFoundError:
            return None
        with os.fdopen(fd, encoding="utf-8") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                raise OSError(errno.EINVAL, "repository setting source is not a regular file", str(path))
            return source.read()

    for _ in range(2):
        revision = repo_settings_disk_revision()
        config_text = read_source(config_path)
        dotenv_texts = [read_source(path) for path in dotenv_paths]
        webui_text = read_source(webui_path)
        merged = _merge_repo_setting_sources(config_text, dotenv_texts, webui_text)
        if revision == repo_settings_disk_revision():
            return merged.get(key)
    raise OSError("repository settings changed while reading")


def inherited_repo_entries(keys: set[str]) -> dict[str, tuple[str, str | None]]:
    entries = dict.fromkeys(keys, ("default", None))
    for source, values in (
        ("process_env", _original_environment),
        ("pallas_toml", _load_pallas_toml_upper()),
        ("legacy_env", _load_legacy_dotenv_upper()),
    ):
        for key in keys & values.keys():
            if values[key] is not None:
                entries[key] = (source, values[key])
    return entries


def inherited_repo_settings(keys: set[str]) -> dict[str, str | None]:
    return {key: raw for key, (_, raw) in inherited_repo_entries(keys).items()}


def original_repo_env_value(key: str) -> str | None:
    """返回首次应用磁盘配置前的环境值，包括启动时尚未覆盖的键。"""
    return _original_environment.setdefault(key, os.environ.get(key))


def restart_environment() -> dict[str, str]:
    """恢复配置写入前的环境，让新进程重新读取磁盘配置。"""
    env = os.environ.copy()
    for key, original in _original_environment.copy().items():
        if original is None:
            env.pop(key, None)
        else:
            env[key] = original
    return env


def apply_repo_settings_to_environ() -> None:
    """在 ``nonebot.init()`` 前调用：将磁盘配置写入 ``os.environ``。"""
    from pallas.core.foundation.command_start_config import DEFAULT_COMMAND_START_JSON

    from .ai_service_env import is_misplaced_ai_env_key

    for k, v in merged_repo_settings_upper().items():
        if is_misplaced_ai_env_key(k):
            continue
        original_repo_env_value(k)
        if k not in os.environ:
            os.environ[k] = v
    # NoneBot 默认仅 ``{"/"}``；发行缺省带上空前缀，中文命令无需斜杠。
    if "COMMAND_START" not in os.environ:
        original_repo_env_value("COMMAND_START")
        os.environ["COMMAND_START"] = DEFAULT_COMMAND_START_JSON
    # htmlrender 渲染后端（森空岛等出图插件及框架内渲染所需）；playwright 依赖随主依赖安装。
    if "RENDER_BACKEND" not in os.environ:
        original_repo_env_value("RENDER_BACKEND")
        os.environ["RENDER_BACKEND"] = "playwright"


def _atomic_write_text(path: Path, text: str) -> None:
    atomic_write_text(path, text)


def _load_webui_json_document() -> dict[str, Any]:
    path = repo_webui_settings_path()
    if not path.is_file():
        return {"env": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {"env": {}}
    if not isinstance(data, dict):
        return {"env": {}}
    env = data.get("env")
    if not isinstance(env, dict):
        data["env"] = {}
    return data


def _upsert_repo_settings_items(
    items: dict[str, str],
    *,
    remove: frozenset[str] = frozenset(),
    only_if_missing: tuple[str, ...] = (),
    inherit: frozenset[str] = frozenset(),
) -> bool:
    from .ai_service_env import is_misplaced_ai_env_key
    from .webui_export_toml import _export_webui_inspection_toml_locked, rebuild_webui_json_sections

    remove_keys = {
        (k or "").strip().upper()
        for k in remove
        if (k or "").strip() and not is_misplaced_ai_env_key((k or "").strip().upper())
    }
    updates = {
        (k or "").strip().upper(): v
        for k, v in items.items()
        if (k or "").strip() and not is_misplaced_ai_env_key((k or "").strip().upper())
    }
    keys = sorted(updates.keys() | remove_keys)
    path = repo_webui_settings_path()
    with repo_webui_settings_lock(path):
        version = _write_revision.get()
        if version and version[0] != settings_version():
            raise SettingsConflictError
        doc = _load_webui_json_document()
        env = doc.setdefault("env", {})
        if not isinstance(env, dict):
            env = {}
            doc["env"] = env
        guarded_keys = {key.strip().upper() for key in only_if_missing if key.strip()}
        if guarded_keys and any(str(key).strip().upper() in guarded_keys for key in env):
            return False
        if not inherit <= items.keys() or not inherit <= env.keys():
            raise ValueError("覆盖已变化，请刷新配置后重试")
        fallback = inherited_repo_settings(set(inherit)) if inherit else {}
        if hook := settings_change_hook.get():
            hook(doc, {key: None if key in inherit or key in remove_keys else updates[key] for key in keys})
            # 热载可能派生后台任务，不能把本次请求的写入上下文传给它们。
            settings_change_hook.set(None)
        if version:
            _write_revision.set(None)
        logger.info("配置落盘，keys [{}]（值已省略）", ",".join(keys))
        for key in keys:
            if key in inherit or key in remove_keys:
                env.pop(key, None)
            else:
                env[key] = updates[key]
        doc["sections"] = rebuild_webui_json_sections(env)
        try:
            _atomic_write_text(
                path,
                json.dumps(doc, ensure_ascii=False, indent=2) + "\n",
            )
            clear_merged_repo_settings_cache()
            if version:
                version[0] = settings_version()
            _export_webui_inspection_toml_locked(env, doc["sections"])
        except Exception:
            logger.exception("配置落盘失败，keys [{}]", ",".join(keys))
            raise
        for key in keys:
            _original_environment.setdefault(key, os.environ.get(key))
            value = None if key in remove_keys else fallback.get(key, updates[key])
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    if "PALLAS_COMMAND_PERMISSION_OVERRIDES" in keys:
        try:
            from pallas.core.perm.config import clear_cmd_perm_cache

            clear_cmd_perm_cache()
        except Exception:
            pass
    if "PALLAS_COMMAND_LIMIT_OVERRIDES" in keys:
        try:
            from pallas.core.limits.config import clear_command_limits_cache

            clear_command_limits_cache()
        except Exception:
            pass
    return True


def upsert_repo_settings_items(
    items: dict[str, str], *, inherit: frozenset[str] = frozenset(), remove: frozenset[str] = frozenset()
) -> None:
    """WebUI / 插件配置保存：写入统一 ``data/pallas_config/webui.json``。"""
    _upsert_repo_settings_items(items, inherit=inherit, remove=remove)


def upsert_repo_settings_items_if_missing(
    items: dict[str, str],
    keys: tuple[str, ...],
) -> bool:
    """仅当指定键都不存在时写入，判定与保存处于同一锁内。"""
    return _upsert_repo_settings_items(items, only_if_missing=keys)


def _remove_repo_settings_keys_locked(doc: dict[str, Any], keys: list[str], path: Path) -> bool:
    from .webui_export_toml import _export_webui_inspection_toml_locked, rebuild_webui_json_sections

    env = doc.setdefault("env", {})
    if not isinstance(env, dict):
        return False
    removed = False
    if hook := settings_change_hook.get():
        hook(doc, {key.upper(): None for key in keys if key.upper() in env})
    for raw in keys:
        key = (raw or "").strip().upper()
        if key in env:
            env.pop(key, None)
            removed = True
        os.environ.pop(key, None)
    if not removed:
        return False
    doc["sections"] = rebuild_webui_json_sections(env)
    _atomic_write_text(
        path,
        json.dumps(doc, ensure_ascii=False, indent=2) + "\n",
    )
    clear_merged_repo_settings_cache()
    _export_webui_inspection_toml_locked(env, doc["sections"])
    return True


def remove_repo_settings_keys(keys: list[str]) -> None:
    """从 ``webui.json`` 的 ``env`` 删除键。"""
    path = repo_webui_settings_path()
    with repo_webui_settings_lock(path):
        _remove_repo_settings_keys_locked(_load_webui_json_document(), keys, path)


def purge_misplaced_ai_env_keys_from_webui() -> list[str]:
    """从 webui.json 移除 AI 仓专属 / 遗留 OLLAMA 插件键，避免污染 Celery 环境。"""
    from .ai_service_env import MISPLACED_AI_ENV_KEYS

    path = repo_webui_settings_path()
    with repo_webui_settings_lock(path):
        doc = _load_webui_json_document()
        env = doc.setdefault("env", {})
        if not isinstance(env, dict):
            return []
        removed = [key for key in list(env.keys()) if str(key).upper() in MISPLACED_AI_ENV_KEYS]
        if removed:
            _remove_repo_settings_keys_locked(doc, removed, path)
        return removed


def upsert_env_dotenv_items(items: dict[str, str]) -> None:
    """兼容旧名；落盘目标为 ``webui.json``。"""
    upsert_repo_settings_items(items)

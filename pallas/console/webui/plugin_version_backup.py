"""社区插件切换前备份与失败恢复。"""

from __future__ import annotations

import json
import re
import shutil
import time
import uuid
from typing import TYPE_CHECKING, Any

from nonebot import logger

from pallas.core.foundation.fs_lock import atomic_write_text, interprocess_file_lock
from pallas.core.foundation.paths import plugin_data_dir

if TYPE_CHECKING:
    from pathlib import Path

_BACKUP_ID_RE = re.compile(r"^[0-9a-zA-Z_-]{1,80}$")
_MAX_BACKUPS_PER_PLUGIN = 5


class PluginBackupError(Exception):
    def __init__(self, detail: str, *, status_code: int = 400) -> None:
        self.detail = detail
        self.status_code = status_code
        super().__init__(detail)


def backup_root() -> Path:
    return plugin_data_dir("pb_webui") / "plugin_backups"


def _plugin_backup_dir(plugin_id: str) -> Path:
    from pallas.console.webui.community_plugin_install import validate_plugin_id

    return backup_root() / validate_plugin_id(plugin_id)


def _index_path(plugin_id: str) -> Path:
    return _plugin_backup_dir(plugin_id) / "index.json"


def load_backups(plugin_id: str) -> list[dict[str, Any]]:
    path = _index_path(plugin_id)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return []
    items = raw.get("backups") if isinstance(raw, dict) else None
    if not isinstance(items, list):
        return []
    backups = []
    for item in items:
        if not isinstance(item, dict):
            continue
        backup_id = str(item.get("backup_id") or "").strip()
        if not backup_id or not _BACKUP_ID_RE.fullmatch(backup_id):
            continue
        if not (_plugin_backup_dir(plugin_id) / "files" / backup_id).is_dir():
            continue
        backups.append({**item, "backup_id": backup_id})
    return sorted(backups, key=lambda item: float(item.get("created_at") or 0), reverse=True)


def _save_backups(plugin_id: str, backups: list[dict[str, Any]]) -> None:
    directory = _plugin_backup_dir(plugin_id)
    directory.mkdir(parents=True, exist_ok=True)
    path = _index_path(plugin_id)
    atomic_write_text(path, json.dumps({"schema_version": 1, "backups": backups}, ensure_ascii=False, indent=2) + "\n")


def _read_plugin_version(plugin_dir: Path) -> str | None:
    from pallas.console.webui.plugin_catalog.version import local_plugin_declared_version

    try:
        return local_plugin_declared_version(plugin_dir)
    except Exception:  # noqa: BLE001
        return None


def create_plugin_backup(plugin_id: str, plugin_dir: Path) -> dict[str, Any]:
    if not plugin_dir.is_dir():
        raise PluginBackupError(f"插件目录不存在：{plugin_id}", status_code=404)
    plugin_backup_dir = _plugin_backup_dir(plugin_id)
    files_root = plugin_backup_dir / "files"
    files_root.mkdir(parents=True, exist_ok=True)
    backup_id = f"{int(time.time() * 1000)}-{uuid.uuid4().hex[:8]}"
    target = files_root / backup_id
    try:
        shutil.copytree(plugin_dir, target, symlinks=True)
    except OSError as exc:
        shutil.rmtree(target, ignore_errors=True)
        raise PluginBackupError(f"创建插件备份失败：{exc}", status_code=502) from exc
    meta = {
        "backup_id": backup_id,
        "plugin_id": plugin_id,
        "version": _read_plugin_version(plugin_dir),
        "created_at": time.time(),
    }
    index_path = _index_path(plugin_id)
    with interprocess_file_lock(index_path.with_suffix(index_path.suffix + ".lock")):
        backups = [meta, *load_backups(plugin_id)]
        kept = backups[:_MAX_BACKUPS_PER_PLUGIN]
        for removed in backups[_MAX_BACKUPS_PER_PLUGIN:]:
            shutil.rmtree(files_root / str(removed["backup_id"]), ignore_errors=True)
        _save_backups(plugin_id, kept)
    logger.info("社区插件 [{}] 已创建切换备份 [{}]", plugin_id, backup_id)
    return meta


def restore_plugin_backup(plugin_id: str, backup_id: str) -> dict[str, Any]:
    from pallas.console.webui.community_plugin_install import (
        plugin_install_path,
        validate_plugin_id,
    )

    pid = validate_plugin_id(plugin_id)
    clean_id = (backup_id or "").strip()
    if not clean_id or not _BACKUP_ID_RE.fullmatch(clean_id):
        raise PluginBackupError("非法备份 ID")
    source = _plugin_backup_dir(pid) / "files" / clean_id
    if not source.is_dir():
        raise PluginBackupError(f"备份不存在：{clean_id}", status_code=404)
    dest = plugin_install_path(pid)
    temp_dest = dest.with_name(f".{dest.name}.restore-{uuid.uuid4().hex[:8]}")
    old_dest = dest.with_name(f".{dest.name}.old-{uuid.uuid4().hex[:8]}")
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(source, temp_dest, symlinks=True)
        if dest.exists():
            dest.rename(old_dest)
        temp_dest.rename(dest)
        if old_dest.exists():
            shutil.rmtree(old_dest, ignore_errors=True)
    except OSError as exc:
        if not dest.exists() and old_dest.exists():
            old_dest.rename(dest)
        shutil.rmtree(temp_dest, ignore_errors=True)
        raise PluginBackupError(f"恢复插件备份失败：{exc}", status_code=502) from exc
    logger.info("社区插件 [{}] 已从备份 [{}] 恢复", pid, clean_id)
    return {
        "plugin_id": pid,
        "backup_id": clean_id,
        "restored": True,
        "needs_restart": True,
        "message": f"已恢复 local/plugins/{pid}/ 的备份 {clean_id}，请重启 Bot 后生效。",
    }

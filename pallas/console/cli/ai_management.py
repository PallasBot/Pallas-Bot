"""本机登记可信路径，控制台只能选择已授权的候选。"""

from __future__ import annotations

import json
import os
import tomllib
from pathlib import Path

from pallas.console.cli import ai_ops, ai_supervisor
from pallas.core.foundation.fs_lock import atomic_write_text, interprocess_file_lock


def trusted_target(root: Path) -> bool:
    from pallas.console.cli.ai_release_archive import archive_receipt
    from pallas.console.webui.media_redis_settings import local_directory_trusted

    try:
        if not root.is_absolute() or root.resolve() != root or root.is_symlink():
            return False
        if not root.exists():
            parent = root.parent
            if root == ai_ops.default_ai_root() and not parent.exists():
                parent = parent.parent
            return parent.is_dir() and local_directory_trusted(parent)
        if not local_directory_trusted(root) or (not (root / ".git").exists() and not archive_receipt(root)):
            return False
        if not ai_ops.has_ai_bootstrap_entry(root):
            return False
        if not ai_ops.has_ai_ctl_entry(root):
            return False
        for name in ("pyproject.toml",):
            path = root / name
            if not path.is_file() or path.resolve() != path:
                return False
        project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8")).get("project")
        return isinstance(project, dict) and project.get("name") == "pallas-bot-ai"
    except (OSError, ValueError, RuntimeError):
        return False


def register_root(path: Path) -> dict:
    root = Path(os.path.abspath(path.expanduser()))  # noqa: PTH100 - 保留符号链接供校验
    if not trusted_target(root):
        raise ValueError("请选择可信的 AI 源码仓库或可信父目录下尚不存在的子目录")
    if os.environ.get("PALLAS_AI_ROOT", "").strip() and root != ai_ops.selected_ai_root():
        raise ValueError("PALLAS_AI_ROOT 已固定运行目录，请先在本机解除")
    file = ai_ops.management_path()
    with interprocess_file_lock(file.with_suffix(".lock")):
        settings = ai_ops.management_settings()
        paths = settings.setdefault("roots", [])
        if str(root) not in paths:
            paths.append(str(root))
            atomic_write_text(file, json.dumps(settings, ensure_ascii=False))
    return {"path": str(root), "installed": root.exists()}


def browse_roots(path: str) -> dict:
    default = ai_ops.PROJECT_ROOT.parent
    root = Path(path) if path else default
    if not root.is_absolute() or root.resolve() != root or not root.is_dir():
        raise ValueError("请选择服务器上的真实绝对目录")
    entries = []
    for child in root.iterdir():
        if child.name.startswith("."):
            continue
        try:
            if child.is_symlink() or not child.is_dir():
                continue
        except OSError:
            continue
        entries.append({"name": child.name, "path": str(child), "kind": "dir"})
        if len(entries) >= 1000:
            break
    return {
        "current": str(root),
        "parent": str(root.parent) if root != root.parent else None,
        "entries": sorted(entries, key=lambda item: item["name"].casefold()),
        "default_path": str(default),
        "project_root": str(ai_ops.PROJECT_ROOT),
    }


def management_options() -> list[dict]:
    override = os.environ.get("PALLAS_AI_ROOT", "").strip()
    if override:
        roots = [Path(override).expanduser().absolute()]
    else:
        roots = [ai_ops.DATA_ROOT / "runtimes" / ai_ops.AI_RUNTIME_DIR_NAME]
        sibling = ai_ops.PROJECT_ROOT.parent / ai_ops.AI_REPO_DIR_NAME
        if sibling.exists():
            roots.append(sibling)
        roots.extend(Path(value) for value in ai_ops.management_settings().get("roots", []))
    return [{"path": str(root), "installed": root.exists()} for root in dict.fromkeys(roots) if trusted_target(root)]


def current_target() -> Path:
    return ai_ops.resolve_ai_repo_root() or ai_ops.selected_ai_root() or ai_ops.default_ai_root()


def check_switch(current: Path, target: Path) -> None:
    if current == target:
        return
    for root in (current, target):
        if any(ai_supervisor.service_running(root, name) for name in ("api", "media", "fast")):
            raise ValueError("请先停止媒体服务再切换目录")
        status = ai_supervisor.ai_runtime_status(ai_root=root)
        if status.get("running") or (status.get("health") or {}).get("ok"):
            raise ValueError("媒体服务仍在运行，请先停止再切换目录")


def change_management(path: str, managed: bool, expected: str, *, installed: bool | None = None) -> None:
    from pallas.console.cli.ai_install import forbid_ai_clone
    from pallas.console.cli.media_redis_install import local_media_redis, media_redis_operation_lock
    from pallas.console.webui.ai_install_progress import get_active_ai_install_job
    from pallas.console.webui.media_token_sync import media_token_recovery_status

    file = ai_ops.management_path()
    with media_redis_operation_lock(), interprocess_file_lock(file.with_suffix(".lock")):
        if forbid_ai_clone(read_only=True) or get_active_ai_install_job() is not None:
            raise ValueError("仅本机且无安装任务时可变更托管")
        if media_token_recovery_status(recovery_id="")["pending"]:
            raise ValueError("存在未完成的配置恢复任务，请先复检或回退配置")
        current = current_target()
        if str(current) != expected:
            raise ValueError("当前目录已变化，请刷新后重试")
        option = next((item for item in management_options() if item["path"] == path), None)
        if not option or (installed is not None and installed != option["installed"]):
            raise ValueError("目录未登记或状态已变化，请核对后重试")
        root = Path(path)
        if not managed and (current != root or not option["installed"]):
            raise ValueError("只能解除当前已安装仓库的托管")
        if (not managed or current != root) and ai_supervisor.is_managed_ai_root(current):
            redis = local_media_redis(current, probe=False).public
            if redis.reason_code == "redis_managed_verified":
                raise ValueError("请先停止媒体服务和专用 Redis 再变更托管")
            if redis.source in {"needs_recheck", "external_required"} and (current / ".pallas-media-redis").exists():
                raise ValueError("专用 Redis 状态不明，请先复检再变更托管")
        check_switch(current, root)
        settings = ai_ops.management_settings()
        settings.update(selected=path, managed=managed)
        atomic_write_text(file, json.dumps(settings, ensure_ascii=False))

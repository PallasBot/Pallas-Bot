"""AI 扩展日志路径解析与 kind 映射（Bot 侧跟读本地文件）。"""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

from pallas.console.cli import ai_ops

AiExtensionLogKind = Literal["uvicorn", "celery", "celery-media", "celery-fast"]

AI_EXTENSION_LOG_KINDS: tuple[AiExtensionLogKind, ...] = ("uvicorn", "celery", "celery-media", "celery-fast")

LOG_FIELDS: dict[AiExtensionLogKind, str] = {
    "uvicorn": "uvicorn_log_file",
    "celery": "celery_log_file",
    "celery-media": "celery_media_log_file",
    "celery-fast": "celery_fast_log_file",
}
LOG_FILENAMES: dict[AiExtensionLogKind, tuple[str, ...]] = {
    "uvicorn": ("uvicorn.log", "api.log", "app.log"),
    "celery": ("celery.log",),
    "celery-media": ("celery-media.log",),
    "celery-fast": ("celery-fast.log",),
}
DOCKER_LOG_PATHS: dict[AiExtensionLogKind, str] = {
    "uvicorn": "api/app.log",
    "celery": "fast/app.log",  # 官方 Compose 的历史兼容来源
    "celery-media": "media/app.log",
    "celery-fast": "fast/app.log",
}

DOCKER_AI_LOGS_MOUNT = Path("/ai-logs")


def default_ai_repo_root(bot_repo_root: Path | None = None) -> Path:
    root = bot_repo_root or Path(__file__).resolve().parents[3]
    return root.parent / "Pallas-Bot-AI"


def ai_extension_log_roots(bot_repo_root: Path | None = None) -> list[Path]:
    """Bot 可读日志根：本仓、同级 AI 仓、Docker 共享卷 /ai-logs。"""
    root = (bot_repo_root or Path(__file__).resolve().parents[3]).resolve()
    ai_root = default_ai_repo_root(root)
    roots = [root, ai_root]
    if root == ai_ops.PROJECT_ROOT:
        selected = ai_ops.selected_ai_root()
        if selected and selected not in roots and ai_ops.management_settings().get("selected") == str(selected):
            roots.append(selected / "logs")
    docker_mount = DOCKER_AI_LOGS_MOUNT
    # 固定根不得被符号链接替换为任意外部目录。
    if docker_mount.is_dir() and docker_mount.resolve() == docker_mount:
        roots.append(docker_mount)
    return roots


def is_allowed_log_path(path_s: str, allowed_roots: list[Path] | None = None) -> bool:
    s = (path_s or "").strip()
    if not s:
        return False
    try:
        p = Path(s).resolve()
    except (OSError, RuntimeError, ValueError):
        return False
    roots = allowed_roots if allowed_roots is not None else ai_extension_log_roots()
    for root in roots:
        if p.is_relative_to(root):
            return True
    return False


def pick_existing_log_path(candidates: list[Path], allowed_roots: list[Path]) -> str:
    missing = ""
    for candidate in candidates:
        if not is_allowed_log_path(str(candidate), allowed_roots):
            continue
        try:
            if candidate.resolve() != candidate.absolute():
                continue
            if candidate.is_file():
                return str(candidate)
            if not missing:
                missing = str(candidate)
        except (OSError, RuntimeError):
            continue
    return missing


def ai_extension_base_url_is_local(base_url: str) -> bool:
    try:
        host = (urlparse((base_url or "").strip()).hostname or "").lower()
    except ValueError:
        return False
    return host in {"127.0.0.1", "localhost", "::1"}


def docker_log_mount_matches(cfg: dict[str, Any], roots: list[Path] | None = None) -> bool:
    from pallas.console.cli.ai_supervisor import running_in_docker

    try:
        url = urlparse(str(cfg.get("base_url") or ""))
        matches = url.hostname == "pallasbot-ai" and url.port in {None, 9099}
    except ValueError:
        return False
    return (
        matches
        and running_in_docker()
        and DOCKER_AI_LOGS_MOUNT in (roots if roots is not None else ai_extension_log_roots())
    )


def selected_local_ai_root(allowed_roots: list[Path]) -> Path | None:
    """跟随实际 Runtime 选择，而不遍历其它安装的历史日志。"""
    bot_root = allowed_roots[0]
    if bot_root == ai_ops.PROJECT_ROOT and ai_ops.management_settings().get("selected"):
        selected = ai_ops.resolve_ai_repo_root()
        return selected if selected and is_allowed_log_path(str(selected / "logs"), allowed_roots) else None
    override = os.environ.get("PALLAS_AI_ROOT", "").strip()
    if override:
        root = Path(override).expanduser().absolute()
        if is_allowed_log_path(str(root), allowed_roots) and (root / "scripts/ai_bootstrap.sh").is_file():
            return root
        return None
    managed = bot_root / "data/runtimes/pallas-bot-ai"
    if (managed / "scripts/ai_bootstrap.sh").is_file() or (managed / ".pallas-managed").is_file():
        return managed if is_allowed_log_path(str(managed), allowed_roots) else None
    sibling = default_ai_repo_root(bot_root)
    return sibling if is_allowed_log_path(str(sibling), allowed_roots) else None


def _regular_log_size(path: Path, roots: list[Path]) -> int | None:
    if not is_allowed_log_path(str(path), roots):
        return None
    try:
        if path.resolve() != path.absolute():
            return None
        info = path.lstat()
        return info.st_size if stat.S_ISREG(info.st_mode) else None
    except (OSError, RuntimeError, ValueError):
        return None


def local_empty_api_log_alias(path_s: str, root: Path, roots: list[Path]) -> str | None:
    """仅兼容同一源码安装历史默认路径的空文件；不修改配置。"""
    standard = (root / "logs/api.log", root / "logs/uvicorn.log")
    path = Path(path_s)
    if path not in standard or _regular_log_size(path, roots) != 0:
        return None
    alternative = standard[1] if path == standard[0] else standard[0]
    size = _regular_log_size(alternative, roots)
    return str(alternative) if size is not None and size > 0 else None


def reselect_empty_local_api_log(cfg: dict[str, Any], path_s: str, roots: list[Path]) -> bool:
    if not ai_extension_base_url_is_local(str(cfg.get("base_url") or "")) or docker_log_mount_matches(cfg, roots):
        return False
    root = selected_local_ai_root(roots)
    return root is not None and local_empty_api_log_alias(path_s, root, roots) is not None


def normalize_ai_extension_log_paths(
    raw: dict[str, Any] | None,
    *,
    bot_repo_root: Path | None = None,
) -> dict[str, str]:
    allowed_roots = ai_extension_log_roots(bot_repo_root)
    d = raw or {}
    base_url = str(d.get("base_url") or "http://127.0.0.1:9099")
    docker = docker_log_mount_matches(d, allowed_roots)
    local_root = (
        selected_local_ai_root(allowed_roots) if ai_extension_base_url_is_local(base_url) and not docker else None
    )
    paths: dict[str, str] = {}
    for kind, field in LOG_FIELDS.items():
        explicit = str(d.get(field, "")).strip()
        # 显式配置优先（包括文件暂缺情形）；越界交给两个读取入口一致拒绝。
        if explicit:
            paths[field] = (
                local_empty_api_log_alias(explicit, local_root, allowed_roots) or explicit
                if kind == "uvicorn" and local_root is not None
                else explicit
            )
            continue
        if docker:
            # 旧 Compose 写独立顶层日志；官方分目录布局不回退可能是遗留文件。
            split = (DOCKER_AI_LOGS_MOUNT / "api").is_dir()
            candidates = (
                [DOCKER_AI_LOGS_MOUNT / DOCKER_LOG_PATHS[kind]]
                if split
                else [DOCKER_AI_LOGS_MOUNT / name for name in LOG_FILENAMES[kind]]
            )
        elif local_root is not None:
            # ctl.sh 的源码部署写入 api.log；uvicorn.log 是旧 Docker 启动器文件。
            names = ("api.log", "uvicorn.log", "app.log") if kind == "uvicorn" else LOG_FILENAMES[kind]
            candidates = [local_root / "logs" / name for name in names]
        else:
            candidates = []
        picked = pick_existing_log_path(candidates, allowed_roots)
        if kind == "uvicorn" and local_root is not None and picked:
            picked = local_empty_api_log_alias(picked, local_root, allowed_roots) or picked
        paths[field] = picked
    return paths


def resolve_log_path_for_kind(cfg: dict[str, Any], kind: str) -> str:
    field = LOG_FIELDS.get(kind)  # type: ignore[arg-type]
    if field is None:
        raise ValueError("unsupported AI log kind")
    return str(cfg.get(field, ""))


def ai_extension_log_missing_message(
    cfg: dict[str, Any],
    *,
    path_s: str = "",
    remote_tried: bool = False,
) -> str:
    base_url = str(cfg.get("base_url", "")).strip()
    path_hint = f"（{path_s}）" if path_s else ""
    if remote_tried:
        if base_url and not ai_extension_base_url_is_local(base_url):
            return (
                f"本机无日志{path_hint}，且无法从远端 AI 拉取。"
                "请确认 AI 服务在线、网络可达，并已升级到支持 /api/ops/logs 的版本。"
            )
        return f"本机无日志{path_hint}，且无法从 AI 服务 HTTP 拉取。请确认 AI 服务已启动并可访问。"
    return f"未找到日志文件{path_hint}；请检查对应服务是否启动并写入日志"

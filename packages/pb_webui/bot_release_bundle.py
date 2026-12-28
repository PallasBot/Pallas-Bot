"""Docker 部署包下载后的安全校验、解包与程序文件应用。"""

from __future__ import annotations

import asyncio
import errno
import re
import shutil
import tarfile
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

from packages.pb_webui.manager import resolve_github_release_asset_urls
from pallas.core.shared.utils.stream_download import sync_stream_download_to_file
from pallas.core.shared.utils.update_preflight import require_space, verify_digest


class ReleaseBundleError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class ReleaseBundle:
    tag: str
    root: Path


PROTECTED_TOP_LEVEL = {".git", "data", "local", ".venv", ".pallas-runtime-version.json"}
MERGED_DIRECTORIES = {"config", "resource"}
PROTECTED_MERGED_PATHS = {
    PurePosixPath("config/pallas.toml"),
    PurePosixPath("config/pallas.webui.export.toml"),
    PurePosixPath("config/compose.env"),
    PurePosixPath("resource/voices"),
}


def validate_member(member: tarfile.TarInfo) -> PurePosixPath:
    raw = member.name or ""
    if not raw or raw.startswith(("/", "\\")) or "\\" in raw:
        raise ReleaseBundleError(f"发布包包含禁止的绝对路径：{raw}")
    path = PurePosixPath(raw)
    if path.is_absolute() or ".." in path.parts:
        raise ReleaseBundleError(f"发布包路径越界：{raw}")
    if member.issym() or member.islnk():
        raise ReleaseBundleError(f"发布包包含不允许的链接：{raw}")
    if not (member.isfile() or member.isdir()):
        raise ReleaseBundleError(f"发布包包含不允许的文件类型：{raw}")
    return path


def safe_extract_release_bundle(archive_path: Path, stage_dir: Path, *, expected_tag: str) -> ReleaseBundle:
    expected = (expected_tag or "").strip()
    expected_root = f"pallas-bot-{expected}"
    try:
        with tarfile.open(archive_path, "r:gz") as archive:
            members = archive.getmembers()
            paths = [validate_member(member) for member in members]
            roots = {path.parts[0] for path in paths if path.parts}
            if roots != {expected_root}:
                raise ReleaseBundleError(
                    f"发布包版本或根目录不匹配：期望 {expected_root}，实际 {', '.join(sorted(roots)) or '(空)'}"
                )
            stage_dir.mkdir(parents=True, exist_ok=True)
            require_space(stage_dir, sum(item.size for item in members))
            archive.extractall(stage_dir, members=members, filter="data")
    except ReleaseBundleError:
        raise
    except (OSError, tarfile.TarError) as err:
        raise ReleaseBundleError(f"无法读取发布包：{err}") from err

    root = stage_dir / expected_root
    required = (root / "pyproject.toml", root / "uv.lock", root / "pallas", root / "packages")
    if not all(path.exists() for path in required) or not (root / "bot.py").is_file():
        raise ReleaseBundleError("发布包结构不完整：缺少 bot.py、pyproject.toml、uv.lock、pallas 或 packages")
    return ReleaseBundle(tag=expected, root=root)


def is_protected_merged_path(relative: PurePosixPath) -> bool:
    return any(relative == protected or protected in relative.parents for protected in PROTECTED_MERGED_PATHS)


def release_sources(root: Path):
    for source in root.iterdir():
        if source.name in PROTECTED_TOP_LEVEL or source.name.startswith(".env"):
            continue
        if source.name in MERGED_DIRECTORIES:
            for path in source.rglob("*"):
                if path.is_file() and not is_protected_merged_path(PurePosixPath(path.relative_to(root))):
                    yield path
        else:
            yield source


def tree_size(path: Path) -> int:
    if path.is_dir():
        return sum(item.stat().st_size for item in path.rglob("*") if not item.is_symlink() and item.is_file())
    return path.stat().st_size if path.exists() else 0


def backup_target(target: Path, saved: Path) -> None:
    saved.parent.mkdir(parents=True, exist_ok=True)
    try:
        target.rename(saved)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        # OverlayFS 可能拒绝目录重命名。由调用方登记完整备份后再清理原件。
        if target.is_dir():
            shutil.copytree(target, saved, symlinks=True)
        else:
            shutil.copy2(target, saved)


@contextmanager
def release_transaction(bundle: ReleaseBundle, target_root: Path):
    sources = list(release_sources(bundle.root))
    targets = [target_root / source.relative_to(bundle.root) for source in sources]
    for target in targets:
        if target.resolve() != target_root.resolve() / target.relative_to(target_root):
            raise ReleaseBundleError(f"拒绝覆盖链接路径：{target}")
        if target.is_mount():
            raise ReleaseBundleError(f"拒绝覆盖独立挂载点：{target}")
    require_space(target_root, sum(map(tree_size, sources)) + sum(map(tree_size, targets)))
    backup = Path(tempfile.mkdtemp(prefix=".pallas-backup-", dir=target_root))
    changes: list[tuple[Path, Path | None]] = []
    try:
        for source, target in zip(sources, targets, strict=True):
            saved = backup / target.relative_to(target_root) if target.exists() else None
            if saved:
                backup_target(target, saved)
            changes.append((target, saved))
            if saved and target.exists():
                if target.is_dir():
                    shutil.rmtree(target)
                else:
                    target.unlink()
            target.parent.mkdir(parents=True, exist_ok=True)
            if source.is_dir():
                shutil.copytree(source, target)
            else:
                shutil.copy2(source, target)
        yield {
            "tag": bundle.tag,
            "applied_file_count": sum(
                1 for s in sources for p in ([s] if s.is_file() else s.rglob("*")) if p.is_file()
            ),
        }
    except BaseException:
        failures = []
        for target, saved in reversed(changes):
            try:
                if target.is_dir():
                    shutil.rmtree(target)
                else:
                    target.unlink(missing_ok=True)
                if saved:
                    shutil.move(saved, target)
            except OSError:
                failures.append(str(target))
        if failures:
            raise ReleaseBundleError(f"回滚未完成：{failures}。保留备份 {backup}，请勿重启，建议从原镜像重建") from None
        shutil.rmtree(backup, ignore_errors=True)
        raise
    else:
        shutil.rmtree(backup, ignore_errors=True)


async def prepare_docker_release_bundle(
    *,
    temp_root: Path,
    repo: str,
    tag: str,
    github_token: str = "",
    on_progress: Callable[[int, str], None] | None = None,
) -> ReleaseBundle:
    release_tag = (tag or "").strip()
    if not release_tag or "/" in release_tag or "\\" in release_tag:
        raise ReleaseBundleError("缺少 Release 版本")

    def report(percent: int, message: str) -> None:
        if on_progress is not None:
            on_progress(percent, message)

    asset = f"pallas-bot-{release_tag}.tar.gz"
    report(5, "解析 Release 下载地址…")
    digests = {}
    urls = await resolve_github_release_asset_urls(repo, asset, release_tag, token=github_token, digests=digests)
    if not urls:
        raise ReleaseBundleError(f"Release {release_tag} 缺少部署包 {asset}")

    digest = digests.get(asset, "")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest, re.IGNORECASE):
        raise ReleaseBundleError(f"无法获取 {asset} 的可信 GitHub SHA-256 摘要，已拒绝安装")

    archive_path = temp_root / asset
    require_space(temp_root)
    errors: list[str] = []
    for index, url in enumerate(urls):
        try:
            report(15, "下载 Release 部署包…")
            await asyncio.to_thread(sync_stream_download_to_file, url, archive_path, update_network=True)
            report(60, "校验并解压 Release 部署包…")
            await asyncio.to_thread(verify_digest, archive_path, digest)
            return await asyncio.to_thread(
                safe_extract_release_bundle, archive_path, temp_root / f"stage-{index}", expected_tag=release_tag
            )
        except Exception as err:  # noqa: BLE001
            errors.append(str(err))
    raise ReleaseBundleError("Release 部署包下载或校验失败：" + " | ".join(errors))

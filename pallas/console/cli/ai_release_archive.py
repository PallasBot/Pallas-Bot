"""Official, self-contained AI releases. Never use GitHub's generated source archives."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import tarfile
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING

import httpx

from pallas.console.cli import ai_ops
from pallas.core.shared.utils import update_network
from pallas.core.shared.utils.github_release import (
    github_auth_headers,
    github_release_api_url,
    github_release_asset_url,
)

if TYPE_CHECKING:
    from collections.abc import Generator
    from typing import BinaryIO

REPO = "PallasBot/Pallas-Bot-AI"
RECEIPT = ".pallas-ai-release.json"
UNPUBLISHED = "官方尚未发布自包含归档包，当前需先安装 Git"
HOSTS = {"api.github.com", "github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com"}
TAG = re.compile(r"v(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}")
COMMIT = re.compile(r"[0-9a-f]{40}")
STATE = (".env", ".pallas-managed", ".pallas-media-redis", "logs", "data", ".venv")
MAX_ARCHIVE = 256 * 1024**2


class ArchiveError(RuntimeError):
    """Only fixed, public diagnostics may leave the installer."""


@dataclass(frozen=True)
class Release:
    tag: str
    commit: str
    sha256: str | None = None

    @property
    def filename(self) -> str:
        return f"pallas-bot-ai-{self.tag}.tar.gz"


def valid_relative(name: str) -> bool:
    return (
        bool(name)
        and not re.search(r'[<>:"\\|?*\x00-\x1f]', name)
        and all(
            part not in {"", ".", ".."} and not part.endswith((" ", ".")) and not PureWindowsPath(part).is_reserved()
            for part in name.split("/")
        )
    )


def read_receipt(root: Path) -> Release | None:
    path = root / RECEIPT
    try:
        if path.is_symlink() or not path.is_file() or path.resolve() != path.absolute():
            return None
        with path.open("rb") as stream:
            raw = stream.read(65537)
        if len(raw) > 65536:
            return None
        data = json.loads(raw)
        if not isinstance(data, dict) or type(data.get("schema_version")) is not int or data["schema_version"] != 1:
            return None
        tag, commit, modules = data.get("tag"), data.get("commit"), data.get("submodules")
        if (
            not isinstance(tag, str)
            or not TAG.fullmatch(tag)
            or not isinstance(commit, str)
            or not COMMIT.fullmatch(commit)
        ):
            return None
        if not isinstance(modules, dict) or not all(
            valid_relative(name) and isinstance(sha, str) and COMMIT.fullmatch(sha) for name, sha in modules.items()
        ):
            return None
        return Release(tag, commit)
    except (OSError, RuntimeError, ValueError):
        return None


def archive_candidate(root: Path) -> bool:
    return not (root / ".git").exists() and (
        os.path.lexists(root / RECEIPT) or os.path.lexists(root / ".pallas-managed")
    )


def archive_receipt(root: Path) -> Release | None:
    """Validate on-disk provenance separately from the user's current management selection."""
    marker = root / ".pallas-managed"
    try:
        if os.path.lexists(root / ".git") or marker.is_symlink() or not marker.is_file():
            return None
        if marker.stat().st_size > 128 or marker.read_bytes().strip() != b"managed-by=pallas-bot":
            return None
        if not ai_ops.has_ai_bootstrap_entry(root) or not ai_ops.has_ai_ctl_entry(root):
            return None
        return read_receipt(root)
    except OSError:
        return None


def managed_release(root: Path) -> Release | None:
    from pallas.console.cli.ai_supervisor import is_managed_ai_root

    return archive_receipt(root) if archive_candidate(root) and is_managed_ai_root(root) else None


@contextmanager
def archive_operation() -> Generator[None, None, None]:
    try:
        yield
    except (
        httpx.HTTPError,
        httpx.InvalidURL,
        OSError,
        ValueError,
        ImportError,
        RecursionError,
        tarfile.TarError,
        EOFError,
    ):
        raise ArchiveError("无法安全获取或安装官方归档，请检查网络、磁盘与发行文件") from None


def download(client: httpx.Client, url: str, output: BinaryIO, limit: int) -> None:
    target = httpx.URL(url)
    for hop in range(6):
        if target.scheme != "https" or target.host not in HOSTS or target.port is not None or target.userinfo:
            raise ArchiveError("官方归档下载地址不受信任")
        headers = {"Accept-Encoding": "identity"}
        if hop == 0 and target.host == "api.github.com":
            headers.update(github_auth_headers(update_network.update_github_token()))
        with client.stream("GET", target, headers=headers) as response:
            if response.has_redirect_location:
                target = target.join(response.headers["location"])
                continue
            if response.status_code == 404 and url == github_release_api_url(REPO):
                raise ArchiveError(UNPUBLISHED)
            if response.status_code != 200:
                raise ArchiveError("无法下载官方发行文件，请检查网络与 GitHub 访问设置")
            for chunk in response.iter_bytes(65536):
                if output.tell() + len(chunk) > limit:
                    raise ArchiveError("官方发行文件超过大小限制")
                output.write(chunk)
            return
    raise ArchiveError("官方归档下载重定向次数过多")


def fetch_bytes(client: httpx.Client, url: str, limit: int = 1024**2) -> bytes:
    buffer = io.BytesIO()
    download(client, url, buffer, limit)
    return buffer.getvalue()


def official_tag(client: httpx.Client) -> str:
    data = json.loads(fetch_bytes(client, github_release_api_url(REPO)))
    if not isinstance(data, dict) or data.get("draft") is not False or data.get("prerelease") is not False:
        raise ArchiveError(UNPUBLISHED)
    tag, assets = data.get("tag_name"), data.get("assets")
    if not isinstance(tag, str) or not TAG.fullmatch(tag) or not isinstance(assets, list):
        raise ArchiveError(UNPUBLISHED)
    for name in (f"pallas-bot-ai-{tag}.tar.gz", "SHA256SUMS.txt"):
        matches = [item for item in assets if isinstance(item, dict) and item.get("name") == name]
        if len(matches) != 1:
            raise ArchiveError(UNPUBLISHED)
        if matches[0].get("browser_download_url") != github_release_asset_url(REPO, name, tag):
            raise ArchiveError("官方发行附件地址无效")
    return tag


def probe_ai_release_archive() -> Release:
    with (
        archive_operation(),
        httpx.Client(**update_network.update_httpx_options(), timeout=8, follow_redirects=False) as client,
    ):
        tag = official_tag(client)
        sums = fetch_bytes(client, github_release_asset_url(REPO, "SHA256SUMS.txt", tag), 65536)
        filename = f"pallas-bot-ai-{tag}.tar.gz"
        lines = [line for line in sums.decode("utf-8").splitlines() if line.endswith("  " + filename)]
        if len(lines) != 1 or not re.fullmatch(r"[a-f0-9]{64}  " + re.escape(filename), lines[0]):
            raise ArchiveError("官方归档缺少唯一有效的 SHA-256 校验值")
        # target_commitish may be a branch. Resolve the release tag to the actual commit.
        data = json.loads(fetch_bytes(client, f"https://api.github.com/repos/{REPO}/commits/{tag}"))
        commit = data.get("sha") if isinstance(data, dict) else None
        if not isinstance(commit, str) or not COMMIT.fullmatch(commit):
            raise ArchiveError("无法确认官方归档对应的提交")
        return Release(tag, commit, lines[0][:64])


def fetch_archive(release: Release, path: Path) -> None:
    if not release.sha256 or probe_ai_release_archive() != release:
        raise ArchiveError("目标版本已变化，请重新预览")
    url = github_release_asset_url(REPO, release.filename, release.tag)
    with httpx.Client(**update_network.update_httpx_options(), timeout=30, follow_redirects=False) as client:
        with path.open("xb") as output:
            download(client, url, output, MAX_ARCHIVE)
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != release.sha256:
            raise ArchiveError("官方归档 SHA-256 校验失败")


def member_target(root: Path, prefix: str, member: tarfile.TarInfo) -> Path:
    if member.type not in (tarfile.DIRTYPE, tarfile.REGTYPE, tarfile.AREGTYPE):
        raise ArchiveError("归档包含不允许的文件类型")
    if member.name == prefix and member.isdir():
        return root
    top, _, name = member.name.partition("/")
    if top != prefix or not valid_relative(name) or name.partition("/")[0].lower() in (*STATE, ".git"):
        raise ArchiveError("归档包含不安全的路径")
    dest = root / name
    if not dest.resolve().is_relative_to(root):
        raise ArchiveError("归档路径越界")
    return dest


def unpack_archive(path: Path, root: Path, release: Release) -> None:
    prefix = release.filename.removesuffix(".tar.gz")
    remaining = 1024**3
    with tarfile.open(path, "r|gz") as archive:
        for index, member in enumerate(archive):
            remaining -= member.size
            if index >= 100_000 or member.size < 0 or remaining < 0 or member.issparse():
                raise ArchiveError("归档展开超过安全限制")
            dest = member_target(root, prefix, member)
            if member.isdir():
                dest.mkdir(parents=True, exist_ok=True)
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            with archive.extractfile(member) as source, dest.open("xb") as output:
                shutil.copyfileobj(source, output)
            if member.mode & 0o111:
                dest.chmod(0o755)
    if read_receipt(root) != Release(release.tag, release.commit):
        raise ArchiveError("官方归档收据与确认版本不符")
    if os.name == "posix":
        (root / RECEIPT).chmod(0o444)
    if not ai_ops.supports_python_bootstrap(root) or not ai_ops.supports_python_ctl(root):
        raise ArchiveError("官方归档缺少安全的 Python 入口")


def preserve_state(old: Path, new: Path, moved: list[tuple[Path, Path]]) -> None:
    def transfer(source: Path, dest: Path) -> None:
        if source.is_symlink() or source.is_junction():
            raise ArchiveError("运行数据路径含链接，无法安全更新")
        if dest.exists():
            if source.is_dir() and dest.is_dir():
                for child in source.iterdir():
                    transfer(child, dest / child.name)
                return
            if not source.is_file() or not dest.is_file():
                raise ArchiveError("运行数据路径与发行文件冲突")
            if dest.name.endswith("-manifest.json") or dest == new / "resource/sing/registry.yaml":
                return
            dest.unlink()
        source.rename(dest)
        moved.append((source, dest))

    for name in (*STATE, "resource"):
        if os.path.lexists(old / name):
            transfer(old / name, new / name)


def switch_release(root: Path, staged: Path, backup: Path) -> None:
    moved = []
    root.rename(backup)
    try:
        preserve_state(backup, staged, moved)
        staged.rename(root)
    except BaseException:
        for source, dest in reversed(moved):
            dest.rename(source)
        backup.rename(root)
        raise


def publish(root: Path, release: Release, previous: Release | None) -> None:
    from pallas.console.cli.ai_install import default_ai_clone_target, forbid_ai_clone
    from pallas.console.cli.ai_management import trusted_target
    from pallas.console.cli.ai_supervisor import mark_ai_root_managed
    from pallas.console.cli.media_redis_install import media_redis_operation_lock

    if forbid_ai_clone(read_only=True) or not trusted_target(root):
        raise ArchiveError("仅允许在可信本机目录安装官方归档")
    root.parent.mkdir(parents=True, exist_ok=True)
    identity = root.stat() if previous else None
    workspace = Path(tempfile.mkdtemp(dir=root.parent, prefix=".pallas-ai-"))
    backup = workspace / "previous"
    staged = workspace / "runtime"
    try:
        fetch_archive(release, workspace / "release.tar.gz")
        staged.mkdir()
        unpack_archive(workspace / "release.tar.gz", staged, release)
        mark_ai_root_managed(staged)
        if not trusted_target(staged):
            raise ArchiveError("归档项目或托管标记无效")
        with media_redis_operation_lock():
            if forbid_ai_clone(read_only=True) or not trusted_target(root):
                raise ArchiveError("安装目录或部署归属已变化")
            if previous is None:
                if os.path.lexists(root) or root != default_ai_clone_target():
                    raise ArchiveError("安装目录已变化")
                staged.rename(root)
            else:
                if (
                    managed_release(root) != previous
                    or root != ai_ops.resolve_ai_repo_root()
                    or identity is None
                    or not os.path.samestat(root.stat(), identity)
                ):
                    raise ArchiveError("归档安装目录已变化，请重新预览")
                switch_release(root, staged, backup)
    finally:
        # A failed rollback must leave BOTH trees available for manual recovery.
        if not backup.exists() or not staged.exists():
            shutil.rmtree(workspace, ignore_errors=True)


def install_ai_release_archive(release: Release) -> Path:
    from pallas.console.cli.ai_install import default_ai_clone_target

    with archive_operation():
        root = default_ai_clone_target()
        if os.path.lexists(root):
            raise ArchiveError("目标目录已存在")
        publish(root, release, None)
        return root


def update_ai_release_archive(root: Path, release: Release) -> dict:
    with archive_operation():
        previous = managed_release(root)
        if previous is None or root != ai_ops.resolve_ai_repo_root():
            raise ArchiveError("仅允许更新已托管的官方归档")
        publish(root, release, previous)
        return {
            "ai_root": str(root),
            "before": previous.commit,
            "after": release.commit,
            "changed": previous != Release(release.tag, release.commit),
        }

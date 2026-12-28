"""社区插件安装到 local/plugins/（git clone）。"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Any

from nonebot import logger
from packaging.version import InvalidVersion, Version

from pallas.console.cli.bot_process import bot_lifecycle_available
from pallas.console.cli.source_update import plugin_mutation
from pallas.console.webui.community_plugin_deps import install_missing_dependencies
from pallas.console.webui.community_plugin_index import load_community_plugin_index_safe
from pallas.core.foundation.paths import PROJECT_ROOT
from pallas.core.shared.utils.git_mirror import (
    BUILTIN_MIRRORS,
    canonical_github_https_url,
    iter_mirrors_for_failover,
    mirror_by_id,
    rewrite_github_url,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    ProgressReporter = Callable[[int, str], None]

COMMUNITY_PLUGINS_DIR = "local/plugins"
INSTALL_TIMEOUT_S = 300.0
UNINSTALL_TIMEOUT_S = 60.0
PLUGIN_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
GIT_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
ALLOWED_GIT_HOSTS = ("github.com", "gitlab.com", "gitee.com", "codeberg.org")
# 子目录插件包布局的安装元数据（放仓库壳外，避免被 git clean 误删）
_INSTALL_META_DIR = ".pallas-install"
_NON_PLUGIN_SUBDIRS = frozenset({"tests", "test", ".git", ".pallas-install"})


def _report(on_progress: ProgressReporter | None, percent: int, message: str) -> None:
    if on_progress is not None:
        on_progress(percent, message)


class CommunityPluginInstallError(Exception):
    def __init__(self, detail: str, *, status_code: int = 400) -> None:
        self.detail = detail
        self.status_code = status_code
        super().__init__(detail)


def community_plugins_root() -> Path:
    return PROJECT_ROOT / COMMUNITY_PLUGINS_DIR


def validate_plugin_id(plugin_id: str) -> str:
    pid = (plugin_id or "").strip()
    if not pid or not PLUGIN_ID_RE.fullmatch(pid):
        raise CommunityPluginInstallError("插件 ID 须为小写字母开头，仅含字母数字下划线")
    return pid


def validate_git_repository(url: str) -> str:
    repo = (url or "").strip()
    if not repo:
        raise CommunityPluginInstallError("缺少 git 仓库地址")
    lower = repo.lower()
    if lower.startswith("git@"):
        host_part = repo.split(":", 1)[0]
        host = host_part.split("@", 1)[-1].lower()
    elif lower.startswith(("https://", "http://")):
        host = repo.split("//", 1)[1].split("/", 1)[0].lower()
    else:
        raise CommunityPluginInstallError("仅支持 https:// 或 git@ 形式的 git 仓库")
    if not any(host == h or host.endswith(f".{h}") for h in ALLOWED_GIT_HOSTS):
        raise CommunityPluginInstallError(f"不支持的 git 主机：{host}")
    if ".." in repo or "\0" in repo:
        raise CommunityPluginInstallError("非法仓库地址")
    return repo


def validate_git_ref(ref: str) -> str:
    value = (ref or "").strip()
    if not value:
        return "main"
    if not GIT_REF_RE.fullmatch(value) or ".." in value or "/." in value or value.endswith((".", "/")) or "@{" in value:
        raise CommunityPluginInstallError(f"非法 Git 版本引用：{ref}")
    return value


async def ensure_community_plugin_compatible(plugin_id: str) -> str | None:
    from pallas import __version__

    try:
        current_version = Version(__version__)
    except InvalidVersion as e:
        raise CommunityPluginInstallError(f"当前 Pallas-Bot 版本无效：{__version__}") from e

    try:
        index = await load_community_plugin_index_safe()
    except Exception as e:  # noqa: BLE001
        logger.warning("社区插件兼容性索引加载失败：{}", e)
        return "兼容性未验证（索引加载失败）"
    if not isinstance(index, dict) or index.get("error"):
        return "兼容性未验证（索引加载失败）"
    entries = index.get("plugins")
    if not isinstance(entries, list):
        return "兼容性未验证（索引加载失败）"

    entry = next(
        (row for row in entries if isinstance(row, dict) and str(row.get("plugin_id") or "").strip() == plugin_id),
        None,
    )
    if entry is None:
        return "兼容性未验证（索引中未找到该插件）"
    minimum = str(entry.get("min_pallas_version") or "").strip()
    if not minimum:
        return "兼容性未验证（索引未声明最低 Pallas 版本）"
    try:
        minimum_version = Version(minimum)
    except InvalidVersion as e:
        raise CommunityPluginInstallError(
            f"插件 {plugin_id} 的最低版本声明无效：{minimum}",
        ) from e
    if current_version < minimum_version:
        raise CommunityPluginInstallError(
            f"插件 {plugin_id} 需要 Pallas-Bot >= {minimum}，当前版本为 {__version__}",
        )
    return None


def webui_community_install_enabled() -> bool:
    return shutil.which("git") is not None


def extra_plugin_dirs_ready() -> bool:
    from pallas.core.foundation.config.repo_settings import resolve_extra_plugin_dirs

    want = COMMUNITY_PLUGINS_DIR.replace("\\", "/").rstrip("/")
    for d in resolve_extra_plugin_dirs():
        norm = d.strip().replace("\\", "/").rstrip("/")
        if norm == want:
            return True
    return False


def tail_output(text: str, *, limit: int = 2000) -> str:
    t = (text or "").strip()
    if len(t) <= limit:
        return t
    return t[-limit:]


async def run_git_command(timeout_s: float, *args: str, cwd: str | None = None) -> tuple[int, str, str]:
    if shutil.which("git") is None:
        raise CommunityPluginInstallError(
            "未找到 git 命令，请在本体环境安装 git 或手工 clone 到 local/plugins/",
            status_code=503,
        )
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=cwd or str(PROJECT_ROOT),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
    except asyncio.TimeoutError:  # noqa: UP041
        proc.kill()
        await proc.wait()
        raise CommunityPluginInstallError("git 命令超时", status_code=504) from None
    out = out_b.decode(errors="replace").strip() if out_b else ""
    err = err_b.decode(errors="replace").strip() if err_b else ""
    return int(proc.returncode or 0), out, err


def plugin_install_path(plugin_id: str) -> Path:
    return community_plugins_root() / validate_plugin_id(plugin_id)


def local_plugin_installed(plugin_id: str) -> bool:
    path = plugin_install_path(plugin_id)
    return path.is_dir() and (path / "__init__.py").is_file()


def _install_meta_path(plugin_id: str) -> Path:
    return community_plugins_root() / _INSTALL_META_DIR / f"{validate_plugin_id(plugin_id)}.json"


def _read_install_meta(plugin_id: str) -> dict[str, str] | None:
    try:
        data = json.loads(_install_meta_path(plugin_id).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _write_install_meta(plugin_id: str, meta: dict[str, str]) -> None:
    path = _install_meta_path(plugin_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")


def _clear_install_meta(plugin_id: str) -> None:
    try:
        _install_meta_path(plugin_id).unlink()
    except OSError:
        pass


def _directory_path(root: Path, candidate: Path) -> Path | None:
    try:
        root_real = root.resolve(strict=True)
        candidate_real = candidate.resolve(strict=True)
        candidate_real.relative_to(root_real)
    except (OSError, RuntimeError, ValueError):
        return None
    return candidate_real if candidate_real.is_dir() else None


def _plugin_package_path(root: Path, candidate: Path) -> Path | None:
    """返回仓库内有效插件包的真实路径，拒绝越界包和嵌套 Git 仓库。"""
    if candidate != root and candidate.is_symlink():
        return None
    candidate_real = _directory_path(root, candidate)
    if candidate_real is None:
        return None
    init_path = candidate_real / "__init__.py"
    if init_path.is_symlink():
        return None
    try:
        root_real = root.resolve(strict=True)
        init_real = init_path.resolve(strict=True)
        init_real.relative_to(root_real)
    except (OSError, RuntimeError, ValueError):
        return None
    if not init_real.is_file():
        return None
    if ".git" in candidate_real.relative_to(root_real).parts:
        return None
    if candidate_real != root_real:
        git_metadata = candidate_real / ".git"
        if git_metadata.exists() or git_metadata.is_symlink():
            return None
    return candidate_real


def find_plugin_package(root: Path) -> Path | None:
    """定位插件包；先按 pyproject 声明，再对根目录和 src 做唯一候选兜底。"""
    from pallas.core.platform.bot_runtime.pyproject_plugins import parse_nonebot_plugin_config

    if not root.is_dir():
        return None
    root_real = _directory_path(root, root)
    if root_real is None:
        return None
    root_init = root / "__init__.py"
    if root_init.is_file() or root_init.is_symlink():
        return root if _plugin_package_path(root, root_init.parent) is not None else None

    modules, plugin_dirs = parse_nonebot_plugin_config(root / "pyproject.toml")
    search_dirs: list[Path] = []
    for plugin_dir in plugin_dirs:
        relative = Path(plugin_dir.replace("\\", "/"))
        if relative.is_absolute() or ".." in relative.parts:
            continue
        resolved = _directory_path(root_real, root_real / relative)
        if resolved is not None and resolved.is_dir() and resolved not in search_dirs:
            search_dirs.append(resolved)

    src_dir = _directory_path(root_real, root_real / "src")
    for directory in (root_real, src_dir):
        if directory is not None and directory.is_dir() and directory not in search_dirs:
            search_dirs.append(directory)

    declared: set[Path] = set()
    for mod in modules:
        top = mod.strip().split(".", 1)[0]
        if not top.isidentifier():
            continue
        for directory in search_dirs:
            package = _plugin_package_path(root_real, directory / top)
            if package is not None:
                declared.add(package)
    if len(declared) == 1:
        return next(iter(declared))
    if declared:
        return None

    candidates: set[Path] = set()
    for directory in search_dirs:
        try:
            entries = directory.iterdir()
            for entry in entries:
                if entry.name in _NON_PLUGIN_SUBDIRS or (directory == root_real and entry.name == "src"):
                    continue
                package = _plugin_package_path(root_real, entry)
                if package is not None:
                    candidates.add(package)
        except OSError:
            continue
    return next(iter(candidates)) if len(candidates) == 1 else None


def _promote_subdir_plugin(dest: Path, subdir: Path) -> None:
    """把子目录插件包内容提升到仓库根目录，使 local/plugins/<id>/__init__.py 直接存在。"""
    try:
        dest_real = dest.resolve(strict=True)
        subdir_real = subdir.resolve(strict=True)
        subdir_real.relative_to(dest_real)
    except (OSError, RuntimeError, ValueError) as e:
        raise CommunityPluginInstallError("插件包路径越出仓库目录，拒绝自动适配", status_code=502) from e
    if subdir_real == dest_real or (subdir_real / ".git").exists() or (subdir_real / ".git").is_symlink():
        raise CommunityPluginInstallError("插件包路径包含 Git 元数据，拒绝自动适配", status_code=502)
    for item in sorted(subdir_real.iterdir(), key=lambda p: p.name):
        target = dest / item.name
        if target.exists() or target.is_symlink():
            raise CommunityPluginInstallError(
                f"插件包子目录 {subdir_real.name} 与仓库根目录存在同名文件 {item.name}，无法自动适配",
                status_code=502,
            )
        try:
            shutil.move(str(item), str(target))
        except OSError as e:
            raise CommunityPluginInstallError(
                f"插件包子目录 {subdir_real.name} 提升失败：{e}",
                status_code=502,
            ) from e
    shutil.rmtree(subdir_real)


@plugin_mutation(CommunityPluginInstallError)
async def install_community_plugin(
    plugin_id: str,
    *,
    repository_url: str,
    ref: str = "main",
    version: str | None = None,
    allow_incompatible: bool = False,
    lock_version: bool = False,
    on_progress: ProgressReporter | None = None,
) -> dict[str, str | bool]:
    pid = validate_plugin_id(plugin_id)
    repo = validate_git_repository(repository_url)
    explicit_version = (version or "").strip() or None
    raw_ref = (ref or "main").strip() or "main"
    if explicit_version and raw_ref == "main":
        raw_ref = f"v{explicit_version}"
    branch = validate_git_ref(raw_ref)
    dest = plugin_install_path(pid)
    _report(on_progress, 5, "准备安装…")
    if dest.exists():
        raise CommunityPluginInstallError(
            f"local/plugins/{pid} 已存在，请先卸载或手工更新",
            status_code=409,
        )
    from pallas.console.webui.plugin_version_control import (
        PluginVersionError,
        ensure_community_version_compatible,
        get_version_lock,
        recommended_community_version,
        set_version_lock,
    )

    selected_by_platform = False
    recommended: dict[str, Any] | None = None
    if explicit_version is None:
        locked = get_version_lock("community", pid)
        if locked:
            explicit_version = str(locked.get("version") or "").strip() or None
            branch = validate_git_ref(str(locked.get("ref") or branch))
        else:
            try:
                recommended, _repo = await recommended_community_version(pid, repo)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Community plugin recommended version check failed for [{}]: [{}]", pid, exc)
            if recommended:
                explicit_version = str(recommended.get("version") or "").strip() or None
                branch = validate_git_ref(str(recommended.get("tag") or f"v{explicit_version}"))
                selected_by_platform = True
    compatibility_warning = ""
    if explicit_version and not selected_by_platform:
        try:
            compatibility_warning = await ensure_community_version_compatible(
                pid,
                repo,
                explicit_version,
                ref=branch,
                allow_incompatible=allow_incompatible,
            )
        except PluginVersionError as exc:
            raise CommunityPluginInstallError(exc.detail, status_code=exc.status_code) from exc
    elif explicit_version and selected_by_platform:
        recommended_entry = recommended or {}
        if recommended_entry.get("compatibility") == "unknown":
            compatibility_warning = f"版本 {explicit_version} 未声明最低 Pallas-Bot 版本，兼容性未验证。"
    else:
        compatibility_warning = await ensure_community_plugin_compatible(pid) or ""
    _clear_install_meta(pid)
    dest.parent.mkdir(parents=True, exist_ok=True)
    logger.info(
        "Community plugin [{}] is being installed from repository [{}] at ref [{}]",
        pid,
        repo,
        branch,
    )
    last_detail = ""
    clone_ok = False
    out = ""
    _report(on_progress, 15, "git clone…")
    for mirror in iter_mirrors_for_failover("community"):
        clone_url = rewrite_github_url(repo, mirror)
        code, out, err = await run_git_command(
            INSTALL_TIMEOUT_S,
            "clone",
            "--depth",
            "1",
            "--branch",
            branch,
            clone_url,
            str(dest),
        )
        if code == 0:
            clone_ok = True
            break
        last_detail = err or out or "(无输出)"
        if dest.exists():
            shutil.rmtree(dest, ignore_errors=True)
    if not clone_ok:
        raise CommunityPluginInstallError(
            f"git clone 失败：{tail_output(last_detail)}",
            status_code=502,
        )
    _report(on_progress, 80, "校验插件包…")
    package = find_plugin_package(dest)
    package_meta: dict[str, str] | None = None
    if package is None:
        shutil.rmtree(dest, ignore_errors=True)
        raise CommunityPluginInstallError(
            "未找到唯一且安全的插件包，请检查 __init__.py 和 pyproject.toml 声明（不是有效 NoneBot 插件包）",
            status_code=502,
        )
    if package != dest:
        package_meta = {
            "layout": "subdir",
            "subdir": package.relative_to(dest.resolve()).as_posix(),
            "plugin_id": pid,
        }
        try:
            _promote_subdir_plugin(dest, package)
        except CommunityPluginInstallError:
            shutil.rmtree(dest, ignore_errors=True)
            raise
    _report(on_progress, 85, "安装依赖…")
    installed_deps, still_missing, deps_error = await install_missing_dependencies(dest, on_progress=on_progress)
    if still_missing:
        _clear_install_meta(pid)
        shutil.rmtree(dest, ignore_errors=True)
        raise CommunityPluginInstallError(
            f"依赖安装失败：{deps_error}。请手动执行：uv pip install {' '.join(still_missing)}",
            status_code=502,
        )
    if package_meta is not None:
        _write_install_meta(pid, package_meta)
    _report(on_progress, 92, "依赖安装完成")
    dirs_ready = extra_plugin_dirs_ready()
    msg = f"已安装到 local/plugins/{pid}/。"
    if compatibility_warning:
        msg += f" {compatibility_warning}。"
    if not dirs_ready:
        msg += ' 请在 config/pallas.toml 的 [bootstrap].extra_plugin_dirs 加入 "local/plugins"。'
    _report(on_progress, 95, "安装完成")
    if (version or "").strip():
        set_version_lock("community", pid, explicit_version or "", ref=branch, lock=lock_version)
    return {
        "plugin_id": pid,
        "local_path": f"{COMMUNITY_PLUGINS_DIR}/{pid}/",
        "installed": True,
        "needs_restart": True,
        "extra_plugin_dirs_ready": dirs_ready,
        "restart_available": bot_lifecycle_available(),
        "deps_installed": installed_deps,
        "deps_missing": still_missing,
        "version": explicit_version,
        "ref": branch,
        "message": msg,
        "stdout_tail": tail_output(out),
    }


@plugin_mutation(CommunityPluginInstallError)
async def update_community_plugin(
    plugin_id: str,
    *,
    ref: str = "main",
    version: str | None = None,
    allow_incompatible: bool = False,
    lock_version: bool = False,
    backup: bool = True,
    on_progress: ProgressReporter | None = None,
) -> dict[str, str | bool]:
    pid = validate_plugin_id(plugin_id)
    explicit_version = (version or "").strip() or None
    raw_ref = (ref or "main").strip() or "main"
    if explicit_version and raw_ref == "main":
        raw_ref = f"v{explicit_version}"
    branch = validate_git_ref(raw_ref)
    dest = plugin_install_path(pid)
    _report(on_progress, 5, "准备更新…")
    if not local_plugin_installed(pid):
        raise CommunityPluginInstallError(f"local/plugins/{pid} 未安装，无法更新")
    from pallas.console.webui.plugin_version_backup import (
        PluginBackupError,
        create_plugin_backup,
        restore_plugin_backup,
    )
    from pallas.console.webui.plugin_version_control import (
        PluginVersionError,
        ensure_community_version_compatible,
        get_version_lock,
        recommended_community_version,
        set_version_lock,
    )

    user_version = explicit_version
    target_version = explicit_version
    if user_version is None:
        locked = get_version_lock("community", pid)
        if locked:
            raise CommunityPluginInstallError(
                f"插件 {pid} 已锁定版本 {locked.get('version')}，请先解除锁定或明确选择目标版本",
                status_code=409,
            )
    code, remote_url, err = await run_git_command(
        INSTALL_TIMEOUT_S,
        "remote",
        "get-url",
        "origin",
        cwd=str(dest),
    )
    if code != 0 or not remote_url:
        raise CommunityPluginInstallError(
            f"无法读取 git origin：{tail_output(err or '无 remote')}",
            status_code=502,
        )
    compatibility_warning = ""
    if user_version:
        try:
            compatibility_warning = await ensure_community_version_compatible(
                pid,
                remote_url,
                user_version,
                ref=branch,
                allow_incompatible=allow_incompatible,
            )
        except PluginVersionError as exc:
            raise CommunityPluginInstallError(exc.detail, status_code=exc.status_code) from exc
    else:
        recommended = None
        try:
            recommended, _repo = await recommended_community_version(pid, remote_url)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Community plugin recommended version check failed for [{}]: [{}]", pid, exc)
        if recommended:
            target_version = str(recommended.get("version") or "").strip() or None
            branch = validate_git_ref(str(recommended.get("tag") or f"v{target_version}"))
            compatibility = recommended.get("compatibility")
            if compatibility == "unknown":
                compatibility_warning = f"版本 {target_version} 未声明最低 Pallas-Bot 版本，兼容性未验证。"
        else:
            compatibility_warning = await ensure_community_plugin_compatible(pid) or ""
    logger.info("Community plugin [{}] is being updated to ref [{}]", pid, branch)
    canonical = canonical_github_https_url(remote_url)
    # origin 可能是镜像 URL（WebUI 镜像切换改写），git insteadOf 无法把它还原；
    # 统一 canonical 化后逐镜像生成显式 fetch URL，保证 failover 对任意形态 origin 都生效。
    if canonical is None:
        base_mirror = mirror_by_id("github") or BUILTIN_MIRRORS[0]
        mirrors = [base_mirror]
    else:
        mirrors = list(iter_mirrors_for_failover("community"))
    last_detail = ""
    update_ok = False
    out = ""
    backup_meta: dict[str, object] | None = None
    try:
        for mirror in mirrors:
            fetch_url = rewrite_github_url(canonical or remote_url, mirror)
            _report(on_progress, 25, "git fetch…")
            code, out, err = await run_git_command(
                INSTALL_TIMEOUT_S,
                "fetch",
                fetch_url,
                branch,
                cwd=str(dest),
            )
            if code != 0:
                last_detail = err or out or "(无输出)"
                continue
            if backup and backup_meta is None:
                _report(on_progress, 45, "备份当前版本…")
                try:
                    backup_meta = await asyncio.to_thread(create_plugin_backup, pid, dest)
                except PluginBackupError as exc:
                    raise CommunityPluginInstallError(exc.detail, status_code=exc.status_code) from exc
            _report(on_progress, 55, "同步到所选版本…")
            code, out, err = await run_git_command(
                INSTALL_TIMEOUT_S,
                "reset",
                "--hard",
                "FETCH_HEAD",
                cwd=str(dest),
            )
            if code != 0:
                last_detail = err or out or "(无输出)"
                continue
            update_ok = True
            break
        if not update_ok:
            raise CommunityPluginInstallError(
                f"git fetch 失败：{tail_output(last_detail)}",
                status_code=502,
            )
        _report(on_progress, 85, "校验插件包…")
        meta = _read_install_meta(pid)
        if meta and meta.get("layout") == "subdir":
            code, clean_out, clean_err = await run_git_command(
                INSTALL_TIMEOUT_S,
                "clean",
                "-fdx",
                cwd=str(dest),
            )
            if code != 0:
                raise CommunityPluginInstallError(
                    f"更新后清理旧插件包失败：{tail_output(clean_err or clean_out or '无输出')}",
                    status_code=502,
                )
        _clear_install_meta(pid)
        package = find_plugin_package(dest)
        if package is None:
            raise CommunityPluginInstallError(
                "未找到唯一且安全的插件包，请检查 __init__.py 和 pyproject.toml 声明（不是有效 NoneBot 插件包）",
                status_code=502,
            )
        if package != dest:
            package_meta = {
                "layout": "subdir",
                "subdir": package.relative_to(dest.resolve()).as_posix(),
                "plugin_id": pid,
            }
            _promote_subdir_plugin(dest, package)
            _write_install_meta(pid, package_meta)
        _report(on_progress, 90, "安装依赖…")
        installed_deps, still_missing, deps_error = await install_missing_dependencies(dest, on_progress=on_progress)
        if still_missing:
            raise CommunityPluginInstallError(
                f"依赖安装失败：{deps_error}。请手动执行：uv pip install {' '.join(still_missing)}",
                status_code=502,
            )
    except Exception as exc:  # noqa: BLE001
        if backup_meta is not None:
            try:
                await asyncio.to_thread(restore_plugin_backup, pid, str(backup_meta["backup_id"]))
            except Exception as restore_exc:  # noqa: BLE001
                logger.error("恢复社区插件 [{}] 备份失败：[{}]", pid, restore_exc)
                detail = exc.detail if isinstance(exc, CommunityPluginInstallError) else str(exc)
                raise CommunityPluginInstallError(
                    f"更新失败（{detail}），且恢复备份失败：{restore_exc}",
                    status_code=502,
                ) from exc
            detail = exc.detail if isinstance(exc, CommunityPluginInstallError) else str(exc)
            raise CommunityPluginInstallError(
                f"更新失败，已恢复到更新前版本：{detail}",
                status_code=exc.status_code if isinstance(exc, CommunityPluginInstallError) else 502,
            ) from exc
        raise
    _report(on_progress, 94, "依赖安装完成")
    dirs_ready = extra_plugin_dirs_ready()
    msg = f"已更新 local/plugins/{pid}/。"
    if target_version:
        msg = f"已将 local/plugins/{pid}/ 切换到 {target_version}。"
    if compatibility_warning:
        msg += f" {compatibility_warning}。"
    if backup_meta is not None:
        msg += " 更新前备份已保留。"
    if not dirs_ready:
        msg += ' 请在 config/pallas.toml 的 [bootstrap].extra_plugin_dirs 加入 "local/plugins"。'
    if (version or "").strip():
        set_version_lock("community", pid, target_version or "", ref=branch, lock=lock_version)
    _report(on_progress, 95, "更新完成")
    return {
        "plugin_id": pid,
        "local_path": f"{COMMUNITY_PLUGINS_DIR}/{pid}/",
        "installed": True,
        "needs_restart": True,
        "extra_plugin_dirs_ready": dirs_ready,
        "restart_available": bot_lifecycle_available(),
        "deps_installed": installed_deps,
        "deps_missing": still_missing,
        "version": target_version,
        "ref": branch,
        "backup_id": str(backup_meta["backup_id"]) if backup_meta else None,
        "message": msg,
        "stdout_tail": tail_output(out),
    }


@plugin_mutation(CommunityPluginInstallError)
async def uninstall_community_plugin(
    plugin_id: str,
    *,
    on_progress: ProgressReporter | None = None,
) -> dict[str, str | bool]:
    pid = validate_plugin_id(plugin_id)
    dest = plugin_install_path(pid)
    _report(on_progress, 5, "准备删除…")
    if not dest.is_dir():
        _report(on_progress, 100, "无需删除")
        return {
            "plugin_id": pid,
            "installed": False,
            "needs_restart": True,
            "already_removed": True,
            "message": f"local/plugins/{pid} 不存在，无需卸载。",
        }
    logger.info("Community plugin [{}] is being uninstalled", pid)
    _report(on_progress, 40, f"删除 local/plugins/{pid}/…")
    try:
        shutil.rmtree(dest)
    except OSError as e:
        raise CommunityPluginInstallError(f"删除目录失败：{e}", status_code=502) from e
    _clear_install_meta(pid)
    _report(on_progress, 95, "删除完成")
    return {
        "plugin_id": pid,
        "installed": False,
        "needs_restart": True,
        "already_removed": False,
        "message": f"已删除 local/plugins/{pid}/，请重启 Bot 后生效。",
    }

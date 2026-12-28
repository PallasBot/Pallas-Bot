"""WebUI 官方插件安装与卸载。"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
from typing import TYPE_CHECKING

from nonebot import logger
from packaging.version import InvalidVersion, Version

from pallas.console.cli.source_update import plugin_mutation
from pallas.console.webui.plugin_version_control import (
    PluginVersionError,
    compatibility_for_min,
    fetch_official_release_info,
    get_official_versions,
    get_version_lock,
    parse_min_pallas_version,
    set_version_lock,
)
from pallas.core.foundation.paths import PROJECT_ROOT
from pallas.core.platform.bot_runtime.plugin_matrix import (
    EXTRA_PACKAGE_MODULES,
    OFFICIAL_EXTENSION_REPOS,
    pip_module_installed,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    ProgressReporter = Callable[[int, str], None]

INSTALL_TIMEOUT_S = 600.0
UNINSTALL_TIMEOUT_S = 120.0


def _report(on_progress: ProgressReporter | None, percent: int, message: str) -> None:
    if on_progress is not None:
        on_progress(percent, message)


class ExtensionInstallError(Exception):
    def __init__(self, detail: str, *, status_code: int = 400) -> None:
        self.detail = detail
        self.status_code = status_code
        super().__init__(detail)


def official_extension_packages() -> frozenset[str]:
    return frozenset(OFFICIAL_EXTENSION_REPOS.keys())


def pip_package_installed(package: str) -> bool:
    for mod in EXTRA_PACKAGE_MODULES.get((package or "").strip(), ()):
        if pip_module_installed(mod):
            return True
    return False


def webui_extension_install_enabled() -> bool:
    return (PROJECT_ROOT / "pyproject.toml").is_file() and shutil.which("uv") is not None


def resolve_official_extension_package(package: str) -> str:
    name = (package or "").strip()
    if not name:
        raise ExtensionInstallError("缺少 package")
    if name not in official_extension_packages():
        raise ExtensionInstallError(f"非官方插件包：{name}")
    return name


@plugin_mutation(ExtensionInstallError)
async def run_uv_command(timeout_s: float, *args: str) -> tuple[int, str, str]:
    if shutil.which("uv") is None:
        raise ExtensionInstallError(
            "未找到 uv 命令。请在部署环境安装 uv，或在本体目录手动执行安装命令。",
            status_code=503,
        )
    if not (PROJECT_ROOT / "pyproject.toml").is_file():
        raise ExtensionInstallError(
            "当前运行目录无 pyproject.toml（例如仅含镜像内文件）。请使用 docker 构建参数安装扩展，"
            "或将插件放入 local/plugins/。",
            status_code=400,
        )
    env = {**os.environ}
    if env.get("PALLAS_SOURCE_SUPERVISOR") and len(args) >= 2 and args[0] == "pip":
        args = (*args[:2], "--python", sys.executable, *args[2:])
    proc = await asyncio.create_subprocess_exec(
        "uv",
        *args,
        cwd=str(PROJECT_ROOT),
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
    except asyncio.TimeoutError:  # noqa: UP041
        proc.kill()
        await proc.wait()
        raise ExtensionInstallError("uv 命令超时，请检查网络后在命令行重试", status_code=504) from None
    out = out_b.decode(errors="replace").strip() if out_b else ""
    err = err_b.decode(errors="replace").strip() if err_b else ""
    return int(proc.returncode or 0), out, err


def tail_output(text: str, *, limit: int = 2000) -> str:
    t = (text or "").strip()
    if len(t) <= limit:
        return t
    return t[-limit:]


async def checked_requirement(
    pkg: str,
    *,
    version: str | None = None,
    allow_incompatible: bool = False,
) -> tuple[str, str, str]:
    from pallas import __version__

    if version:
        info = await fetch_official_release_info(pkg, version)
        if not info:
            raise ExtensionInstallError(f"无法获取 {pkg} {version} 的 PyPI 版本信息", status_code=404)
        target_version = str(info.get("version") or version).strip()
        minimum = parse_min_pallas_version(info.get("keywords"))
    else:
        info = await fetch_official_release_info(pkg)
        target_version = str((info or {}).get("version") or "").strip()
        if not target_version:
            raise ExtensionInstallError(f"无法获取 {pkg} 的 PyPI 版本信息，请稍后重试", status_code=502)
        minimum = parse_min_pallas_version((info or {}).get("keywords"))
        compatibility = compatibility_for_min(minimum)
        if compatibility == "invalid":
            raise ExtensionInstallError(f"{pkg}=={target_version} 的最低 Pallas-Bot 版本声明无效：{minimum}")
        if compatibility == "incompatible":
            try:
                payload = await get_official_versions(pkg, refresh=True)
            except PluginVersionError as exc:
                raise ExtensionInstallError(exc.detail, status_code=exc.status_code) from exc
            recommended = next((item for item in payload["versions"] if item["recommended"]), None)
            if recommended is None:
                raise ExtensionInstallError(
                    f"{pkg} 没有适用于当前 Pallas-Bot {__version__} 的兼容版本",
                    status_code=409,
                )
            target_version = str(recommended["version"])
            minimum = recommended.get("min_pallas_version")
    requirement = f"{pkg}=={target_version}"
    compatibility = compatibility_for_min(minimum)
    if compatibility == "invalid":
        raise ExtensionInstallError(f"{requirement} 的最低 Pallas-Bot 版本声明无效：{minimum}")
    if compatibility == "incompatible" and not allow_incompatible:
        raise ExtensionInstallError(
            f"{requirement} 需要 Pallas-Bot >= {minimum}，当前版本为 {__version__}",
        )
    if compatibility == "unknown":
        warning = "该版本未声明最低 Pallas-Bot 版本，兼容性未验证。"
        logger.warning("安装前检查 [{}]：{}", requirement, warning)
        return requirement, warning, target_version
    if compatibility == "incompatible":
        return requirement, f"已忽略 {requirement} 的兼容性限制。", target_version
    return requirement, "", target_version


@plugin_mutation(ExtensionInstallError)
async def install_official_extension(
    package: str,
    *,
    version: str | None = None,
    allow_incompatible: bool = False,
    lock_version: bool = False,
    on_progress: ProgressReporter | None = None,
) -> dict[str, str | bool]:
    pkg = resolve_official_extension_package(package)
    _report(on_progress, 5, "准备安装…")
    if pip_package_installed(pkg):
        _report(on_progress, 100, "扩展包已在当前环境中")
        return {
            "package": pkg,
            "pip_installed": True,
            "needs_restart": True,
            "already_installed": True,
            "message": "扩展包已在当前环境中。",
        }
    requested_version = (version or "").strip() or None
    explicit_version = requested_version
    if explicit_version is None:
        locked = get_version_lock("official", pkg)
        if locked:
            explicit_version = str(locked.get("version") or "").strip() or None
    requirement, warning, target_version = await checked_requirement(
        pkg,
        version=explicit_version,
        allow_incompatible=allow_incompatible,
    )
    logger.info("[WebUI] 安装官方插件，package [{}]", pkg)
    _report(on_progress, 20, "执行 uv pip install…")
    code, out, err = await run_uv_command(
        INSTALL_TIMEOUT_S,
        "pip",
        "install",
        "--upgrade-package",
        pkg,
        requirement,
    )
    if code != 0:
        detail = err or out or "(无输出)"
        raise ExtensionInstallError(f"uv pip install 失败：{tail_output(detail)}", status_code=502)
    _report(on_progress, 85, "校验扩展模块…")
    if not pip_package_installed(pkg):
        raise ExtensionInstallError(
            "uv pip install 已完成但未检测到扩展模块，请查看日志或手动执行安装命令。",
            status_code=502,
        )
    _report(on_progress, 95, "安装完成")
    if requested_version is not None:
        set_version_lock("official", pkg, target_version, lock=lock_version)
    logger.info("[WebUI] 官方插件安装完成，package [{}]", pkg)
    return {
        "package": pkg,
        "pip_installed": True,
        "needs_restart": True,
        "already_installed": False,
        "version": target_version,
        "message": "安装完成。" + warning,
        "stdout_tail": tail_output(out),
    }


@plugin_mutation(ExtensionInstallError)
async def update_official_extension(
    package: str,
    *,
    version: str | None = None,
    allow_incompatible: bool = False,
    lock_version: bool = False,
    on_progress: ProgressReporter | None = None,
) -> dict[str, str | bool]:
    pkg = resolve_official_extension_package(package)
    _report(on_progress, 5, "准备更新…")
    if not pip_package_installed(pkg):
        raise ExtensionInstallError("扩展未安装，请先安装后再更新")
    explicit_version = (version or "").strip() or None
    if explicit_version is None:
        locked = get_version_lock("official", pkg)
        if locked:
            raise ExtensionInstallError(
                f"{pkg} 已锁定版本 {locked.get('version')}，请先解除锁定或明确选择目标版本",
                status_code=409,
            )
    requirement, warning, target_version = await checked_requirement(
        pkg,
        version=explicit_version,
        allow_incompatible=allow_incompatible,
    )
    logger.info("[WebUI] 更新官方插件，package [{}]", pkg)
    _report(on_progress, 20, "执行 uv pip install --upgrade…")
    code, out, err = await run_uv_command(
        INSTALL_TIMEOUT_S,
        "pip",
        "install",
        "--upgrade-package",
        pkg,
        "--reinstall-package",
        pkg,
        requirement,
    )
    if code != 0:
        detail = err or out or "(无输出)"
        raise ExtensionInstallError(f"uv pip install 失败：{tail_output(detail)}", status_code=502)
    _report(on_progress, 85, "校验扩展模块…")
    if not pip_package_installed(pkg):
        raise ExtensionInstallError(
            "uv pip install 已完成但未检测到扩展模块，请查看日志或手动执行安装命令。",
            status_code=502,
        )
    from pallas.console.webui.plugin_update_snapshot import installed_package_version

    installed_version = installed_package_version(pkg)
    try:
        verified = installed_version is not None and Version(installed_version) == Version(target_version)
    except InvalidVersion:
        verified = installed_version == target_version
    if not verified:
        raise ExtensionInstallError(
            f"更新命令已完成，但当前环境未确认安装 {target_version}（检测到 {installed_version or '未知'}）",
            status_code=502,
        )
    _report(on_progress, 95, "更新完成")
    if explicit_version is not None:
        set_version_lock("official", pkg, target_version, lock=lock_version)
    logger.info("[WebUI] 官方插件更新完成，package [{}]", pkg)
    return {
        "package": pkg,
        "pip_installed": True,
        "needs_restart": True,
        "version": installed_version,
        "message": "更新完成。" + warning,
        "stdout_tail": tail_output(out),
    }


@plugin_mutation(ExtensionInstallError)
async def uninstall_official_extension(
    package: str,
    *,
    on_progress: ProgressReporter | None = None,
) -> dict[str, str | bool]:
    pkg = (package or "").strip()
    if not pkg:
        raise ExtensionInstallError("缺少 package")
    if pkg not in EXTRA_PACKAGE_MODULES:
        raise ExtensionInstallError(f"非官方插件包：{pkg}")
    _report(on_progress, 5, "准备卸载…")
    if not pip_package_installed(pkg):
        _report(on_progress, 100, "无需卸载")
        return {
            "package": pkg,
            "pip_installed": False,
            "needs_restart": True,
            "already_removed": True,
            "message": "扩展包未通过 pip 安装，无需卸载。",
        }
    logger.info("[WebUI] 卸载官方插件，package [{}]", pkg)
    _report(on_progress, 25, "执行 uv pip uninstall…")
    code, out, err = await run_uv_command(
        UNINSTALL_TIMEOUT_S,
        "pip",
        "uninstall",
        pkg,
    )
    if code != 0:
        detail = err or out or "(无输出)"
        raise ExtensionInstallError(f"uv pip uninstall 失败：{tail_output(detail)}", status_code=502)
    _report(on_progress, 95, "卸载完成")
    logger.info("[WebUI] 官方插件卸载完成，package [{}]", pkg)
    return {
        "package": pkg,
        "pip_installed": False,
        "needs_restart": True,
        "already_removed": False,
        "message": "已卸载 pip 包。",
        "stdout_tail": tail_output(out),
    }

"""社区插件 pyproject 依赖安装（解析/比对复用 core 层纯函数）。"""

from __future__ import annotations

import asyncio
from pathlib import Path  # noqa: TC003
from typing import TYPE_CHECKING

from packaging.requirements import Requirement

from pallas.console.cli.source_update import plugin_mutation
from pallas.console.webui.extension_install import ExtensionInstallError, run_uv_command, tail_output
from pallas.core.platform.bot_runtime.plugin_deps import (
    missing_dependencies,
    parse_plugin_dependencies,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    ProgressReporter = Callable[[int, str], None]

INSTALL_TIMEOUT_S = 600.0
_repair_lock = asyncio.Lock()

__all__ = ["parse_plugin_dependencies", "missing_dependencies", "install_missing_dependencies"]


@plugin_mutation(ExtensionInstallError)
async def repair_dependencies(plugin_id: str, confirmed: list[str]) -> None:
    from pallas.console.webui.community_plugin_install import local_plugin_installed, plugin_install_path

    async with _repair_lock:
        dest = plugin_install_path(plugin_id)
        if dest.is_symlink() or (dest / "pyproject.toml").is_symlink() or not local_plugin_installed(plugin_id):
            raise ExtensionInstallError("未找到可修复的本地社区插件。")
        requirements = parse_plugin_dependencies(dest)
        missing = missing_dependencies(requirements)
        if not missing or missing != confirmed:
            raise ExtensionInstallError("依赖列表已变化，请刷新后重新确认。", status_code=409)
        if any(Requirement(item).url for item in missing):
            raise ExtensionInstallError("依赖含外部链接，请先由维护者核实来源。")
        code, _, _ = await run_uv_command(INSTALL_TIMEOUT_S, "pip", "install", *missing)
        if code or missing_dependencies(requirements):
            raise ExtensionInstallError("依赖未补齐，请检查软件源、网络与版本冲突后重试。", status_code=502)


async def install_missing_dependencies(
    dest: Path,
    *,
    on_progress: ProgressReporter | None = None,
) -> tuple[list[str], list[str], str]:
    """解析并安装缺失依赖。

    返回 (已安装列表, 仍缺失列表, 错误详情)。仍缺失非空时错误详情为失败原因。
    """
    requirements = parse_plugin_dependencies(dest)
    missing = missing_dependencies(requirements)
    if not missing:
        return [], [], ""
    if on_progress is not None:
        on_progress(88, "执行 uv pip install…")
    code, out, err = await run_uv_command(INSTALL_TIMEOUT_S, "pip", "install", *missing)
    if code != 0:
        return [], missing, tail_output(err or out or "(无输出)")
    return missing, [], ""

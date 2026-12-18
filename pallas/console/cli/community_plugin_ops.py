"""社区插件安装与可选重启。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pallas.console.cli.community_plugin_activation import (
    append_community_activation_note,
    append_community_activation_result,
    should_append_community_activation_note,
)
from pallas.console.webui.community_plugin_install import (
    CommunityPluginInstallError,
    install_community_plugin,
    uninstall_community_plugin,
    update_community_plugin,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    ProgressReporter = Callable[[int, str], None]


async def install_community_plugin_with_options(
    plugin_id: str,
    *,
    repository_url: str,
    ref: str = "main",
    version: str | None = None,
    allow_incompatible: bool = False,
    lock_version: bool = False,
    restart: bool = False,
    on_progress: ProgressReporter | None = None,
) -> dict[str, str | bool]:
    result = await install_community_plugin(
        plugin_id,
        repository_url=repository_url,
        ref=ref,
        version=version,
        allow_incompatible=allow_incompatible,
        lock_version=lock_version,
        on_progress=on_progress,
    )
    result = append_community_activation_result(dict(result), action="install", restart=restart)
    if should_append_community_activation_note(result, restart=restart):
        result["message"] = append_community_activation_note(
            str(result.get("message") or ""),
            result,
            action="install",
        )
    return result


async def update_community_plugin_with_options(
    plugin_id: str,
    *,
    ref: str = "main",
    version: str | None = None,
    allow_incompatible: bool = False,
    lock_version: bool = False,
    backup: bool = True,
    restart: bool = False,
    on_progress: ProgressReporter | None = None,
) -> dict[str, str | bool]:
    result = await update_community_plugin(
        plugin_id,
        ref=ref,
        version=version,
        allow_incompatible=allow_incompatible,
        lock_version=lock_version,
        backup=backup,
        on_progress=on_progress,
    )
    result = append_community_activation_result(dict(result), action="update", restart=restart)
    if should_append_community_activation_note(result, restart=restart):
        result["message"] = append_community_activation_note(
            str(result.get("message") or ""),
            result,
            action="update",
        )
    return result


async def uninstall_community_plugin_with_options(
    plugin_id: str,
    *,
    restart: bool = False,
    on_progress: ProgressReporter | None = None,
) -> dict[str, str | bool]:
    result = await uninstall_community_plugin(plugin_id, on_progress=on_progress)
    result = append_community_activation_result(dict(result), action="uninstall", restart=restart)
    if should_append_community_activation_note(result, restart=restart):
        result["message"] = append_community_activation_note(
            str(result.get("message") or ""),
            result,
            action="uninstall",
        )
    return result


__all__ = [
    "CommunityPluginInstallError",
    "install_community_plugin_with_options",
    "uninstall_community_plugin_with_options",
    "update_community_plugin_with_options",
]

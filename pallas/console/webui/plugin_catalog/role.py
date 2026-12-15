"""插件目录的统一运行时展示判定。"""

from __future__ import annotations


def package_load_role(package: str) -> str:
    if package.startswith("_"):
        return "internal"
    return "both"


def resolve_catalog_process_role() -> str:
    """当前响应插件目录的 NoneBot 进程角色。"""
    return "unified"


def expected_loaded_in_catalog_process(load_role: str, catalog_role: str) -> bool:
    """该插件是否应在 catalog_process_role 对应进程中加载。"""
    role = (load_role or "").strip()
    return catalog_role == "unified" and role in ("both", "infra")


def should_show_in_plugin_catalog(package: str) -> bool:
    """隐藏不支持当前统一运行时的专用插件。"""
    from pallas.core.platform.bot_runtime.roles import unified_catalog_hidden_plugin_names

    return package not in unified_catalog_hidden_plugin_names()

from __future__ import annotations

import inspect
import sys

import nonebot
import pytest

from pallas.core.foundation.paths import PROJECT_ROOT
from pallas.core.platform.bot_runtime import plugin_loader
from pallas.core.platform.bot_runtime.plugin_loader import (
    _discover_plugin_modules,
    _short_name,
    load_plugins_for_role,
)
from pallas.core.platform.bot_runtime.plugin_matrix import BUNDLED_PLAY_PLUGIN_NAMES, CORE_PLUGIN_NAMES
from pallas.core.platform.bot_runtime.roles import UNIFIED_SKIP_PLUGIN_NAMES
from pallas.core.platform.shard.registry.config import get_shard_registry_settings

_PACKAGES = PROJECT_ROOT / "packages"


@pytest.fixture(autouse=True)
def clear_shard_settings_cache():
    get_shard_registry_settings.cache_clear()
    yield
    get_shard_registry_settings.cache_clear()


def test_unified_skip_plugin_names():
    assert UNIFIED_SKIP_PLUGIN_NAMES == frozenset({
        "relogin_forward",
        "maa_hub",
    })


def test_discover_plugin_modules_excludes_underscore_packages():
    names = {_short_name(m) for m in _discover_plugin_modules(load_bundled_extra=True)}
    assert "ingress_gate" not in names
    # 4.0 slim：核心插件在 packages/；分片/扩展插件已外置，仅在目录存在时断言
    for core in ("repeater", "help", "pb_core"):
        assert core in names
    if (_PACKAGES / "relogin_forward").is_dir():
        assert "relogin_forward" in names
    if (_PACKAGES / "maa_hub").is_dir():
        assert "maa_hub" in names


def test_discover_plugin_modules_slim_skips_extra():
    names = {_short_name(m) for m in _discover_plugin_modules(load_bundled_extra=False)}
    assert "repeater" in names
    assert "help" in names
    assert "duel" not in names
    assert "draw" not in names
    assert "maa" not in names
    assert "pb_protocol" not in names


def test_discover_plugin_modules_auto_respects_pip_extra(monkeypatch):
    monkeypatch.setattr(
        "pallas.core.platform.bot_runtime.plugin_matrix.pip_extra_installed_for_plugin",
        lambda _name: False,
    )
    names = {_short_name(m) for m in _discover_plugin_modules(load_bundled_extra="auto")}
    # duel 仅当仍以 packages/duel 捆绑时才会出现
    if (_PACKAGES / "duel").is_dir():
        assert "duel" in names
    else:
        assert "duel" not in names
    assert "draw" not in names


def test_discover_plugin_modules_auto_skips_extra_when_pip_installed(monkeypatch):
    monkeypatch.setattr(
        "pallas.core.platform.bot_runtime.plugin_matrix.pip_extra_installed_for_plugin",
        lambda name: name == "duel",
    )
    names = {_short_name(m) for m in _discover_plugin_modules(load_bundled_extra="auto")}
    assert "duel" not in names


def test_unified_role_loads_core_and_skips_shard_only(
    monkeypatch: pytest.MonkeyPatch,
    isolated_nonebot_plugin_state,
):
    monkeypatch.delenv("PALLAS_SHARD_ENABLED", raising=False)
    monkeypatch.delenv("PALLAS_BOT_ROLE", raising=False)
    monkeypatch.setenv("PALLAS_LOAD_BUNDLED_EXTRA", "1")
    get_shard_registry_settings.cache_clear()

    nonebot.init()
    load_plugins_for_role()

    loaded = {p.name for p in nonebot.get_loaded_plugins()}
    assert "relogin_forward" not in loaded
    assert "maa_hub" not in loaded
    for name in CORE_PLUGIN_NAMES | BUNDLED_PLAY_PLUGIN_NAMES:
        if (_PACKAGES / name).is_dir():
            assert name in loaded
    assert "ingress_gate" not in loaded


def test_plugin_loader_has_no_role_specific_dispatch() -> None:
    source = inspect.getsource(load_plugins_for_role)
    assert "is_unified_role" not in source
    assert "is_hub_role" not in source
    assert 'role_label="hub"' not in source
    assert 'role_label="worker"' not in source


def test_plugin_loader_loads_kernel_and_external_plugins_without_packages_dir(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    from pallas.core.platform.bot_runtime import kernel_runtime

    calls: list[tuple[str, object]] = []
    monkeypatch.setattr(plugin_loader, "_PLUGINS_ROOT", tmp_path / "missing-packages")
    monkeypatch.setattr(plugin_loader, "reset_startup_plugin_load_diagnostics", lambda: None)
    monkeypatch.setattr(plugin_loader, "load_apscheduler_plugin_first", lambda **_: 1)
    monkeypatch.setattr(
        kernel_runtime,
        "register_kernel_runtime",
        lambda: calls.append(("kernel", None)),
    )
    monkeypatch.setattr(plugin_loader, "resolve_extra_plugin_dirs", lambda: ["local/plugins", "external"])
    monkeypatch.setattr(
        plugin_loader,
        "load_extra_plugin_dirs_by_source",
        lambda dirs, **_: calls.append(("dirs", dirs)) or (1, 1, 0),
    )
    monkeypatch.setattr(
        plugin_loader,
        "load_pyproject_extra_plugins",
        lambda **_: calls.append(("pyproject", None)) or (0, 0, 0, 0),
    )
    monkeypatch.setattr(plugin_loader, "merge_startup_skip_plugins", lambda names: names)
    monkeypatch.setattr(plugin_loader, "_discover_plugin_modules", list)
    monkeypatch.setattr(plugin_loader, "installed_extra_plugin_modules", list)
    monkeypatch.setattr(plugin_loader, "load_required_dependency_plugin", lambda **_: None)
    monkeypatch.setattr(plugin_loader, "discover_installed_nonebot_plugin_modules", list)
    monkeypatch.setattr(plugin_loader, "_load_discovered_plugin_modules", lambda **_: 0)
    monkeypatch.setattr(plugin_loader, "startup_plugin_skip_source_fact", lambda: "")
    monkeypatch.setattr(plugin_loader, "register_startup_fact", lambda *_: None)
    monkeypatch.setattr(plugin_loader, "register_startup_plugin_load_diagnostics", lambda: None)
    monkeypatch.setattr(
        plugin_loader.nonebot,
        "load_from_toml",
        lambda *_: pytest.fail("must not fall back to NoneBot's incomplete loader"),
    )

    load_plugins_for_role()

    assert ("kernel", None) in calls
    assert ("dirs", ["local/plugins", "external"]) in calls
    assert ("pyproject", None) in calls


def test_unified_role_slim_skips_bundled_extra(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("PALLAS_LOAD_BUNDLED_EXTRA", raising=False)
    names = {_short_name(m) for m in _discover_plugin_modules(load_bundled_extra=False)}
    assert "repeater" in names
    assert "duel" not in names
    assert "draw" not in names


def test_register_kernel_runtime_does_not_preimport_repeater_plugin(
    monkeypatch: pytest.MonkeyPatch,
    isolated_nonebot_plugin_state,
):
    from pallas.core.platform.ai_callback import http as callback_http
    from pallas.core.platform.bot_runtime import kernel_runtime

    monkeypatch.setenv("PALLAS_SHARD_ENABLED", "true")
    monkeypatch.setenv("PALLAS_BOT_ROLE", "worker")
    get_shard_registry_settings.cache_clear()

    kernel_runtime._KERNEL_REGISTERED = False
    callback_http._http_registered = False
    for name in list(sys.modules):
        if name == "packages.repeater" or name.startswith("packages.repeater."):
            sys.modules.pop(name, None)

    nonebot.init()
    kernel_runtime.register_kernel_runtime()

    assert "packages.repeater" not in sys.modules


def test_register_kernel_runtime_does_not_preimport_pb_webui_plugin(
    monkeypatch: pytest.MonkeyPatch,
    isolated_nonebot_plugin_state,
):
    from pallas.core.platform.ai_callback import http as callback_http
    from pallas.core.platform.bot_runtime import kernel_runtime

    monkeypatch.setenv("PALLAS_SHARD_ENABLED", "true")
    monkeypatch.setenv("PALLAS_BOT_ROLE", "hub")
    get_shard_registry_settings.cache_clear()

    kernel_runtime._KERNEL_REGISTERED = False
    callback_http._http_registered = False
    for name in list(sys.modules):
        if name == "packages.pb_webui" or name.startswith("packages.pb_webui."):
            sys.modules.pop(name, None)

    nonebot.init()
    kernel_runtime.register_kernel_runtime()

    assert "packages.pb_webui" not in sys.modules

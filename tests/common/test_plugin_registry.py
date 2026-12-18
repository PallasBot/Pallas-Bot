import asyncio
from unittest.mock import AsyncMock

import pytest

from pallas.console.webui import extension_install as ext
from pallas.console.webui.plugin_registry import (
    build_official_extension_rows,
    official_extension_for_plugin,
)
from pallas.core.platform.bot_runtime.plugin_matrix import uv_extra_for_plugin


def test_official_plugin_compatibility(monkeypatch):
    pkg = "pallas-plugin-duel"
    info = {"version": "4.0.31", "keywords": "game,min_pallas_version=4.5.0"}
    monkeypatch.setattr(ext, "release_info", AsyncMock(return_value=info))
    uv = AsyncMock(return_value=(0, "", ""))
    monkeypatch.setattr(ext, "run_uv_command", uv)
    monkeypatch.setattr(ext, "pip_package_installed", lambda _: bool(uv.await_count))
    monkeypatch.setattr("pallas.__version__", "4.4.9")
    with pytest.raises(ext.ExtensionInstallError, match="4.5.0"):
        asyncio.run(ext.install_official_extension(pkg))
    uv.assert_not_awaited()
    monkeypatch.setattr("pallas.__version__", "4.5.0")
    asyncio.run(ext.install_official_extension(pkg))
    assert uv.await_args.args[-1] == f"{pkg}==4.0.31"
    info["keywords"] = "min_pallas_version=invalid"
    with pytest.raises(ext.ExtensionInstallError, match="无效"):
        asyncio.run(ext.update_official_extension(pkg))
    uv.assert_awaited_once()
    info["keywords"] = None
    assert "未声明" in asyncio.run(ext.update_official_extension(pkg))["message"]


def test_build_official_extension_rows_excludes_core_social_party():
    rows = build_official_extension_rows()
    packages = {r["package"] for r in rows}
    assert "pallas-plugin-party" not in packages
    assert "pallas-plugin-social" not in packages
    assert official_extension_for_plugin("roulette") is None
    assert official_extension_for_plugin("greeting") is None
    assert official_extension_for_plugin("take_name") is None
    assert official_extension_for_plugin("llm_chat") is None


def test_protocol_extension_is_hidden_from_public_rows_but_keeps_module_mapping():
    from pallas.core.platform.bot_runtime.plugin_matrix import (
        EXTRA_PACKAGE_MODULES,
        EXTRA_PLUGIN_PACKAGES,
    )

    rows = build_official_extension_rows()
    assert "pallas-plugin-protocol" not in {row["package"] for row in rows}
    assert official_extension_for_plugin("pb_protocol") is None
    assert EXTRA_PLUGIN_PACKAGES["pb_protocol"] == "pallas-plugin-protocol"
    assert EXTRA_PLUGIN_PACKAGES["relogin_bot"] == "pallas-plugin-protocol"
    assert EXTRA_PLUGIN_PACKAGES["relogin_forward"] == "pallas-plugin-protocol"
    assert EXTRA_PACKAGE_MODULES["pallas-plugin-protocol"] == (
        "pallas_plugin_protocol",
        "pallas_plugin_relogin_bot",
        "pallas_plugin_relogin_forward",
    )


def test_build_official_extension_rows_marks_bundled_duel():
    assert uv_extra_for_plugin("duel") == "plugins-duel"
    rows = build_official_extension_rows()
    duel = next(r for r in rows if r["package"] == "pallas-plugin-duel")
    assert isinstance(duel["bundled_plugin_ids"], list)
    assert duel["status"] in ("bundled", "bundled_active", "installed", "pip_installed", "external")
    assert isinstance(duel["installed"], bool)
    assert duel["repository_url"] == "https://github.com/PallasBot/Plugin-Duel"
    assert duel["install_cli"] == "uv run pallas ext install pallas-plugin-duel"
    assert duel["activation_policy"] == "full-restart"


def test_build_official_extension_rows_include_visuals():
    rows = build_official_extension_rows()
    duel = next(r for r in rows if r["package"] == "pallas-plugin-duel")
    assert duel["icon"]
    assert "duel" in duel["icon"].lower() or "brand-avatar" in duel["icon"]
    assert duel["cover"]
    assert "duel" in duel["cover"].lower() or "brand-avatar" in duel["cover"]
    assert duel["description"] == "想在群里看牛牛打一场泰拉风味的决斗？@ 对手就能开打，也能把两只牛牛放进八角笼。"
    assert duel["display_name"] == "牛牛决斗"
    assert duel["avatar"] is None


def test_build_official_extension_rows_ai_media_cover():
    rows = build_official_extension_rows()
    ai = next(r for r in rows if r["package"] == "pallas-plugin-ai-media")
    assert ai["cover"]
    assert ai["cover"] in (
        "https://raw.githubusercontent.com/PallasBot/Plugin-Ai-Media/main/assets/brand-avatar.png",
        "/pallas/store-assets/cover/official-pallas-plugin-ai-media.png",
    )


def test_build_official_extension_rows_prefers_cached_asset_urls(monkeypatch):
    def fake_apply(kind, rows):
        assert kind == "official"
        return [
            {**row, "cover": "/pallas/store-assets/cover/official-draw.webp"}
            if row["package"] == "pallas-plugin-draw"
            else row
            for row in rows
        ]

    monkeypatch.setattr("pallas.console.webui.plugin_store_assets.apply_asset_snapshot_to_rows", fake_apply)

    rows = build_official_extension_rows()
    draw = next(r for r in rows if r["package"] == "pallas-plugin-draw")
    assert draw["cover"] == "/pallas/store-assets/cover/official-draw.webp"


def test_build_official_extension_rows_p0_repo_urls():
    rows = build_official_extension_rows()
    by_pkg = {r["package"]: r["repository_url"] for r in rows}
    assert "pallas-plugin-protocol" not in by_pkg
    assert by_pkg["pallas-plugin-maa"] == "https://github.com/PallasBot/Plugin-Maa"
    assert by_pkg["pallas-plugin-who-is-spy"] == "https://github.com/PallasBot/Plugin-Who-Is-Spy"
    assert by_pkg.get("pallas-plugin-draw") == "https://github.com/PallasBot/Plugin-Draw"
    assert by_pkg.get("pallas-plugin-dream") == "https://github.com/PallasBot/Plugin-Dream"
    assert "pallas-plugin-llm-chat" not in by_pkg


def test_official_extension_for_plugin():
    row = official_extension_for_plugin("draw")
    assert row is not None
    assert row["package"] == "pallas-plugin-draw"
    assert row["activation_policy"] == "hot-reloadable"


def test_build_official_extension_rows_marks_loaded_pip_module_as_installed(monkeypatch):
    class FakeLoadedPlugin:
        name = "pallas_plugin_duel"
        module = type("Mod", (), {"__name__": "pallas_plugin_duel"})()
        metadata = None

    monkeypatch.setattr("nonebot.get_loaded_plugins", lambda: [FakeLoadedPlugin()])
    monkeypatch.setattr(
        "pallas.console.webui.plugin_registry.pip_package_installed",
        lambda package: package == "pallas-plugin-duel",
    )

    rows = build_official_extension_rows()
    duel = next(r for r in rows if r["package"] == "pallas-plugin-duel")
    assert duel["installed"] is True
    assert duel["status"] == "installed"
    assert "duel" in duel["loaded_plugin_ids"]


def test_build_official_extension_rows_includes_reload_policy_from_loaded_metadata(monkeypatch):
    class FakeLoadedPlugin:
        name = "draw"
        module = type("Mod", (), {"__name__": "pallas_plugin_draw"})()
        metadata = type("Meta", (), {"extra": {"reload_policy": "metadata"}})()

    monkeypatch.setattr("nonebot.get_loaded_plugins", lambda: [FakeLoadedPlugin()])
    monkeypatch.setattr(
        "pallas.console.webui.plugin_registry.pip_package_installed",
        lambda package: package == "pallas-plugin-draw",
    )

    rows = build_official_extension_rows()
    draw = next(r for r in rows if r["package"] == "pallas-plugin-draw")
    assert draw["reload_policy"] == "metadata"

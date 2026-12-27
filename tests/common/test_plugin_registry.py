import asyncio
from unittest.mock import AsyncMock

import pytest

from pallas.console.webui import extension_install as ext
from pallas.console.webui.plugin_registry import (
    build_official_extension_rows,
    official_extension_for_plugin,
)
from pallas.core.platform.bot_runtime.plugin_matrix import uv_extra_for_plugin


def test_official_plugin_compatibility(monkeypatch, tmp_path):
    pkg = "pallas-plugin-duel"
    from pallas.console.webui import community_plugin_install as cpi
    from pallas.console.webui import plugin_version_backup as vb
    from pallas.console.webui import plugin_version_control as vc

    monkeypatch.setattr(vc, "preferences_path", lambda: tmp_path / "preferences.json")
    vc.set_version_lock("official", pkg, "4.0.30")
    assert vc.get_version_lock("official", pkg)["version"] == "4.0.30"
    vc.set_version_lock("official", pkg, "", lock=False)
    assert vc.get_version_lock("official", pkg) is None

    async def fake_release_info(_package, version=None, **_kwargs):
        if version in (None, "4.0.31"):
            return {"version": "4.0.31", "keywords": "game,min_pallas_version=4.5.0"}
        return {"version": "4.0.30", "keywords": "game,min_pallas_version=4.4.0"}

    monkeypatch.setattr(
        vc,
        "fetch_official_releases_document",
        AsyncMock(
            return_value={
                "releases": {
                    "4.0.31": [{"upload_time_iso_8601": "2026-12-18T00:00:00Z"}],
                    "4.0.30": [{"upload_time_iso_8601": "2026-12-16T00:00:00Z"}],
                }
            }
        ),
    )
    monkeypatch.setattr(vc, "fetch_official_release_info", fake_release_info)
    monkeypatch.setattr("pallas.__version__", "4.4.9")
    vc.clear_version_caches()
    payload = asyncio.run(vc.get_official_versions(pkg))
    assert [item["version"] for item in payload["versions"]] == ["4.0.31", "4.0.30"]
    assert payload["versions"][0]["compatibility"] == "incompatible"
    assert payload["recommended_version"] == "4.0.30"
    assert payload["versions"][1]["recommended"] is True
    assert vc.compatibility_for_min("invalid") == "invalid"
    assert vc.parse_min_pallas_version("min_pallas_version=4.5.0,other=x") == "4.5.0"
    assert "修复" in vc.extract_version_section("## [4.1.19] - 2026-12-18\n- 修复\n## [4.1.18]\n- 旧", "4.1.19")

    monkeypatch.setattr(vb, "backup_root", lambda: tmp_path / "backups")
    plugin_root = tmp_path / "plugins"
    plugin_dir = plugin_root / "draw"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "pyproject.toml").write_text('[project]\nversion = "4.1.19"\n', encoding="utf-8")
    (plugin_dir / "code.py").write_text("new", encoding="utf-8")
    monkeypatch.setattr(cpi, "plugin_install_path", lambda _pid: plugin_dir)
    backup = vb.create_plugin_backup("draw", plugin_dir)
    (plugin_dir / "code.py").write_text("broken", encoding="utf-8")
    vb.restore_plugin_backup("draw", backup["backup_id"])
    assert (plugin_dir / "code.py").read_text(encoding="utf-8") == "new"
    assert vb.load_backups("draw")[0]["version"] == "4.1.19"

    assert vc.is_patch_update("4.1.18", "4.1.19") is True
    assert vc.is_patch_update("4.1.18", "4.2.0") is False
    patch_versions = [
        {"version": "4.1.0", "compatibility": "compatible"},
        {"version": "4.0.36", "compatibility": "compatible"},
        {"version": "4.0.37", "compatibility": "incompatible"},
        {"version": "4.0.35", "compatibility": "compatible"},
    ]
    assert vc.pick_patch_version(patch_versions, "4.0.35")["version"] == "4.0.36"
    assert vc.pick_patch_version(patch_versions[:1], "4.0.35") is None
    info = {"version": "4.0.31", "keywords": "game,min_pallas_version=4.5.0"}
    monkeypatch.setattr(ext, "fetch_official_release_info", AsyncMock(return_value=info))
    monkeypatch.setattr(ext, "get_official_versions", AsyncMock(return_value={"versions": []}))
    monkeypatch.setattr(ext, "get_version_lock", lambda *_: None)
    monkeypatch.setattr(ext, "set_version_lock", lambda *_, **__: None)
    uv = AsyncMock(return_value=(0, "", ""))
    monkeypatch.setattr(ext, "run_uv_command", uv)
    monkeypatch.setattr(ext, "pip_package_installed", lambda _: bool(uv.await_count))
    monkeypatch.setattr("pallas.__version__", "4.4.9")
    with pytest.raises(ext.ExtensionInstallError, match="4.5.0"):
        asyncio.run(ext.install_official_extension(pkg, version="4.0.31"))
    with pytest.raises(ext.ExtensionInstallError, match="兼容版本"):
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
    monkeypatch.setattr("pallas.console.webui.plugin_update_snapshot.installed_package_version", lambda _: "4.0.31")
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


def test_official_registry_rechecks_installed_distribution_against_cached_remote(monkeypatch):
    from pallas.console.webui import plugin_update_snapshot as snapshot

    pkg = "pallas-plugin-duel"
    monkeypatch.setattr("pallas.console.webui.plugin_registry.pip_package_installed", lambda name: name == pkg)
    monkeypatch.setattr(
        snapshot,
        "load_snapshot",
        lambda: {
            "official": {pkg: {"installed_ref": "4.0.34", "latest_ref": "4.0.35", "has_update": True}},
        },
    )
    installed = "4.0.34"
    monkeypatch.setattr(snapshot, "installed_package_version", lambda _name: installed)

    def row():
        return next(item for item in build_official_extension_rows() if item["package"] == pkg)

    assert row()["has_update"] is True
    installed = "4.0.35"
    assert row()["installed_ref"] == "4.0.35"
    assert row()["has_update"] is False


@pytest.mark.asyncio
async def test_update_official_extension_rejects_unverified_installed_version(monkeypatch):
    pkg = "pallas-plugin-duel"
    monkeypatch.setattr(ext, "pip_package_installed", lambda _pkg: True)
    monkeypatch.setattr(ext, "get_version_lock", lambda *_: None)
    monkeypatch.setattr(ext, "checked_requirement", AsyncMock(return_value=(f"{pkg}==4.0.35", "", "4.0.35")))
    monkeypatch.setattr(ext, "run_uv_command", AsyncMock(return_value=(0, "", "")))
    monkeypatch.setattr("pallas.console.webui.plugin_update_snapshot.installed_package_version", lambda _pkg: "4.0.34")
    with pytest.raises(ext.ExtensionInstallError, match="未确认安装 4.0.35"):
        await ext.update_official_extension(pkg)

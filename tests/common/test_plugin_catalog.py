from types import SimpleNamespace

import nonebot

from pallas.console.webui import plugin_catalog as catalog
from pallas.core.foundation.config import repo_settings
from pallas.core.platform.bot_runtime import pyproject_plugins


def test_catalog_distinguishes_apps_libraries_and_disabled_plugins(tmp_path, monkeypatch):
    app = "nonebot_plugin_example"
    lib = "nonebot_plugin_support"
    for name, kind in ((app, "application"), (lib, "library")):
        (tmp_path / f"{name}.py").write_text(
            f'__plugin_meta__: PluginMetadata = PluginMetadata(name="{name}", type="{kind}")\nraise RuntimeError()'
        )
    parent = tmp_path / "vendor"
    parent.mkdir()
    (parent / "__init__.py").write_text("raise RuntimeError()")
    (parent / "feature.py").write_text('__plugin_meta__ = PluginMetadata(name="Feature", type="application")')
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(catalog, "_PLUGINS_ROOT", tmp_path / "packages")
    monkeypatch.setattr(catalog, "EXTRA_PACKAGE_MODULES", {})
    monkeypatch.setattr(catalog, "discover_extra_plugin_packages", dict)
    monkeypatch.setattr(catalog, "discover_pyproject_plugin_modules", lambda: [app, "maa_hub", "vendor.feature"])
    monkeypatch.setattr(
        nonebot,
        "get_loaded_plugins",
        lambda: [
            SimpleNamespace(
                name=app,
                module=SimpleNamespace(__name__=app),
                metadata=SimpleNamespace(name="Example", type="application"),
            )
        ],
    )
    rows = {r["name"]: r for r in catalog.build_plugin_catalog_rows(globally_disabled={lib})}
    assert rows[app]["load_role"] == "both"
    assert rows[app]["help_visible"]
    assert rows[lib]["load_role"] == "infra"
    assert not rows[lib]["help_visible"]
    assert rows[lib]["globally_disabled"]
    assert not rows[lib]["loaded_in_process"]
    assert not rows[lib]["expected_in_catalog_process"]
    assert "maa_hub" not in rows
    assert rows["feature"]["metadata"]["name"] == "Feature"


def test_local_catalog_matches_loader_priority_and_reports_missing_dependencies(tmp_path, monkeypatch):
    for name in ("custom/demo", "local/plugins/demo", "custom/_private", "external/other"):
        root = tmp_path / name
        root.mkdir(parents=True)
        (root / "__init__.py").touch()
    (tmp_path / "local/plugins/demo/pyproject.toml").write_text('[project]\ndependencies=["missing-example-pallas>=3"]')
    monkeypatch.setattr(catalog, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(catalog, "_PLUGINS_ROOT", tmp_path / "packages")
    monkeypatch.setattr(catalog, "EXTRA_PACKAGE_MODULES", {})
    monkeypatch.setattr(nonebot, "get_loaded_plugins", list)
    monkeypatch.setattr(repo_settings, "resolve_extra_plugin_dirs", lambda: ["custom", "local/plugins"])
    monkeypatch.setattr(pyproject_plugins, "parse_nonebot_plugin_config", lambda: ([], ["packages", "external"]))
    rows = {r["name"]: r for r in catalog.build_plugin_catalog_rows()}
    assert rows["demo"]["plugin_source_dir"] == "local/plugins/demo"
    assert rows["demo"]["deps_missing"] == ["missing-example-pallas>=3"]
    assert rows["other"]["module"] == "external.other"
    assert "_private" not in rows

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from pallas.core.platform.bot_runtime import plugin_loader


def test_load_discovered_plugin_modules_applies_skip_rules(monkeypatch):
    calls: list[tuple[str, str, set[str]]] = []
    records: list[tuple[str, tuple[object, ...]]] = []

    def fake_load(module_path: str, *, role_label: str, loaded_short: set[str]) -> bool:
        calls.append((module_path, role_label, set(loaded_short)))
        loaded_short.add(module_path.rsplit(".", 1)[-1])
        return True

    monkeypatch.setattr(plugin_loader, "_load_plugin_module", fake_load)
    monkeypatch.setattr(
        plugin_loader,
        "logger",
        SimpleNamespace(info=lambda message, *args: records.append((message, args))),
    )

    loaded_short = {"already"}
    count = plugin_loader._load_discovered_plugin_modules(
        role_label="worker",
        module_paths=[
            "packages.skip_by_path",
            "packages.keep",
            "packages.skip_me",
            "packages.already",
        ],
        skip_short=frozenset({"skip_me"}),
        skip_module_paths=frozenset({"packages.skip_by_path"}),
        loaded_short=loaded_short,
    )

    assert count == 1
    assert calls == [("packages.keep", "worker", {"already"})]
    assert loaded_short == {"already", "keep"}
    assert records == [
        ("跳过 {}：配置排除", ("packages.skip_by_path",)),
        ("跳过 {}：配置禁用", ("packages.skip_me",)),
        ("跳过 {}：同名插件已加载", ("packages.already",)),
    ]


def test_load_discovered_plugin_modules_skips_canonical_alias(monkeypatch):
    calls: list[str] = []

    def fake_load(module_path: str, *, role_label: str, loaded_short: set[str]) -> bool:
        calls.append(module_path)
        loaded_short.add(plugin_loader._load_slot_key(module_path))
        return True

    monkeypatch.setattr(plugin_loader, "_load_plugin_module", fake_load)

    loaded_short = {"draw"}
    count = plugin_loader._load_discovered_plugin_modules(
        role_label="worker",
        module_paths=["pallas_plugin_draw", "pallas_plugin_maa_hub"],
        skip_short=frozenset({"maa_hub"}),
        loaded_short=loaded_short,
    )

    assert count == 0
    assert calls == []
    assert loaded_short == {"draw"}


def test_load_discovered_plugin_modules_skips_src_bundled_when_pip_alias_loaded(monkeypatch):
    calls: list[str] = []

    def fake_load(module_path: str, *, role_label: str, loaded_short: set[str]) -> bool:
        calls.append(module_path)
        loaded_short.add(plugin_loader._load_slot_key(module_path))
        return True

    monkeypatch.setattr(plugin_loader, "_load_plugin_module", fake_load)

    loaded_short = {"duel"}
    count = plugin_loader._load_discovered_plugin_modules(
        role_label="worker",
        module_paths=["packages.duel"],
        skip_short=frozenset(),
        loaded_short=loaded_short,
    )

    assert count == 0
    assert calls == []
    assert loaded_short == {"duel"}


def test_load_plugin_module_logs_neutral_message_when_module_missing(monkeypatch):
    records: list[tuple[str, tuple[object, ...]]] = []

    monkeypatch.setattr(
        "pallas.core.platform.bot_runtime.plugin_loader.importlib.util.find_spec",
        lambda _module_path: None,
    )
    monkeypatch.setattr(
        plugin_loader,
        "logger",
        SimpleNamespace(error=lambda message, *args: records.append((message, args))),
    )

    loaded = plugin_loader._load_plugin_module(
        "packages.relogin_bot",
        role_label="hub",
        loaded_short=set(),
    )

    assert loaded is False
    assert records == [
        (
            "跳过 {}：未发现模块",
            ("packages.relogin_bot",),
        )
    ]
    assert "uv sync" not in records[0][0]


def test_load_plugin_module_records_failure_when_nonebot_swallows_import_error(monkeypatch):
    records: list[tuple[str, tuple[object, ...]]] = []
    failures: list[str] = []

    monkeypatch.setattr(
        "pallas.core.platform.bot_runtime.plugin_loader.importlib.util.find_spec",
        lambda _module_path: SimpleNamespace(),
    )
    monkeypatch.setattr(plugin_loader.nonebot, "load_plugin", lambda _path: None)
    monkeypatch.setattr(
        plugin_loader,
        "logger",
        SimpleNamespace(warning=lambda message, *args: records.append((message, args))),
    )
    monkeypatch.setattr(
        plugin_loader,
        "record_startup_plugin_load_failure",
        lambda module_path: failures.append(module_path),
    )

    loaded = plugin_loader._load_plugin_module(
        "packages.broken",
        role_label="worker",
        loaded_short=set(),
    )

    assert loaded is False
    assert failures == ["packages.broken"]
    assert records == [
        (
            "加载 {} 失败",
            ("packages.broken",),
        )
    ]


def test_plugin_load_diagnostics_keeps_failures_and_slow_plugins() -> None:
    plugin_loader.reset_startup_plugin_load_diagnostics()
    plugin_loader.record_startup_plugin_load_failure("packages.weather")
    plugin_loader.record_startup_plugin_load_success("packages.ai_media", elapsed_sec=1.42)
    plugin_loader.record_startup_plugin_load_success("packages.pb_core", elapsed_sec=0.02)

    assert plugin_loader.startup_plugin_load_diagnostic_facts() == {
        "plugin_failures": "weather",
        "plugin_slow": "ai_media=1.42",
    }


def test_split_site_local_plugin_dirs_keeps_custom_dirs_separate() -> None:
    site_local, custom = plugin_loader.split_site_local_plugin_dirs(["local/plugins", "plugins/custom"])

    assert site_local == ["local/plugins"]
    assert custom == ["plugins/custom"]


def test_classify_site_local_plugins_separates_community_plugin_directories(tmp_path, monkeypatch) -> None:
    community = tmp_path / "interact"
    community.mkdir()
    (community / "community-index.entry.json").write_text(json.dumps({"id": "interact"}), encoding="utf-8")
    local = tmp_path / "private_plugin"
    local.mkdir()
    monkeypatch.setattr(plugin_loader, "plugin_directory_git_origin", lambda _path: "")

    local_count, community_count = plugin_loader.classify_site_local_plugins([community, local])

    assert local_count == 1
    assert community_count == 1


def test_community_plugin_directory_accepts_external_git_origin(tmp_path, monkeypatch) -> None:
    plugin_dir = tmp_path / "bilibili_dynamic"
    plugin_dir.mkdir()
    monkeypatch.setattr(
        plugin_loader,
        "plugin_directory_git_origin",
        lambda _path: "https://github.com/Blackish-Red/pallas-plugin-bilibili.git",
    )

    assert plugin_loader.is_community_plugin_directory(plugin_dir) is True


def test_discovered_legacy_prts_plugin_is_skipped_before_import(monkeypatch) -> None:
    loaded: list[str] = []
    logs: list[tuple[str, tuple[object, ...]]] = []

    def fake_load(module_path: str, *, role_label: str, loaded_short: set[str]) -> bool:
        loaded.append(module_path)
        return True

    monkeypatch.setattr(plugin_loader, "_load_plugin_module", fake_load)
    monkeypatch.setattr(
        plugin_loader,
        "logger",
        SimpleNamespace(
            info=lambda message, *args: logs.append((message, args)),
            warning=lambda message, *args: logs.append((message, args)),
        ),
    )

    count = plugin_loader._load_discovered_plugin_modules(
        role_label="unified",
        module_paths=["packages.prts_corpus", "packages.other"],
        skip_short=frozenset(),
        loaded_short=set(),
    )

    assert count == 1
    assert loaded == ["packages.other"]
    assert any("pallas mcp corpus update" in message for message, _ in logs)


def test_extra_directory_legacy_prts_plugin_is_skipped_before_import(tmp_path, monkeypatch) -> None:
    root = tmp_path / "local" / "plugins"
    for plugin_id in ("prts_corpus", "other"):
        plugin_dir = root / plugin_id
        plugin_dir.mkdir(parents=True)
        (plugin_dir / "__init__.py").write_text("", encoding="utf-8")
    loaded: list[str] = []
    logs: list[tuple[str, tuple[object, ...]]] = []

    def fake_load(path):
        loaded.append(str(path))
        return SimpleNamespace(module=SimpleNamespace(__name__=path.name))

    monkeypatch.setattr(plugin_loader, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(plugin_loader.nonebot, "load_plugin", fake_load)
    monkeypatch.setattr(
        plugin_loader,
        "logger",
        SimpleNamespace(
            info=lambda message, *args: logs.append((message, args)),
            warning=lambda message, *args: logs.append((message, args)),
            debug=lambda message, *args: logs.append((message, args)),
        ),
    )

    count = plugin_loader._load_toml_extra_plugin_dirs(["local/plugins"], role_label="unified", loaded_short=set())

    assert count == 1
    assert [path.rsplit("/", 1)[-1] for path in loaded] == ["other"]
    assert any("pallas mcp corpus update" in message for message, _ in logs)


def test_hot_load_legacy_prts_plugin_is_skipped_before_import(tmp_path, monkeypatch) -> None:
    plugin_dir = tmp_path / "local" / "plugins" / "prts_corpus"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "__init__.py").write_text("", encoding="utf-8")
    logs: list[tuple[str, tuple[object, ...]]] = []

    def fail_load(*_args, **_kwargs):
        pytest.fail("legacy plugin must be skipped before import")

    monkeypatch.setattr(plugin_loader, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(plugin_loader, "runtime_loaded_short_names", lambda: set())
    monkeypatch.setattr(plugin_loader, "load_apscheduler_plugin_first", lambda **_kwargs: None)
    monkeypatch.setattr(
        "pallas.core.foundation.config.repo_settings.resolve_extra_plugin_dirs",
        lambda: ["local/plugins"],
    )
    monkeypatch.setattr(plugin_loader.nonebot, "load_plugin", fail_load)
    monkeypatch.setattr(
        plugin_loader,
        "logger",
        SimpleNamespace(warning=lambda message, *args: logs.append((message, args))),
    )

    assert plugin_loader.hot_load_extra_dir_plugin("prts_corpus") is False
    assert any("pallas mcp corpus update" in message for message, _ in logs)


def test_extra_directory_respects_disabled_and_private_packages(tmp_path, monkeypatch):
    for name in ("_support", "disabled", "enabled"):
        root = tmp_path / "custom" / name
        root.mkdir(parents=True)
        (root / "__init__.py").touch()
    monkeypatch.setattr(plugin_loader, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(plugin_loader, "merge_startup_skip_plugins", lambda base: base | {"disabled"})
    calls = []
    monkeypatch.setattr(plugin_loader.nonebot, "load_plugin", lambda path: calls.append(path.name))
    plugin_loader._load_toml_extra_plugin_dirs(["custom"], role_label="unified", loaded_short=set())
    assert calls == ["enabled"]


def test_failed_directory_load_reports_missing_dependency(tmp_path, monkeypatch):
    from pallas.core.foundation import startup_report

    root = tmp_path / "external" / "broken"
    root.mkdir(parents=True)
    (root / "__init__.py").touch()
    (root / "pyproject.toml").write_text('[project]\ndependencies=["pallas-missing-example>=4"]')
    warnings = {}
    monkeypatch.setattr(startup_report, "register_startup_warning", warnings.__setitem__)
    monkeypatch.setattr(plugin_loader, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(plugin_loader.nonebot, "load_plugin", lambda path: None)
    assert plugin_loader.load_extra_plugin_dirs_by_source(["external"], role_label="unified", loaded_short=set()) == (
        0,
        0,
        0,
    )
    assert "pallas-missing-example>=4" in warnings["plugin_deps"]

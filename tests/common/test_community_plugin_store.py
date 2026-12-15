from __future__ import annotations

import pytest

from pallas.console.webui.community_plugin_registry import build_community_plugin_store


async def test_build_community_plugin_store_skips_local_only_plugins(monkeypatch) -> None:
    async def fake_index():
        return {
            "plugins": [
                {
                    "plugin_id": "demo",
                    "name": "Demo",
                    "repository_url": "https://github.com/acme/demo",
                }
            ],
            "meta": {},
        }

    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.load_community_plugin_index_safe",
        fake_index,
    )
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.local_plugin_installed",
        lambda plugin_id: plugin_id == "demo",
    )
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.loaded_extra_plugin_ids",
        lambda plugin_ids: [],
    )
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.webui_community_install_enabled",
        lambda: True,
    )
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.bot_lifecycle_available",
        lambda: True,
    )
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.extra_plugin_dirs_ready",
        lambda: True,
    )
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.resolve_community_plugin_icon",
        lambda entry: None,
    )
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.list_local_community_plugin_ids",
        lambda: ["demo", "local_only_plugin"],
    )

    store = await build_community_plugin_store()

    assert [row["plugin_id"] for row in store["plugins"]] == ["demo"]


async def test_build_community_plugin_store_uses_author_avatar(monkeypatch) -> None:
    async def fake_index():
        return {
            "plugins": [
                {
                    "plugin_id": "demo",
                    "name": "Demo",
                    "author": "acme",
                    "repository_url": "https://github.com/acme/demo",
                    "ref": "main",
                }
            ],
            "meta": {},
        }

    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.load_community_plugin_index_safe",
        fake_index,
    )
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.local_plugin_installed",
        lambda plugin_id: False,
    )
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.loaded_extra_plugin_ids",
        lambda plugin_ids: [],
    )
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.webui_community_install_enabled",
        lambda: True,
    )
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.bot_lifecycle_available",
        lambda: True,
    )
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.extra_plugin_dirs_ready",
        lambda: True,
    )
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.resolve_community_plugin_icon",
        lambda entry: "https://raw.githubusercontent.com/acme/demo/main/assets/icon.png",
    )
    store = await build_community_plugin_store()
    row = store["plugins"][0]

    assert row["avatar"] == "https://avatars.githubusercontent.com/acme?s=64"


async def test_build_community_plugin_store_prefers_author_avatar_over_plugin_avatar_field(monkeypatch) -> None:
    async def fake_index():
        return {
            "plugins": [
                {
                    "plugin_id": "demo",
                    "name": "Demo",
                    "author": "acme",
                    "repository_url": "https://github.com/acme/demo",
                    "ref": "main",
                    "avatar": "https://raw.githubusercontent.com/acme/demo/main/assets/avatar.png",
                }
            ],
            "meta": {},
        }

    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.load_community_plugin_index_safe",
        fake_index,
    )
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.local_plugin_installed",
        lambda plugin_id: False,
    )
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.loaded_extra_plugin_ids",
        lambda plugin_ids: [],
    )
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.webui_community_install_enabled",
        lambda: True,
    )
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.bot_lifecycle_available",
        lambda: True,
    )
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.extra_plugin_dirs_ready",
        lambda: True,
    )
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.resolve_community_plugin_icon",
        lambda entry: "https://raw.githubusercontent.com/acme/demo/main/assets/icon.png",
    )

    store = await build_community_plugin_store()
    row = store["plugins"][0]

    assert row["avatar"] == "https://avatars.githubusercontent.com/acme?s=64"


def test_resolve_community_plugin_avatar_uses_author_avatar(monkeypatch) -> None:
    from pallas.console.webui.community_plugin_registry import resolve_community_plugin_avatar

    assert (
        resolve_community_plugin_avatar({
            "author": "acme",
            "repository_url": "https://github.com/acme/demo",
            "ref": "main",
        })
        == "https://avatars.githubusercontent.com/acme?s=64"
    )


async def test_build_community_plugin_store_falls_back_to_author_avatar_when_no_explicit_avatar(monkeypatch) -> None:
    async def fake_index():
        return {
            "plugins": [
                {
                    "plugin_id": "demo",
                    "name": "Demo",
                    "author": "acme",
                    "repository_url": "https://github.com/acme/demo",
                    "ref": "main",
                }
            ],
            "meta": {},
        }

    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.load_community_plugin_index_safe",
        fake_index,
    )
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.local_plugin_installed",
        lambda plugin_id: False,
    )
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.loaded_extra_plugin_ids",
        lambda plugin_ids: [],
    )
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.webui_community_install_enabled",
        lambda: True,
    )
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.bot_lifecycle_available",
        lambda: True,
    )
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.extra_plugin_dirs_ready",
        lambda: True,
    )
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.resolve_community_plugin_icon",
        lambda entry: "https://raw.githubusercontent.com/acme/demo/main/assets/icon.png",
    )
    store = await build_community_plugin_store()
    row = store["plugins"][0]

    assert row["avatar"] == "https://avatars.githubusercontent.com/acme?s=64"


async def test_build_community_plugin_store_prefers_repo_cover_from_backend(monkeypatch) -> None:
    async def fake_index():
        return {
            "plugins": [
                {
                    "plugin_id": "demo",
                    "name": "Demo",
                    "repository_url": "https://github.com/acme/demo",
                    "ref": "main",
                }
            ],
            "meta": {},
        }

    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.load_community_plugin_index_safe",
        fake_index,
    )
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.local_plugin_installed",
        lambda plugin_id: False,
    )
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.loaded_extra_plugin_ids",
        lambda plugin_ids: [],
    )
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.webui_community_install_enabled",
        lambda: True,
    )
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.bot_lifecycle_available",
        lambda: True,
    )
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.extra_plugin_dirs_ready",
        lambda: True,
    )
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.resolve_community_plugin_icon",
        lambda entry: "https://raw.githubusercontent.com/acme/demo/main/assets/icon.png",
    )
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.resolve_community_plugin_avatar",
        lambda entry: "https://raw.githubusercontent.com/acme/demo/main/assets/avatar.png",
    )
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.resolve_community_plugin_cover",
        lambda entry: "https://raw.githubusercontent.com/acme/demo/main/assets/cover.webp",
    )

    store = await build_community_plugin_store()
    row = store["plugins"][0]

    assert row["cover"] == "https://raw.githubusercontent.com/acme/demo/main/assets/cover.webp"


async def test_build_community_plugin_store_prefers_cached_asset_urls(monkeypatch) -> None:
    async def fake_index():
        return {
            "plugins": [
                {
                    "plugin_id": "demo",
                    "name": "Demo",
                    "repository_url": "https://github.com/acme/demo",
                    "ref": "main",
                }
            ],
            "meta": {},
        }

    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.load_community_plugin_index_safe",
        fake_index,
    )
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.local_plugin_installed",
        lambda plugin_id: False,
    )
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.loaded_extra_plugin_ids",
        lambda plugin_ids: [],
    )
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.webui_community_install_enabled",
        lambda: True,
    )
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.bot_lifecycle_available",
        lambda: True,
    )
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.extra_plugin_dirs_ready",
        lambda: True,
    )
    monkeypatch.setattr(
        "pallas.console.webui.community_plugin_registry.resolve_community_plugin_icon",
        lambda entry: "https://raw.githubusercontent.com/acme/demo/main/assets/icon.png",
    )
    monkeypatch.setattr(
        "pallas.console.webui.plugin_store_assets.apply_asset_snapshot_to_rows",
        lambda kind, rows: (
            [{**rows[0], "icon": "/pallas/store-assets/icon/community-demo.png"}] if kind == "community" else rows
        ),
    )

    store = await build_community_plugin_store()
    row = store["plugins"][0]

    assert row["icon"] == "/pallas/store-assets/icon/community-demo.png"


@pytest.mark.asyncio
async def test_install_community_plugin_uses_rewritten_clone_url(monkeypatch, tmp_path) -> None:
    from pallas.console.webui import community_plugin_install as cpi
    from pallas.core.shared.utils import git_mirror as gm

    ghproxy_mirror = next(m for m in gm.BUILTIN_MIRRORS if m.id == "ghproxy-vip")

    def fake_iter_mirrors(*_args):
        yield ghproxy_mirror

    monkeypatch.setattr(cpi, "iter_mirrors_for_failover", fake_iter_mirrors)
    monkeypatch.setattr(cpi, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(cpi, "extra_plugin_dirs_ready", lambda: True)
    monkeypatch.setattr(cpi, "bot_lifecycle_available", lambda: True)
    monkeypatch.setattr(cpi.shutil, "which", lambda _cmd: "/usr/bin/git")

    clone_urls: list[str] = []

    async def fake_run_git_command(_timeout_s: float, *args: str, cwd: str | None = None):
        if args and args[0] == "clone":
            clone_urls.append(args[5])
            dest = tmp_path / cpi.COMMUNITY_PLUGINS_DIR / "demo"
            dest.mkdir(parents=True, exist_ok=True)
            (dest / "__init__.py").write_text("# demo\n", encoding="utf-8")
            return 0, "cloned", ""
        return 1, "", "unexpected git args"

    monkeypatch.setattr(cpi, "run_git_command", fake_run_git_command)

    result = await cpi.install_community_plugin(
        "demo",
        repository_url="https://github.com/acme/demo",
        ref="main",
    )

    assert result["installed"] is True
    assert "兼容性未验证" in str(result["message"])
    assert len(clone_urls) == 1
    assert clone_urls[0] == "https://ghproxy.vip/https://github.com/acme/demo"


@pytest.mark.asyncio
async def test_update_community_plugin_fetches_mirror_url(monkeypatch, tmp_path) -> None:
    from pallas.console.webui import community_plugin_install as cpi
    from pallas.core.shared.utils import git_mirror as gm

    ghproxy_mirror = next(m for m in gm.BUILTIN_MIRRORS if m.id == "ghproxy-vip")

    def fake_iter_mirrors(*_args):
        yield ghproxy_mirror

    monkeypatch.setattr(cpi, "iter_mirrors_for_failover", fake_iter_mirrors)
    monkeypatch.setattr(cpi, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(cpi, "extra_plugin_dirs_ready", lambda: True)
    monkeypatch.setattr(cpi, "bot_lifecycle_available", lambda: True)

    dest = tmp_path / cpi.COMMUNITY_PLUGINS_DIR / "demo"
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "__init__.py").write_text("# demo\n", encoding="utf-8")

    git_calls: list[tuple[str, ...]] = []

    async def fake_run_git_command(_timeout_s: float, *args: str, cwd: str | None = None):
        git_calls.append(args)
        if args[:2] == ("remote", "get-url"):
            return 0, "https://github.com/example/demo.git", ""
        if args[:2] == ("fetch", "https://ghproxy.vip/https://github.com/example/demo.git"):
            return 0, "fetched", ""
        if args[:2] == ("reset", "--hard") and args[2] == "FETCH_HEAD":
            return 0, "reset ok", ""
        return 1, "", "fail"

    monkeypatch.setattr(cpi, "run_git_command", fake_run_git_command)

    result = await cpi.update_community_plugin("demo", ref="main")

    assert result["installed"] is True
    assert ("fetch", "https://ghproxy.vip/https://github.com/example/demo.git", "main") in git_calls
    assert ("reset", "--hard", "FETCH_HEAD") in git_calls


def test_community_store_distinguishes_index_and_installed_versions(monkeypatch, tmp_path):
    from pallas.console.webui import community_plugin_registry as registry
    from pallas.console.webui import plugin_catalog

    root = tmp_path / "plugins"
    plugin = root / "demo"
    plugin.mkdir(parents=True)
    (plugin / "__init__.py").write_text(
        "__plugin_meta__ = PluginMetadata(name='Demo', extra={'version': '1.2.3'})\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(registry, "community_plugins_root", lambda: root)
    monkeypatch.setattr(registry, "local_plugin_installed", lambda _plugin_id: True)
    monkeypatch.setattr(registry, "loaded_extra_plugin_ids", lambda _plugin_ids: [])
    monkeypatch.setattr(registry, "webui_community_install_enabled", lambda: True)
    monkeypatch.setattr(registry, "bot_lifecycle_available", lambda: True)
    monkeypatch.setattr(registry, "extra_plugin_dirs_ready", lambda: True)
    monkeypatch.setattr(registry, "resolve_community_plugin_icon", lambda _entry: None)
    monkeypatch.setattr(plugin_catalog, "installed_distribution_version", lambda *_args, **_kwargs: "99.0.0")

    row = registry.build_community_plugin_row(
        {"plugin_id": "demo", "version": "9.8.7", "repository_url": "https://example.test/demo"},
        update_snapshot={"community": {"demo": {"installed_ref": "abc", "latest_ref": "def"}}},
    )

    assert row["index_version"] == "9.8.7"
    assert row["installed_version"] == "1.2.3"
    assert row["installed_ref"] == "abc"
    assert row["latest_ref"] == "def"


@pytest.mark.asyncio
async def test_official_release_version_overlays_index_version_without_changing_git_state(
    monkeypatch,
    tmp_path,
) -> None:
    from pallas.console.webui import (
        community_plugin_index,
        plugin_catalog,
        plugin_store_assets,
        plugin_update_snapshot,
    )
    from pallas.console.webui import community_plugin_registry as registry
    from pallas.console.webui.community_plugin_index import DEFAULT_COMMUNITY_PLUGIN_INDEX_URL

    entry = {
        "plugin_id": "demo",
        "name": "Demo",
        "repository_url": "https://github.com/acme/demo.git",
        "ref": "stable",
        "version": "0.9.0",
    }

    async def fake_index():
        return {
            "source": f"url:{DEFAULT_COMMUNITY_PLUGIN_INDEX_URL}",
            "origin_source": "official_default",
            "plugins": [entry],
            "meta": {},
        }

    monkeypatch.setattr(
        community_plugin_index,
        "community_plugin_index_url",
        lambda: DEFAULT_COMMUNITY_PLUGIN_INDEX_URL,
    )
    monkeypatch.setattr(registry, "load_community_plugin_index_safe", fake_index)
    monkeypatch.setattr(
        registry,
        "load_cached_latest_releases",
        lambda: {
            "demo": {
                "repository": "https://github.com/acme/demo",
                "version": "1.2.3",
                "tag": "v1.2.3",
                "commit": "a" * 40,
            }
        },
        raising=False,
    )
    monkeypatch.setattr(registry, "schedule_latest_releases_refresh", lambda **_kwargs: None, raising=False)
    monkeypatch.setattr(registry, "local_plugin_installed", lambda _plugin_id: True)
    monkeypatch.setattr(registry, "community_plugins_root", lambda: tmp_path)
    monkeypatch.setattr(registry, "loaded_extra_plugin_ids", lambda _plugin_ids: [])
    monkeypatch.setattr(registry, "webui_community_install_enabled", lambda: True)
    monkeypatch.setattr(registry, "bot_lifecycle_available", lambda: True)
    monkeypatch.setattr(registry, "extra_plugin_dirs_ready", lambda: True)
    monkeypatch.setattr(registry, "resolve_community_plugin_icon", lambda _entry: None)
    monkeypatch.setattr(registry, "resolve_community_plugin_cover", lambda _entry: None)
    monkeypatch.setattr(registry, "resolve_community_plugin_avatar", lambda _entry: None)
    monkeypatch.setattr(plugin_catalog.version, "local_plugin_declared_version", lambda _path: "1.0.0")
    monkeypatch.setattr(
        plugin_update_snapshot,
        "load_snapshot",
        lambda: {
            "community": {
                "demo": {
                    "has_update": True,
                    "installed_ref": "b" * 12,
                    "latest_ref": "c" * 12,
                }
            }
        },
    )
    monkeypatch.setattr(plugin_update_snapshot, "snapshot_checked_at", lambda: None)
    monkeypatch.setattr(plugin_store_assets, "apply_asset_snapshot_to_rows", lambda _kind, rows: rows)

    store = await registry.build_community_plugin_store()
    row = store["plugins"][0]

    assert row["index_version"] == "1.2.3"
    assert row["repository_url"] == "https://github.com/acme/demo.git"
    assert row["ref"] == "stable"
    assert row["installed_version"] == "1.0.0"
    assert row["has_update"] is True
    assert row["installed_ref"] == "b" * 12
    assert row["latest_ref"] == "c" * 12
    assert entry["version"] == "0.9.0"


@pytest.mark.asyncio
async def test_store_force_refresh_does_not_wait_for_release_snapshot(monkeypatch) -> None:
    from pallas.console.webui import (
        community_plugin_index,
        community_plugin_releases,
        plugin_store_assets,
        plugin_update_snapshot,
    )
    from pallas.console.webui import community_plugin_registry as registry
    from pallas.console.webui.community_plugin_index import DEFAULT_COMMUNITY_PLUGIN_INDEX_URL

    async def fake_index(**_kwargs):
        return {
            "source": f"url:{DEFAULT_COMMUNITY_PLUGIN_INDEX_URL}",
            "origin_source": "official_default",
            "plugins": [],
            "meta": {},
        }

    scheduled: list[bool] = []

    async def must_not_wait():
        pytest.fail("the store must not await release snapshot fetching")

    monkeypatch.setattr(
        community_plugin_index,
        "community_plugin_index_url",
        lambda: DEFAULT_COMMUNITY_PLUGIN_INDEX_URL,
    )
    monkeypatch.setattr(registry, "load_community_plugin_index_safe", fake_index)
    monkeypatch.setattr(registry, "load_cached_latest_releases", dict)
    monkeypatch.setattr(community_plugin_releases, "refresh_latest_releases", must_not_wait)
    monkeypatch.setattr(registry, "schedule_latest_releases_refresh", lambda *, force: scheduled.append(force))
    monkeypatch.setattr(plugin_update_snapshot, "load_snapshot", dict)
    monkeypatch.setattr(plugin_update_snapshot, "snapshot_checked_at", lambda: None)
    monkeypatch.setattr(plugin_store_assets, "apply_asset_snapshot_to_rows", lambda _kind, rows: rows)
    monkeypatch.setattr(registry, "extra_plugin_dirs_ready", lambda: True)
    monkeypatch.setattr(registry, "webui_community_install_enabled", lambda: True)
    monkeypatch.setattr(registry, "bot_lifecycle_available", lambda: True)

    await registry.build_community_plugin_store(force_refresh=True)

    assert scheduled == [True]


def test_community_store_installed_version_reads_actual_local_files_each_time(monkeypatch, tmp_path):
    from pallas.console.webui import community_plugin_registry as registry

    root = tmp_path / "plugins"
    plugin = root / "demo"
    plugin.mkdir(parents=True)
    init_path = plugin / "__init__.py"
    init_path.write_text("__plugin_meta__ = PluginMetadata(name='Demo', extra={'version': '1.0'})\n", encoding="utf-8")
    monkeypatch.setattr(registry, "community_plugins_root", lambda: root)
    monkeypatch.setattr(registry, "local_plugin_installed", lambda _plugin_id: True)
    monkeypatch.setattr(registry, "loaded_extra_plugin_ids", lambda _plugin_ids: [])
    monkeypatch.setattr(registry, "webui_community_install_enabled", lambda: True)
    monkeypatch.setattr(registry, "bot_lifecycle_available", lambda: True)
    monkeypatch.setattr(registry, "extra_plugin_dirs_ready", lambda: True)
    monkeypatch.setattr(registry, "resolve_community_plugin_icon", lambda _entry: None)
    entry = {"plugin_id": "demo", "repository_url": "https://example.test/demo"}

    first = registry.build_community_plugin_row(entry)
    init_path.write_text("__plugin_meta__ = PluginMetadata(name='Demo', extra={'version': '2.0'})\n", encoding="utf-8")
    second = registry.build_community_plugin_row(entry)

    assert first["installed_version"] == "1.0"
    assert second["installed_version"] == "2.0"


@pytest.mark.parametrize(
    ("pyproject", "metadata", "expected"),
    [
        ("[project]\nversion = '3.0'\n", "4.0", "3.0"),
        ("invalid toml [", "4.0", "4.0"),
        ("[project]\n", None, None),
        ("invalid toml [", None, None),
    ],
)
def test_community_store_version_sources_and_uninstalled_none(monkeypatch, tmp_path, pyproject, metadata, expected):
    from pallas.console.webui import community_plugin_registry as registry

    root = tmp_path / "plugins"
    plugin = root / "demo"
    plugin.mkdir(parents=True)
    (plugin / "pyproject.toml").write_text(pyproject, encoding="utf-8")
    extra = f", extra={{'version': '{metadata}'}}" if metadata is not None else ""
    (plugin / "__init__.py").write_text(f"__plugin_meta__ = PluginMetadata(name='Demo'{extra})\n", encoding="utf-8")
    monkeypatch.setattr(registry, "community_plugins_root", lambda: root)
    monkeypatch.setattr(registry, "loaded_extra_plugin_ids", lambda _plugin_ids: [])
    monkeypatch.setattr(registry, "webui_community_install_enabled", lambda: True)
    monkeypatch.setattr(registry, "bot_lifecycle_available", lambda: True)
    monkeypatch.setattr(registry, "extra_plugin_dirs_ready", lambda: True)
    monkeypatch.setattr(registry, "resolve_community_plugin_icon", lambda _entry: None)
    monkeypatch.setattr(registry, "local_plugin_installed", lambda _plugin_id: True)
    installed = registry.build_community_plugin_row({"plugin_id": "demo"})
    monkeypatch.setattr(registry, "local_plugin_installed", lambda _plugin_id: False)
    uninstalled = registry.build_community_plugin_row({"plugin_id": "demo"})

    assert installed["installed_version"] == expected
    assert uninstalled["installed_version"] is None

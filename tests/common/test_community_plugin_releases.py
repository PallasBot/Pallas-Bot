from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest

from pallas.console.webui import community_plugin_releases as releases


def _release(repository: str = "https://github.com/acme/demo", version: str = "1.2.3") -> dict[str, str]:
    return {
        "repository": repository,
        "version": version,
        "tag": f"v{version}",
        "commit": "a" * 40,
    }


def _document(release: dict[str, str] | None = None) -> dict:
    return {"schema_version": 2, "plugins": {"demo": release or _release()}}


def test_parse_latest_releases_requires_exact_schema_v2_and_valid_commit() -> None:
    parsed = releases.parse_latest_releases_document(_document())
    assert parsed["demo"]["version"] == "1.2.3"

    with pytest.raises(releases.CommunityReleaseError):
        releases.parse_latest_releases_document({"schema_version": 1, "plugins": {}})
    invalid_sha = _document({**_release(), "commit": "not-a-commit"})
    with pytest.raises(releases.CommunityReleaseError):
        releases.parse_latest_releases_document(invalid_sha)
    mismatched_tag = _document({**_release(), "tag": "v2.0.0"})
    with pytest.raises(releases.CommunityReleaseError):
        releases.parse_latest_releases_document(mismatched_tag)
    with pytest.raises(releases.CommunityReleaseError):
        releases.parse_latest_releases_document({**_document(), "unexpected": True})


def test_latest_releases_url_uses_results_branch_contract() -> None:
    assert (
        releases.LATEST_RELEASES_URL
        == "https://raw.githubusercontent.com/PallasBot/community-plugin-index/results/latest-releases.json"
    )


@pytest.mark.asyncio
async def test_release_fetch_disables_redirects_and_rejects_content_length_over_limit(monkeypatch) -> None:
    options: dict[str, object] = {}

    class FakeResponse:
        headers = {"content-length": str(releases.MAX_LATEST_RELEASES_BYTES + 1)}
        status_code = 200

        def raise_for_status(self):
            return None

        async def aiter_bytes(self, *, chunk_size):
            pytest.fail("oversized Content-Length must be rejected before reading the body")

    class FakeClient:
        def __init__(self, **kwargs):
            options.update(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        @asynccontextmanager
        async def stream(self, _method, _url):
            yield FakeResponse()

    monkeypatch.setattr(releases.httpx, "AsyncClient", FakeClient)

    with pytest.raises(releases.CommunityReleaseError):
        await releases.fetch_latest_releases()

    assert options["follow_redirects"] is False


@pytest.mark.asyncio
async def test_release_fetch_rejects_streamed_body_over_limit(monkeypatch) -> None:
    payload = b" " * (releases.MAX_LATEST_RELEASES_BYTES + 1) + b'{"schema_version":2,"plugins":{}}'

    class FakeResponse:
        headers = {}
        status_code = 200

        def raise_for_status(self):
            return None

        async def aiter_bytes(self, *, chunk_size):
            for offset in range(0, len(payload), chunk_size):
                yield payload[offset : offset + chunk_size]

    class FakeClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        @asynccontextmanager
        async def stream(self, _method, _url):
            yield FakeResponse()

    monkeypatch.setattr(releases.httpx, "AsyncClient", FakeClient)

    with pytest.raises(releases.CommunityReleaseError):
        await releases.fetch_latest_releases()


@pytest.mark.asyncio
async def test_release_fetch_rejects_redirect_response(monkeypatch) -> None:
    class FakeResponse:
        status_code = 302
        headers = {}

        def raise_for_status(self):
            pytest.fail("redirect responses must be rejected before status handling")

    class FakeClient:
        def __init__(self, **kwargs):
            assert kwargs["follow_redirects"] is False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        @asynccontextmanager
        async def stream(self, _method, _url):
            yield FakeResponse()

    monkeypatch.setattr(releases.httpx, "AsyncClient", FakeClient)

    with pytest.raises(releases.CommunityReleaseError, match="redirects"):
        await releases.fetch_latest_releases()


def test_release_overlay_requires_matching_repository_and_preserves_existing_version() -> None:
    plugins = [
        {
            "plugin_id": "demo",
            "repository_url": "https://github.com/acme/demo.git",
            "ref": "main",
            "version": "0.9.0",
        },
        {
            "plugin_id": "other",
            "repository_url": "https://github.com/acme/other",
            "version": "0.8.0",
        },
    ]
    release_map = {"demo": _release(repository="https://github.com/someone-else/demo")}

    result = releases.apply_latest_release_versions(plugins, release_map)

    assert result[0]["version"] == "0.9.0"
    assert result[1]["version"] == "0.8.0"
    assert plugins[0]["repository_url"] == "https://github.com/acme/demo.git"
    assert plugins[0]["ref"] == "main"


def test_release_overlay_rejects_version_below_index_baseline() -> None:
    entry = {
        "plugin_id": "demo",
        "repository_url": "https://github.com/acme/demo",
        "version": "2.0.0",
    }
    old_release = _release(version="1.9.9")

    result = releases.apply_latest_release_versions([entry], {"demo": old_release})

    assert result[0]["version"] == "2.0.0"


@pytest.mark.asyncio
async def test_failed_refresh_keeps_last_valid_same_source_snapshot(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(releases, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(releases, "_refresh_generation", 0)
    monkeypatch.setattr(releases, "_last_started_ns", 0)

    async def valid_fetch():
        return releases.parse_latest_releases_document(_document())

    monkeypatch.setattr(releases, "fetch_latest_releases", valid_fetch)
    previous = await releases.refresh_latest_releases()

    async def invalid_fetch():
        invalid = _document({**_release(), "commit": "not-a-commit"})
        return releases.parse_latest_releases_document(invalid)

    monkeypatch.setattr(releases, "fetch_latest_releases", invalid_fetch)

    assert await releases.refresh_latest_releases() == previous
    assert releases.load_cached_latest_releases() == previous


@pytest.mark.asyncio
async def test_cache_from_another_source_is_not_used_on_refresh_failure(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(releases, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(releases, "_refresh_generation", 0)
    monkeypatch.setattr(releases, "_last_started_ns", 0)

    async def valid_fetch():
        return releases.parse_latest_releases_document(_document())

    monkeypatch.setattr(releases, "fetch_latest_releases", valid_fetch)
    await releases.refresh_latest_releases()
    cache_path = tmp_path / releases.LATEST_RELEASES_CACHE_REL
    cache = json.loads(cache_path.read_text(encoding="utf-8"))
    cache["source"] = "https://private.example/releases.json"
    cache_path.write_text(json.dumps(cache), encoding="utf-8")

    async def failed_fetch():
        raise releases.CommunityReleaseError("unavailable")

    monkeypatch.setattr(releases, "fetch_latest_releases", failed_fetch)

    assert await releases.refresh_latest_releases() == {}
    assert releases.load_cached_latest_releases() == {}


@pytest.mark.asyncio
async def test_older_concurrent_refresh_cannot_overwrite_newer_snapshot(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(releases, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(releases, "_refresh_generation", 0)
    monkeypatch.setattr(releases, "_last_started_ns", 0)
    old_started = asyncio.Event()
    release_old = asyncio.Event()
    request_count = 0
    newer = releases.parse_latest_releases_document(_document(_release(version="2.0.0")))
    older = releases.parse_latest_releases_document(_document(_release(version="1.0.0")))

    async def fetch():
        nonlocal request_count
        request_count += 1
        if request_count == 1:
            old_started.set()
            await release_old.wait()
            return older
        return newer

    monkeypatch.setattr(releases, "fetch_latest_releases", fetch)
    old_task = asyncio.create_task(releases.refresh_latest_releases())
    await old_started.wait()
    assert await releases.refresh_latest_releases() == newer
    release_old.set()

    assert await old_task == newer
    assert releases.load_cached_latest_releases() == newer


def test_empty_release_snapshot_does_not_remove_index_version() -> None:
    entry = {"plugin_id": "demo", "repository_url": "https://github.com/acme/demo", "version": "0.9.0"}

    assert releases.apply_latest_release_versions([entry], {}) == [entry]


@pytest.mark.asyncio
async def test_expired_release_cache_is_refreshed_in_background(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(releases, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(releases, "_refresh_generation", 0)
    monkeypatch.setattr(releases, "_last_started_ns", 0)
    monkeypatch.setattr(releases, "_refresh_task", None)

    old = releases.parse_latest_releases_document(_document(_release(version="1.0.0")))
    new = releases.parse_latest_releases_document(_document(_release(version="2.0.0")))

    async def fetch_old():
        return old

    monkeypatch.setattr(releases, "fetch_latest_releases", fetch_old)
    await releases.refresh_latest_releases()
    cache_path = tmp_path / releases.LATEST_RELEASES_CACHE_REL
    cache = json.loads(cache_path.read_text(encoding="utf-8"))
    cache["fetched_at_ns"] = 1
    cache_path.write_text(json.dumps(cache), encoding="utf-8")

    async def fetch_new():
        return new

    monkeypatch.setattr(releases, "fetch_latest_releases", fetch_new)
    releases.schedule_latest_releases_refresh()
    assert releases._refresh_task is not None
    await releases._refresh_task

    assert releases.load_cached_latest_releases() == new


@pytest.mark.asyncio
async def test_corrupt_utf8_snapshot_does_not_break_store_and_is_rebuilt(monkeypatch, tmp_path) -> None:
    from pallas.console.webui import community_plugin_registry as registry

    cache = tmp_path / "latest-releases.json"
    cache.write_bytes(b"\xff")
    fallback = {"plugin_id": "demo", "version": "1.0.0", "repository_url": "https://github.com/acme/demo"}

    async def fake_index(**_kwargs):
        return {"plugins": [fallback]}

    async def fetch_latest_releases():
        return {"demo": _release()}

    monkeypatch.setattr(releases, "_cache_path", lambda: cache)
    monkeypatch.setattr(releases, "_refresh_task", None)
    monkeypatch.setattr(releases, "fetch_latest_releases", fetch_latest_releases)
    monkeypatch.setattr(registry, "load_community_plugin_index_safe", fake_index)
    monkeypatch.setattr(registry, "is_official_community_index", lambda _index: True)
    monkeypatch.setattr(registry, "build_community_plugin_row", lambda entry, **_kwargs: entry)

    store = await registry.build_community_plugin_store()
    assert store["plugins"][0]["version"] == "1.0.0"

    assert releases._refresh_task is not None
    await releases._refresh_task
    assert releases.load_cached_latest_releases()["demo"]["version"] == "1.2.3"
    store = await registry.build_community_plugin_store()
    assert store["plugins"][0]["version"] == "1.2.3"


@pytest.mark.asyncio
async def test_community_registry_rechecks_local_head_against_cached_remote(monkeypatch):
    from pallas.console.webui import community_plugin_registry as registry
    from pallas.console.webui import plugin_update_snapshot as snapshot

    entry = {"plugin_id": "demo", "repository_url": "https://github.com/acme/demo"}
    monkeypatch.setattr(registry, "load_community_plugin_index_safe", AsyncMock(return_value={"plugins": [entry]}))
    monkeypatch.setattr(registry, "is_official_community_index", lambda _index: False)
    monkeypatch.setattr(snapshot, "load_snapshot", dict)
    monkeypatch.setattr(
        registry,
        "build_community_plugin_row",
        lambda *_a, **_kw: {
            "plugin_id": "demo",
            "local_installed": True,
            "installed_ref": "a" * 12,
            "latest_ref": "b" * 12,
            "has_update": True,
        },
    )
    monkeypatch.setattr(
        "pallas.console.webui.plugin_store_assets.apply_asset_snapshot_to_rows", lambda _kind, rows: rows
    )
    head = "a" * 40

    async def local_head(_pid):
        return head

    monkeypatch.setattr(snapshot, "community_local_head", local_head)
    assert (await registry.build_community_plugin_store())["plugins"][0]["has_update"] is True
    head = "b" * 40
    row = (await registry.build_community_plugin_store())["plugins"][0]
    assert row["installed_ref"] == "b" * 12
    assert row["has_update"] is False

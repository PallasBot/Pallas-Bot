from __future__ import annotations

import asyncio
import json

import pytest

from pallas.console.webui import community_plugin_index


@pytest.mark.asyncio
async def test_remote_community_index_is_cached_for_offline_fallback(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(community_plugin_index, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(community_plugin_index, "community_plugin_index_url", lambda: "https://example.test/index.json")

    async def fake_fetch(_url: str):
        return (
            "url:https://example.test/index.json",
            {"version": 2, "updated_at": "2026-08-11", "description": "test"},
            [{"plugin_id": "memes", "name": "Memes", "repository_url": "https://example.test/memes.git"}],
        )

    monkeypatch.setattr(community_plugin_index, "fetch_index_from_url", fake_fetch)

    result = await community_plugin_index.load_community_plugin_index(force_refresh=True)

    cached = json.loads((tmp_path / "data/pallas_config/community_plugin_index.json").read_text(encoding="utf-8"))
    assert result["source"] == "url:https://example.test/index.json"
    assert result["origin_source"] is None
    assert cached["version"] == 2
    assert cached["plugins"][0]["id"] == "memes"
    assert "_cache_source" not in cached


@pytest.mark.asyncio
async def test_local_community_index_returns_without_waiting_for_remote_refresh(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(community_plugin_index, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(community_plugin_index, "community_plugin_index_url", lambda: "https://example.test/index.json")
    local_index = tmp_path / "data/pallas_config/community_plugin_index.json"
    local_index.parent.mkdir(parents=True)
    local_index.write_text(
        json.dumps({
            "version": 1,
            "plugins": [
                {
                    "id": "cached",
                    "name": "Cached",
                    "repository": "https://example.test/cached.git",
                }
            ],
        }),
        encoding="utf-8",
    )

    remote_started = asyncio.Event()
    release_remote = asyncio.Event()

    async def fake_fetch(_url: str):
        remote_started.set()
        await release_remote.wait()
        return (
            "url:https://example.test/index.json",
            {"version": 2},
            [{"plugin_id": "fresh", "name": "Fresh", "repository_url": "https://example.test/fresh.git"}],
        )

    monkeypatch.setattr(community_plugin_index, "fetch_index_from_url", fake_fetch)

    result = await asyncio.wait_for(community_plugin_index.load_community_plugin_index(), timeout=0.05)

    assert result["source"] == "file:data/pallas_config/community_plugin_index.json"
    assert result["origin_source"] is None
    assert [plugin["plugin_id"] for plugin in result["plugins"]] == ["cached"]
    await asyncio.wait_for(remote_started.wait(), timeout=0.05)
    release_remote.set()
    await asyncio.sleep(0)


def test_normalize_and_cache_preserve_index_version(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(community_plugin_index, "PROJECT_ROOT", tmp_path)
    entry = community_plugin_index.normalize_index_entry(
        {"id": "demo", "repository": "https://example.test/demo", "version": "2.3.4"},
    )
    assert entry["version"] == "2.3.4"

    community_plugin_index.cache_community_plugin_index({}, [entry])

    cached = json.loads((tmp_path / community_plugin_index.LOCAL_INDEX_REL).read_text(encoding="utf-8"))
    assert cached["plugins"][0]["version"] == "2.3.4"
    assert community_plugin_index.normalize_index_entry(cached["plugins"][0])["version"] == "2.3.4"


def test_normalize_old_index_entry_has_nullable_version():
    entry = community_plugin_index.normalize_index_entry(
        {"id": "demo", "repository": "https://example.test/demo"},
    )

    assert entry["version"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cache_source", "configured_url", "expected_official"),
    [
        (
            "official_default",
            "https://raw.githubusercontent.com/PallasBot/community-plugin-index/main/index.json",
            True,
        ),
        (None, "https://private.example/index.json", False),
        (
            None,
            "https://raw.githubusercontent.com/PallasBot/community-plugin-index/main/index.json",
            False,
        ),
        (
            "url:https://private.example/index.json",
            "https://raw.githubusercontent.com/PallasBot/community-plugin-index/main/index.json",
            False,
        ),
        (
            "official_default",
            "https://private.example/index.json",
            False,
        ),
    ],
)
async def test_cached_index_provenance_gates_official_release_overlay(
    tmp_path,
    monkeypatch,
    cache_source,
    configured_url,
    expected_official,
) -> None:
    monkeypatch.setattr(community_plugin_index, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(community_plugin_index, "community_plugin_index_url", lambda: configured_url)
    monkeypatch.setattr(community_plugin_index.asyncio, "create_task", lambda coro: coro.close())
    local_index = tmp_path / community_plugin_index.LOCAL_INDEX_REL
    local_index.parent.mkdir(parents=True)
    payload = {
        "version": 1,
        "plugins": [{"id": "demo", "repository": "https://github.com/acme/demo"}],
    }
    if cache_source is not None:
        payload["_cache_source"] = cache_source
    local_index.write_text(json.dumps(payload), encoding="utf-8")

    index = await community_plugin_index.load_community_plugin_index()

    expected_origin = community_plugin_index.OFFICIAL_INDEX_CACHE_SOURCE if cache_source == "official_default" else None
    assert index["origin_source"] == expected_origin
    assert community_plugin_index.is_official_community_index(index) is expected_official


def test_private_index_url_credentials_are_not_written_to_cache(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(community_plugin_index, "PROJECT_ROOT", tmp_path)
    secret_url = "https://user:secret@example.test/index.json"
    entry = community_plugin_index.normalize_index_entry(
        {"id": "demo", "repository": "https://github.com/acme/demo"},
    )

    community_plugin_index.cache_community_plugin_index(
        {},
        [entry],
        source=f"url:{secret_url}",
    )

    cached_text = (tmp_path / community_plugin_index.LOCAL_INDEX_REL).read_text(encoding="utf-8")
    cached = json.loads(cached_text)
    assert secret_url not in cached_text
    assert "_cache_source" not in cached


@pytest.mark.asyncio
async def test_official_index_cache_persists_only_official_source_marker(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(community_plugin_index, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(
        community_plugin_index,
        "community_plugin_index_url",
        lambda: community_plugin_index.DEFAULT_COMMUNITY_PLUGIN_INDEX_URL,
    )

    async def fake_fetch(_url: str):
        return (
            f"url:{community_plugin_index.DEFAULT_COMMUNITY_PLUGIN_INDEX_URL}",
            {},
            [{"plugin_id": "demo", "repository_url": "https://github.com/acme/demo"}],
        )

    monkeypatch.setattr(community_plugin_index, "fetch_index_from_url", fake_fetch)

    result = await community_plugin_index.refresh_community_plugin_index()
    cached = json.loads((tmp_path / community_plugin_index.LOCAL_INDEX_REL).read_text(encoding="utf-8"))

    assert result["source"] == f"url:{community_plugin_index.DEFAULT_COMMUNITY_PLUGIN_INDEX_URL}"
    assert result["origin_source"] == community_plugin_index.OFFICIAL_INDEX_CACHE_SOURCE
    assert cached["_cache_source"] == community_plugin_index.OFFICIAL_INDEX_CACHE_SOURCE


@pytest.mark.asyncio
async def test_official_index_fetch_disables_redirects(monkeypatch) -> None:
    client_options: dict[str, object] = {}

    class FakeResponse:
        url = community_plugin_index.DEFAULT_COMMUNITY_PLUGIN_INDEX_URL
        status_code = 302

        def raise_for_status(self):
            import httpx

            raise httpx.HTTPError("redirect response")

    class FakeClient:
        def __init__(self, **kwargs):
            client_options.update(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, _url):
            return FakeResponse()

    monkeypatch.setattr(community_plugin_index.httpx, "AsyncClient", FakeClient)

    with pytest.raises(community_plugin_index.CommunityIndexError):
        await community_plugin_index.fetch_index_from_url(community_plugin_index.DEFAULT_COMMUNITY_PLUGIN_INDEX_URL)

    assert client_options["follow_redirects"] is False


@pytest.mark.asyncio
async def test_official_index_fetch_rejects_cross_origin_final_url(monkeypatch) -> None:
    class FakeResponse:
        url = "https://example.test/index.json"
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {"plugins": []}

    class FakeClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, _url):
            return FakeResponse()

    monkeypatch.setattr(community_plugin_index.httpx, "AsyncClient", FakeClient)

    with pytest.raises(community_plugin_index.CommunityIndexError, match="最终地址"):
        await community_plugin_index.fetch_index_from_url(community_plugin_index.DEFAULT_COMMUNITY_PLUGIN_INDEX_URL)

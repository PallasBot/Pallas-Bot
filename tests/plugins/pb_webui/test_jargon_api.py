from __future__ import annotations

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from packages.pb_webui import extended_api as mod
from packages.pb_webui.config import Config
from pallas.product.jargon import clear_jargon_cache_for_tests


@pytest.fixture(autouse=True)
def _jargon_tmp_store(monkeypatch, tmp_path):
    monkeypatch.setenv("PALLAS_JARGON_PATH", str(tmp_path / "jargon.json"))
    monkeypatch.setenv("PALLAS_SHARING_GROUPS_PATH", str(tmp_path / "sharing_groups.json"))
    clear_jargon_cache_for_tests()
    yield
    clear_jargon_cache_for_tests()


def _build_app(monkeypatch) -> FastAPI:
    monkeypatch.setattr(mod, "_check_pallas_write_token", lambda *args, **kwargs: None)
    monkeypatch.setattr(mod, "_require_pallas_token_configured", lambda *args, **kwargs: None)
    monkeypatch.setattr(mod, "ensure_console_metrics_hooks", lambda: None)
    app = FastAPI()
    mod.register_extended_api(app, api_base="/pallas/api", plugin_config=Config())
    return app


@pytest.mark.asyncio
async def test_jargon_api_crud_and_review(monkeypatch) -> None:
    app = _build_app(monkeypatch)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        created = await client.post(
            "/pallas/api/jargon",
            json={"group_id": 100, "term": "xswl", "meaning": "笑死我了", "status": "pending"},
        )
        assert created.status_code == 200, created.text
        item = created.json()["data"]
        entry_id = item["entry_id"]
        assert item["status"] == "pending"

        duplicate = await client.post(
            "/pallas/api/jargon",
            json={"group_id": 100, "term": "XSWL", "meaning": "重复"},
        )
        assert duplicate.status_code == 409

        listed = await client.get("/pallas/api/jargon", params={"group_id": 100, "status": "pending"})
        assert listed.status_code == 200, listed.text
        assert listed.json()["data"]["count"] == 1

        updated = await client.put(
            f"/pallas/api/jargon/{entry_id}",
            json={"revision": 1, "status": "active", "meaning": "笑死我了"},
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["data"]["status"] == "active"
        assert updated.json()["data"]["revision"] == 2

        conflict = await client.put(
            f"/pallas/api/jargon/{entry_id}",
            json={"revision": 1, "status": "rejected"},
        )
        assert conflict.status_code == 409

        deleted = await client.delete(f"/pallas/api/jargon/{entry_id}", params={"revision": 2})
        assert deleted.status_code == 200, deleted.text
        missing = await client.get(f"/pallas/api/jargon/{entry_id}")
        assert missing.status_code == 404

from __future__ import annotations

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from packages.pb_webui import extended_api as mod
from packages.pb_webui.config import Config
from pallas.product.sharing_groups import clear_sharing_groups_cache


@pytest.fixture(autouse=True)
def _sharing_groups_tmp_store(monkeypatch, tmp_path):
    monkeypatch.setenv("PALLAS_SHARING_GROUPS_PATH", str(tmp_path / "sharing_groups.json"))
    clear_sharing_groups_cache()
    yield
    clear_sharing_groups_cache()


def _build_app(monkeypatch) -> FastAPI:
    monkeypatch.setattr(mod, "_check_pallas_write_token", lambda *args, **kwargs: None)
    monkeypatch.setattr(mod, "_require_pallas_token_configured", lambda *args, **kwargs: None)
    monkeypatch.setattr(mod, "ensure_console_metrics_hooks", lambda: None)
    app = FastAPI()
    mod.register_extended_api(app, api_base="/pallas/api", plugin_config=Config())
    return app


async def _client(monkeypatch):
    app = _build_app(monkeypatch)
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.mark.asyncio
async def test_sharing_groups_crud_and_resolve_api(monkeypatch) -> None:
    async with await _client(monkeypatch) as client:
        empty = await client.get("/pallas/api/sharing-groups")
        assert empty.status_code == 200, empty.text
        assert empty.json()["data"]["items"] == []
        assert empty.json()["data"]["capabilities"] == [
            {"id": "corpus", "label": "接话语料"},
            {"id": "jargon", "label": "黑话"},
            {"id": "memory", "label": "群记忆"},
        ]

        created = await client.post(
            "/pallas/api/sharing-groups",
            json={
                "name": "测试群组",
                "member_group_ids": [200, 100],
                "capabilities": {"corpus": True},
            },
        )
        assert created.status_code == 200, created.text
        item = created.json()["data"]
        group_id = item["group_id"]
        assert item["revision"] == 1
        assert item["member_group_ids"] == [100, 200]

        listed = await client.get("/pallas/api/sharing-groups")
        assert listed.json()["data"]["count"] == 1

        resolved = await client.get(
            "/pallas/api/sharing-groups/resolve",
            params={"group_id": 100, "capability": "corpus"},
        )
        assert resolved.status_code == 200, resolved.text
        assert resolved.json()["data"]["member_group_ids"] == [100, 200]

        conflict = await client.put(
            f"/pallas/api/sharing-groups/{group_id}",
            json={
                "revision": 99,
                "name": "测试群组",
                "member_group_ids": [100],
                "capabilities": {"corpus": True},
            },
        )
        assert conflict.status_code == 409

        updated = await client.put(
            f"/pallas/api/sharing-groups/{group_id}",
            json={
                "revision": 1,
                "name": "测试群组 2",
                "enabled": False,
                "member_group_ids": [100],
                "capabilities": {"corpus": True},
            },
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["data"]["revision"] == 2
        assert updated.json()["data"]["enabled"] is False

        resolved_disabled = await client.get(
            "/pallas/api/sharing-groups/resolve",
            params={"group_id": 100, "capability": "corpus"},
        )
        assert resolved_disabled.json()["data"]["member_group_ids"] == [100]

        deleted = await client.delete(
            f"/pallas/api/sharing-groups/{group_id}",
            params={"revision": 2},
        )
        assert deleted.status_code == 200, deleted.text
        assert deleted.json()["data"] == {"deleted": True, "group_id": group_id}

        missing = await client.get(f"/pallas/api/sharing-groups/{group_id}")
        assert missing.status_code == 404


@pytest.mark.asyncio
async def test_sharing_groups_api_rejects_invalid_payloads(monkeypatch) -> None:
    async with await _client(monkeypatch) as client:
        duplicate = await client.post(
            "/pallas/api/sharing-groups",
            json={"name": "重复", "member_group_ids": [100, 100]},
        )
        assert duplicate.status_code == 400
        unknown = await client.post(
            "/pallas/api/sharing-groups",
            json={"name": "未知能力", "capabilities": {"nope": True}},
        )
        assert unknown.status_code == 400
        bad_resolve = await client.get(
            "/pallas/api/sharing-groups/resolve",
            params={"group_id": 100, "capability": "nope"},
        )
        assert bad_resolve.status_code == 400

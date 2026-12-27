"""Explicit console term appends use the same scoped lock as chat commands."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import APIRouter, FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient


@pytest.mark.asyncio
async def test_console_scrub_append_is_scoped_locked_and_validated(webui_modules, monkeypatch):
    from packages.pb_webui import instances_configs_api
    from pallas.core.foundation import db
    from pallas.product.message_scrub import group_extra, terms

    class Repo:
        def __init__(self, words):
            self.words = words

        async def get(self, key_id, *, ignore_cache=False):
            assert ignore_cache
            await asyncio.sleep(0)
            return SimpleNamespace(message_scrub_extra=self.words[:])

        async def upsert_field(self, key_id, field, value):
            assert field == "message_scrub_extra"
            await asyncio.sleep(0)
            self.words = value[:]

    bot_repo = Repo(["Existing"])
    group_repo = Repo(["GroupOnly"])
    monkeypatch.setattr(db, "make_bot_config_repository", lambda: bot_repo)
    monkeypatch.setattr(db, "make_group_config_repository", lambda: group_repo)

    def auth(_config, *, x_pallas_token, token):
        if x_pallas_token != "test-token":
            raise HTTPException(status_code=401, detail="Invalid token")

    monkeypatch.setattr(instances_configs_api, "check_pallas_write_token", auth)
    router = APIRouter()
    instances_configs_api.register_instances_configs_router(router, x="/pallas/api", plugin_config=SimpleNamespace())
    app = FastAPI()
    app.include_router(router)
    path = "/pallas/api/inbound-filter/terms/append"
    scope_id = 938655
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:

            async def append(word, scope="bot", **fields):
                return await client.post(
                    path,
                    json={"scope": scope, "id": scope_id, "word": word, **fields},
                    headers={"X-Pallas-Token": "test-token"},
                )

            denied = await client.post(path, json={"scope": "bot", "id": scope_id, "word": "denied"})
            assert denied.status_code == 401
            assert bot_repo.words == ["Existing"]
            for invalid in ("", "   ", "x" * 65, 123):
                assert (await append(invalid)).status_code == 422
            assert (await append("bad", scope="global")).status_code == 422
            assert (await append("bad", id=0)).status_code == 422
            assert (await append("bad", id=True)).status_code == 422

            # WebUI and native commands may append simultaneously to the same scope.
            results = await asyncio.gather(append(" New "), terms.add_bot_scrub_word(scope_id, "Command"))
            assert results[0].json()["data"]["added"] is True
            assert results[1][0] is True
            assert set(bot_repo.words) == {"Existing", "New", "Command"}
            assert group_repo.words == ["GroupOnly"]
            assert group_extra.bot_scrub_extra_hits(bot_id=scope_id, plain_text="command", raw_message="")
            assert (await append("new")).json() == {"ok": True, "data": {"added": False, "count": 3}}
            assert (await append("New", scope="group")).json() == {"ok": True, "data": {"added": True, "count": 2}}
            assert group_extra.group_scrub_extra_hits(group_id=scope_id, plain_text="new", raw_message="")
            assert not group_extra.group_scrub_extra_hits(group_id=scope_id, plain_text="command", raw_message="")

            bot_repo.words = [f"term-{n}" for n in range(200)]
            assert (await append("TERM-5")).json()["data"] == {"added": False, "count": 200}
            assert (await append("new-at-capacity")).status_code == 400
            assert len(bot_repo.words) == 200
    finally:
        group_extra.reset_bot_scrub_snapshot()
        group_extra.reset_group_scrub_snapshot()

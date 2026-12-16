from __future__ import annotations

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from packages.pb_webui.config import Config
from packages.pb_webui.llm_ops_api import register_llm_ops_router
from pallas.product.llm import repeater_semantic_style as mod


@pytest.fixture(autouse=True)
def _semantic_style_tmp_store(monkeypatch, tmp_path):
    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    mod.clear_semantic_style_cache_for_tests()
    yield
    mod.clear_semantic_style_cache_for_tests()


def _example() -> mod.SemanticStyleExample:
    return mod.SemanticStyleExample(
        example_id="42:101:100",
        created_at=100,
        bot_id=100,
        group_id=42,
        scene="group_chat",
        trigger_text="今天好热",
        reply_text="确实",
        label=mod.SemanticStyleLabel(
            interaction_actions=["agree"],
            semantic_relations=["agree"],
            intensity="soft",
            forms=["short"],
            is_reply_pair=True,
            transferable=True,
        ),
        source_kind="human_pair",
        trigger_user_id=11,
        reply_user_id=12,
        pair_relation="quoted",
        behavior_strategy=mod.BehaviorStrategy(
            scene="日常闲聊",
            action="顺着接一句",
            outcome="保持互动",
            learning_type="observed",
            count=1,
        ),
    )


def _app(checked: list[bool] | None = None) -> FastAPI:
    def check_write_token(*_args, **_kwargs) -> None:
        if checked is not None:
            checked.append(True)

    app = FastAPI()
    register_llm_ops_router(
        app.router,
        x="/pallas/api",
        plugin_config=Config(),
        check_write_token=check_write_token,
    )
    return app


@pytest.mark.asyncio
async def test_semantic_style_learning_groups_and_edit_delete_api() -> None:
    mod.persist_semantic_style_examples([_example()])
    checked: list[bool] = []
    app = _app(checked)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        groups = await client.get(
            "/pallas/api/common-config/llm/persona/semantic-style-groups",
            params={"query": "今天好热", "limit": 10},
        )
        assert groups.status_code == 200, groups.text
        data = groups.json()["data"]
        assert data["total"] == 1
        item = data["items"][0]
        assert item["bot_id"] == 100
        assert item["group_id"] == 42
        assert item["sample_count"] == 1
        assert item["behavior_strategies"][0]["action"] == "顺着接一句"

        updated = await client.put(
            "/pallas/api/common-config/llm/persona/semantic-style-examples/42:101:100",
            json={
                "bot_id": 100,
                "group_id": 42,
                "scene": "group_chat",
                "trigger_text": "新前句",
                "reply_text": "新接话",
            },
        )
        assert updated.status_code == 200, updated.text
        updated_data = updated.json()["data"]
        assert updated_data["example_id"] == "42:101:100"
        assert updated_data["trigger_text"] == "新前句"
        assert updated_data["reply_text"] == "新接话"

        missing = await client.put(
            "/pallas/api/common-config/llm/persona/semantic-style-examples/missing",
            json={
                "bot_id": 100,
                "group_id": 42,
                "scene": "group_chat",
                "trigger_text": "前句",
                "reply_text": "接话",
            },
        )
        assert missing.status_code == 404

        deleted = await client.delete(
            "/pallas/api/common-config/llm/persona/semantic-style-examples/42:101:100",
            params={"bot_id": 100, "group_id": 42, "scene": "group_chat"},
        )
        assert deleted.status_code == 200, deleted.text
        assert deleted.json()["data"] == {"deleted": True, "example_id": "42:101:100"}

        deleted_again = await client.delete(
            "/pallas/api/common-config/llm/persona/semantic-style-examples/42:101:100",
            params={"bot_id": 100, "group_id": 42, "scene": "group_chat"},
        )
        assert deleted_again.status_code == 404

    assert checked == [True, True, True, True]


@pytest.mark.asyncio
async def test_semantic_style_example_update_rejects_blank_text() -> None:
    app = _app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.put(
            "/pallas/api/common-config/llm/persona/semantic-style-examples/42:101:100",
            json={
                "bot_id": 100,
                "group_id": 42,
                "scene": "group_chat",
                "trigger_text": "前句",
                "reply_text": "   ",
            },
        )
    assert response.status_code == 422

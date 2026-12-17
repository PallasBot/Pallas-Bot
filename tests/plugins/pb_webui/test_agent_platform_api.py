from __future__ import annotations

import pytest
from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.testclient import TestClient

from packages.pb_webui.agent_platform_api import register_agent_platform_router


def _client(check_write_token=lambda *_args, **_kwargs: None) -> TestClient:
    app = FastAPI()
    router = APIRouter()
    register_agent_platform_router(
        router,
        x="/pallas/api",
        plugin_config=object(),
        check_write_token=check_write_token,
    )
    app.include_router(router)
    return TestClient(app)


def test_observation_review_is_scoped_and_versioned(monkeypatch, tmp_path):
    from pallas.product.llm.memory import observation, person_facts

    monkeypatch.setattr(observation, "_data_dir", lambda: tmp_path)
    monkeypatch.setattr(observation, "contains_jargon", lambda *_: False)
    monkeypatch.setattr(person_facts, "_store_path", lambda: tmp_path / "facts.json")
    row = observation.observe((1, 2), 3, "喜欢猫", [{"user": 3, "text": "我喜欢猫", "time": 1}])
    client = _client()
    url = "/pallas/api/llm/agent-platform/observations"
    assert client.get(url + "?bot_id=1&group_id=4").json()["data"] == []
    body = {"bot_id": 1, "group_id": 2, "id": row["id"], "version": row["version"], "action": "confirm"}
    assert client.post(url, json={**body, "group_id": 4}).status_code == 409
    assert client.post(url, json=body).status_code == 200
    assert client.post(url, json=body).status_code == 409
    (fact,) = person_facts.list_person_facts(bot_id=1, group_id=2, user_id=3)
    person_facts.correct_person_fact(fact.fact_id, "喜欢狗")
    assert client.get(url + "?bot_id=1&group_id=2").json()["data"] == []


def test_person_facts_api_lists_saves_and_corrects(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(
        "pallas.product.llm.memory.person_facts._store_path",
        lambda: tmp_path / "person_facts.json",
    )
    client = _client()

    saved = client.post(
        "/pallas/api/llm/agent-platform/person-facts",
        json={"bot_id": 1, "group_id": 2, "user_id": 3, "content": "likes cats"},
    )
    assert saved.status_code == 200
    fact_id = saved.json()["data"]["fact_id"]

    listed = client.get("/pallas/api/llm/agent-platform/person-facts?bot_id=1&group_id=2&user_id=3")
    assert listed.status_code == 200
    assert listed.json()["data"]["items"][0]["content"] == "likes cats"
    assert listed.json()["data"]["supports_correction_preview"] is True

    corrected = client.post(
        "/pallas/api/llm/agent-platform/person-facts/correct",
        json={"fact_id": fact_id, "content": "likes dogs"},
    )
    assert corrected.status_code == 200
    assert corrected.json()["data"]["content"] == "likes dogs"


def test_person_facts_correction_preview_is_read_only_and_scoped(monkeypatch, tmp_path) -> None:
    store_path = tmp_path / "person_facts.json"
    monkeypatch.setattr("pallas.product.llm.memory.person_facts._store_path", lambda: store_path)
    client = _client()
    saved = client.post(
        "/pallas/api/llm/agent-platform/person-facts",
        json={"bot_id": 1, "group_id": 2, "user_id": 3, "content": "likes cats"},
    )
    fact_id = saved.json()["data"]["fact_id"]
    before = store_path.read_bytes()

    preview = client.post(
        "/pallas/api/llm/agent-platform/person-facts/correct",
        json={
            "fact_id": fact_id,
            "content": "likes dogs",
            "preview_only": True,
            "expected_version": 1,
            "bot_id": 1,
            "group_id": 2,
            "user_id": 3,
            "scope": "group",
        },
    )

    assert preview.status_code == 200
    assert preview.json()["data"]["affected_scope_versions"] == [
        {
            "fact_id": fact_id,
            "bot_id": 1,
            "group_id": 2,
            "user_id": 3,
            "scope": "group",
            "from_version": 1,
            "to_version": 2,
            "action": "correct",
        }
    ]
    assert preview.json()["data"]["unknown_ranges"]
    assert "likes cats" not in str(preview.json())
    assert store_path.read_bytes() == before

    denied = _client(lambda *_args, **_kwargs: (_ for _ in ()).throw(HTTPException(status_code=401)))
    unauthorized_preview = denied.post(
        "/pallas/api/llm/agent-platform/person-facts/correct",
        json={"fact_id": fact_id, "content": "likes dogs", "preview_only": True},
    )
    assert unauthorized_preview.status_code == 401
    assert store_path.read_bytes() == before


def test_person_facts_correction_enforces_version_scope_and_nonempty_content(monkeypatch, tmp_path) -> None:
    store_path = tmp_path / "person_facts.json"
    monkeypatch.setattr("pallas.product.llm.memory.person_facts._store_path", lambda: store_path)
    client = _client()
    saved = client.post(
        "/pallas/api/llm/agent-platform/person-facts",
        json={"bot_id": 1, "group_id": 2, "user_id": 3, "content": "likes cats"},
    )
    fact_id = saved.json()["data"]["fact_id"]

    mismatch = client.post(
        "/pallas/api/llm/agent-platform/person-facts/correct",
        json={
            "fact_id": fact_id,
            "content": "likes dogs",
            "bot_id": 1,
            "group_id": 99,
            "user_id": 3,
            "scope": "group",
            "expected_version": 1,
        },
    )
    assert mismatch.status_code == 404

    corrected = client.post(
        "/pallas/api/llm/agent-platform/person-facts/correct",
        json={
            "fact_id": fact_id,
            "content": "likes dogs",
            "bot_id": 1,
            "group_id": 2,
            "user_id": 3,
            "scope": "group",
            "expected_version": 1,
        },
    )
    assert corrected.status_code == 200
    assert corrected.json()["data"]["version"] == 2
    after_correction = store_path.read_bytes()

    stale = client.post(
        "/pallas/api/llm/agent-platform/person-facts/correct",
        json={
            "fact_id": fact_id,
            "content": "likes birds",
            "expected_version": 1,
        },
    )
    assert stale.status_code == 409
    assert store_path.read_bytes() == after_correction

    empty = client.post(
        "/pallas/api/llm/agent-platform/person-facts/correct",
        json={"fact_id": fact_id, "content": "   "},
    )
    assert empty.status_code == 400
    assert store_path.read_bytes() == after_correction

    malformed_preview = client.post(
        "/pallas/api/llm/agent-platform/person-facts/correct",
        json={"fact_id": fact_id, "content": "likes birds", "preview_only": "false"},
    )
    assert malformed_preview.status_code == 400
    partial_scope = client.post(
        "/pallas/api/llm/agent-platform/person-facts/correct",
        json={"fact_id": fact_id, "content": "likes birds", "bot_id": 1},
    )
    assert partial_scope.status_code == 400
    assert store_path.read_bytes() == after_correction


@pytest.mark.parametrize("content", [{"fact": "likes dogs"}, ["likes dogs"], 7, None])
def test_person_facts_correction_rejects_non_string_content(monkeypatch, tmp_path, content) -> None:
    store_path = tmp_path / "person_facts.json"
    monkeypatch.setattr("pallas.product.llm.memory.person_facts._store_path", lambda: store_path)
    client = _client()
    saved = client.post(
        "/pallas/api/llm/agent-platform/person-facts",
        json={"bot_id": 1, "group_id": 2, "user_id": 3, "content": "likes cats"},
    )
    fact_id = saved.json()["data"]["fact_id"]
    before = store_path.read_bytes()

    response = client.post(
        "/pallas/api/llm/agent-platform/person-facts/correct",
        json={"fact_id": fact_id, "content": content},
    )

    assert response.status_code == 400
    assert store_path.read_bytes() == before


@pytest.mark.parametrize(
    ("route", "payload"),
    [
        (
            "/pallas/api/llm/agent-platform/person-facts",
            {"bot_id": 1, "group_id": 2, "user_id": 3, "content": "new fact"},
        ),
        (
            "/pallas/api/llm/agent-platform/person-facts/correct",
            {"fact_id": "missing", "content": "new fact"},
        ),
    ],
)
def test_person_facts_api_preserves_corrupt_store_on_write(monkeypatch, tmp_path, route, payload) -> None:
    store_path = tmp_path / "person_facts.json"
    original = b'{"items": [broken]}'
    store_path.write_bytes(original)
    monkeypatch.setattr("pallas.product.llm.memory.person_facts._store_path", lambda: store_path)

    response = _client().post(route, json=payload)

    assert response.status_code == 400
    assert store_path.read_bytes() == original

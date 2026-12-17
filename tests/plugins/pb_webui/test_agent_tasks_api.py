from __future__ import annotations

import json
import time

import pytest
from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.testclient import TestClient

TASKS = "/pallas/api/llm/agent-platform/tasks"
OVERVIEW = "/pallas/api/llm/agent-platform/overview"


def task_client(check_write_token=lambda *_args, **_kwargs: None) -> TestClient:
    from packages.pb_webui.agent_platform_api import register_agent_platform_router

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


@pytest.fixture
def task_api(monkeypatch, tmp_path):
    path = tmp_path / "tasks.json"
    monkeypatch.setattr("pallas.product.llm.orchestration.task_store._path", lambda: path)
    monkeypatch.setattr("pallas.product.llm.tools.registry.ensure_tools_loaded", lambda: None)
    monkeypatch.setattr("pallas.product.llm.tools.registry.build_tools_catalog_ui", lambda: {"items": []})
    owner = {"name": "sample", "bot_id": 1, "group_id": 2, "user_id": 3}
    rows = [{**owner, "task_id": str(i), "created_at": i} for i in range(51)]
    rows.extend([
        {**owner, "task_id": "failed", "status": "failed"},
        {**owner, "task_id": "running", "status": "running"},
        {**owner, "task_id": "other", "bot_id": 4},
        {**owner, "task_id": "private", "group_id": 0},
        {"name": "historical", "task_id": "legacy", "group_id": 2},
    ])
    path.write_text(json.dumps(rows))
    return task_client(), path


def test_task_scope_counts_before_paging_and_separates_private_and_legacy(task_api):
    client, _ = task_api
    scope = {"bot_id": 1, "group_id": 2}
    summary = client.get(OVERVIEW, params=scope).json()["data"]
    page = client.get(TASKS, params={**scope, "offset": 50, "state": "open"}).json()["data"]
    assert page["scope"] == summary["scope"] == scope
    assert page["task_count"] == summary["task_count"] == 53
    assert page["total"] == page["open_tasks"] == summary["open_tasks"] == 52
    assert page["count"] == len(page["items"]) == 2
    assert {item["task_id"] for item in page["items"]} == {"0", "1"}
    for params, expected in [
        ({**scope, "state": "closed"}, ["failed"]),
        ({"bot_id": 4}, ["other"]),
        ({"group_id": 0}, ["private"]),
    ]:
        result = client.get(TASKS, params=params).json()["data"]
        assert [item["task_id"] for item in result["items"]] == expected
    assert client.get(TASKS, params={"group_id": 2}).json()["data"]["total"] == 54
    assert client.get(TASKS).json()["data"]["total"] == 56
    assert client.get(TASKS, params={"state": "invalid"}).status_code == 422


@pytest.mark.parametrize("name", ["reminder", "task.wait", "task.schedule", "followup"])
def test_pause_freezes_remaining_time_and_resumes_once(task_api, name, monkeypatch):
    from pallas.product.llm.orchestration import task_store

    client, _ = task_api
    now = int(time.time())
    monkeypatch.setattr(task_store.time, "time", lambda: now)
    owner = {"bot_id": 1, "group_id": 2, "user_id": 3}
    task = task_store.create_reminder(**owner, name=name, text="出门", run_at=now + 60)
    body = {**owner, "task_id": task.task_id}
    route = TASKS + "/pause"
    assert client.post(route, json={**body, "user_id": 4, "paused": True}).status_code == 404
    assert client.post(route, json={**body, "paused": True}).json()["data"]["status"] == "paused"
    assert client.post(route, json={**body, "paused": True}).status_code == 404
    now += 100000
    assert task_store.claim_due_wake(now=now) is None
    page = client.get(TASKS, params={"state": "open"}).json()["data"]
    assert page["items"][0]["remaining_sec"] == 60
    resumed = client.post(route, json={**body, "paused": False}).json()["data"]
    assert resumed["run_at"] == now + 60
    assert resumed["expires_at"] == now + 60 + 86400
    assert task_store.claim_due_wake(now=now + 59) is None
    assert task_store.claim_due_wake(now=now + 60).task_id == task.task_id
    assert client.post(route, json={**body, "paused": True}).status_code == 404
    assert task_store.claim_due_wake(now=now + 61) is None


def test_active_research_progress_is_scoped_and_excludes_evidence(task_api, monkeypatch, tmp_path):
    from pallas.product.llm.tools import background_store
    from pallas.product.llm.tools.context import ToolInvokeContext

    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    client, _ = task_api
    task = background_store.create_background_tool_task(
        tool_name="agent.delegate",
        arguments={"goal": "秘密", "steps": ["甲", "乙"]},
        context=ToolInvokeContext(1, None, 3),
        max_execution_ms=31000,
    )
    running = background_store.mark_background_tool_task_running(task["task_id"])
    background_store.save_research_progress(
        running, [{"step": 1, "status": "completed", "tools": ["time.now"], "evidence": "秘密"}]
    )
    data = client.get(TASKS, params={"bot_id": 1, "group_id": 0}).json()["data"]
    assert "秘密" not in str(data)
    assert data["research"][0]["statuses"] == ["completed", "pending"]
    for scope in ({"bot_id": 2}, {"group_id": 2}, {"state": "closed"}):
        assert not client.get(TASKS, params=scope).json()["data"].get("research")


def test_task_cancel_requires_matching_owner_and_open_state(task_api):
    client, _ = task_api
    route = TASKS + "/cancel"
    body = {"task_id": "1", "bot_id": 1, "group_id": 2, "user_id": 3}
    assert client.post(route, json={"task_id": "1"}).status_code == 422
    assert client.post(route, json={**body, "bot_id": True}).status_code == 422
    for mismatch in ({"bot_id": 4}, {"group_id": 0}, {"user_id": 4}, {"task_id": "legacy"}, {"task_id": "failed"}):
        assert client.post(route, json={**body, **mismatch}).status_code == 404
    assert client.post(route, json=body).json()["data"]["status"] == "cancelled"
    assert client.post(route, json=body).status_code == 404


def test_invalid_owner_is_never_returned_as_a_scoped_task(task_api):
    client, path = task_api
    path.write_text(json.dumps([{"name": "legacy", "task_id": "bad", "bot_id": 1, "group_id": 2, "user_id": -1}]))
    response = client.get(TASKS, params={"bot_id": 1, "group_id": 2})
    assert response.status_code == 200
    assert response.json()["data"]["total"] == 0


def test_task_api_does_not_display_corrupt_store_as_empty(task_api):
    client, path = task_api
    path.write_text("[broken")
    for route in (OVERVIEW, TASKS):
        assert client.get(route).status_code == 503
    body = {"task_id": "1", "bot_id": 1, "group_id": 2, "user_id": 3}
    assert client.post(TASKS + "/cancel", json=body).status_code == 503
    reminder = {"bot_id": 1, "group_id": 0, "user_id": 3, "text": "还书", "run_at": int(time.time()) + 600}
    assert client.post(TASKS + "/reminder", json=reminder).status_code == 503
    assert path.read_text() == "[broken"


def test_reminder_is_bounded_and_requires_console_write_permission(task_api):
    client, path = task_api
    route = TASKS + "/reminder"
    now = int(time.time())
    body = {"bot_id": 1, "group_id": 0, "user_id": 3, "text": " 还书 ", "run_at": now + 600}
    original = path.read_bytes()

    def deny(*args, **kwargs):
        raise HTTPException(403)

    denied = task_client(deny)
    assert denied.post(route, json=body).status_code == 403
    cancel = {"task_id": "1", "bot_id": 1, "group_id": 2, "user_id": 3}
    assert denied.post(TASKS + "/cancel", json=cancel).status_code == 403
    assert denied.post(TASKS + "/pause", json={**cancel, "paused": True}).status_code == 403
    for bad in (
        {"text": " "},
        {"text": "x" * 201},
        {"run_at": now - 1},
        {"run_at": now + 8 * 86400},
        {"group_id": None},
        {"user_id": False},
        {"run_at": True},
        {"name": "other"},
    ):
        assert client.post(route, json={**body, **bad}).status_code == 422
    assert path.read_bytes() == original
    response = client.post(route, json=body)
    assert response.status_code == 200
    saved = response.json()["data"]
    assert saved["name"] == "reminder"
    assert saved["status"] == "pending"
    assert saved["payload"] == {"text": "还书"}
    assert saved["group_id"] == 0
    private = client.get(TASKS, params={"bot_id": 1, "group_id": 0}).json()["data"]
    assert private["items"][0] == saved
    assert "reminder" in private["pausable_names"]
    target = {**cancel, "task_id": saved["task_id"], "group_id": 0, "user_id": saved["user_id"]}
    assert client.post(TASKS + "/pause", json={**target, "paused": True}).status_code == 200
    assert client.post(TASKS + "/cancel", json=target).status_code == 200
    assert client.post(TASKS + "/pause", json={**target, "paused": False}).status_code == 404


@pytest.mark.parametrize("cancel_before_due", [True, False])
async def test_console_reminder_round_trips_only_in_original_tool_session(task_api, cancel_before_due):
    from pallas.product.llm.orchestration.scheduler import run_due_tasks
    from pallas.product.llm.tools.context import ToolInvokeContext
    from pallas.product.llm.tools.tasks import handle_task_status

    client, _ = task_api
    owner = {"bot_id": 1, "group_id": 2, "user_id": 3}
    body = {**owner, "text": "还书", "run_at": int(time.time()) + 300}
    saved = client.post(TASKS + "/reminder", json=body).json()["data"]
    query = {"task_id": saved["task_id"]}
    for wrong in ({"bot_id": 2}, {"group_id": 0}, {"user_id": 4}):
        denied = await handle_task_status(query, ToolInvokeContext(**{**owner, **wrong}))
        assert not denied["ok"]
        assert not denied.get("result")
    session = ToolInvokeContext(**owner)
    assert (await handle_task_status(query, session))["result"]["status"] == "pending"
    if cancel_before_due:
        assert client.post(TASKS + "/cancel", json={**owner, **query}).status_code == 200
        run_due_tasks(now=saved["run_at"])
    else:
        from pallas.product.llm.orchestration import task_store

        claimed = task_store.claim_due_wake(now=saved["run_at"])
        assert claimed is not None
        task_store.finish_wake(claimed, None)
    final = (await handle_task_status(query, session))["result"]
    assert final["status"] == ("cancelled" if cancel_before_due else "done")
    expected = [] if cancel_before_due else ["还书"]
    assert [artifact["content"] for artifact in final["artifacts"]] == expected
    closed = client.get(TASKS, params={"bot_id": 1, "group_id": 2, "state": "closed"}).json()["data"]
    assert closed["items"][0]["status"] == final["status"]
    assert client.post(TASKS + "/cancel", json={**owner, **query}).status_code == 404

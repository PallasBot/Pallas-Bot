from pallas.product.llm.tools.background_store import (
    complete_background_tool_task,
    create_background_tool_task,
    drain_background_tool_events,
    fail_background_tool_task,
    list_recoverable_background_tool_tasks,
    mark_background_tool_task_running,
)
from pallas.product.llm.tools.context import ToolInvokeContext


def test_background_recovery_claim_rejects_stale_workers(monkeypatch, tmp_path):
    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    context = ToolInvokeContext(bot_id=1, group_id=2, user_id=3)
    pending = create_background_tool_task(tool_name="web.search", arguments={}, context=context, max_execution_ms=1000)
    key = pending["task_id"]
    first = mark_background_tool_task_running(key, expected=pending)
    assert first and mark_background_tool_task_running(key, expected=pending) is None
    second = mark_background_tool_task_running(key, expected=first)
    assert second and mark_background_tool_task_running(key, expected=first) is None
    assert fail_background_tool_task(key, error="late", expected=first) is None
    assert complete_background_tool_task(key, {"ok": True}, expected=first) is None
    assert not drain_background_tool_events(context)
    assert complete_background_tool_task(key, {"ok": True}, expected=second)["status"] == "completed"
    assert len(drain_background_tool_events(context)) == 1


def test_background_tool_store_preserves_recovery_state_and_scoped_completion(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    context = ToolInvokeContext(bot_id=1, group_id=2, user_id=3, approved_tools=frozenset({"web.search"}))
    task = create_background_tool_task(
        tool_name="web.search",
        arguments={"query": "公告"},
        context=context,
        max_execution_ms=4_000,
    )

    assert list_recoverable_background_tool_tasks() == [task]
    assert mark_background_tool_task_running(task["task_id"])["status"] == "running"
    assert (
        complete_background_tool_task(task["task_id"], {"ok": True, "result": {"summary": "done"}})["status"]
        == "completed"
    )
    assert drain_background_tool_events(ToolInvokeContext(bot_id=1, group_id=2, user_id=4)) == []
    assert drain_background_tool_events(context) == [
        {
            "task_id": task["task_id"],
            "tool": "web.search",
            "status": "completed",
            "result": {"summary": "done"},
            "error": "",
        }
    ]
    assert drain_background_tool_events(context) == []


def test_background_tool_terminal_result_is_immutable_and_not_replayed(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    context = ToolInvokeContext(bot_id=1, group_id=2, user_id=3)
    task = create_background_tool_task(
        tool_name="demo.background",
        arguments={},
        context=context,
        max_execution_ms=4_000,
    )
    mark_background_tool_task_running(task["task_id"])
    complete_background_tool_task(task["task_id"], {"ok": True, "result": {"summary": "done"}})
    assert drain_background_tool_events(context)[0]["status"] == "completed"

    late = fail_background_tool_task(task["task_id"], error="late_timeout", timeout=True)
    assert late["status"] == "completed"
    assert late["result"] == {"summary": "done"}
    assert late["error"] == ""
    assert drain_background_tool_events(context) == []

    duplicate = complete_background_tool_task(task["task_id"], {"ok": False, "error": "late_failure"})
    assert duplicate["status"] == "completed"
    assert duplicate["result"] == {"summary": "done"}
    assert drain_background_tool_events(context) == []


def test_background_tool_failed_terminal_is_not_replaced(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    context = ToolInvokeContext(bot_id=1, group_id=2, user_id=3)
    task = create_background_tool_task(
        tool_name="demo.background",
        arguments={},
        context=context,
        max_execution_ms=4_000,
    )
    mark_background_tool_task_running(task["task_id"])
    failed = fail_background_tool_task(task["task_id"], error="tool_timeout", timeout=True)
    assert failed["status"] == "timeout"
    assert drain_background_tool_events(context)[0]["status"] == "timeout"

    late = complete_background_tool_task(task["task_id"], {"ok": True, "result": {"summary": "late"}})
    assert late["status"] == "timeout"
    assert late["result"] is None
    assert late["error"] == "tool_timeout"
    assert drain_background_tool_events(context) == []


def test_background_tool_idempotency_key_reuses_existing_task(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    context = ToolInvokeContext(bot_id=1, group_id=2, user_id=3)
    first = create_background_tool_task(
        tool_name="demo.background",
        arguments={"job_id": "same"},
        context=context,
        max_execution_ms=4_000,
        idempotency_key="same",
    )
    duplicate = create_background_tool_task(
        tool_name="demo.background",
        arguments={"job_id": "same"},
        context=context,
        max_execution_ms=4_000,
        idempotency_key="same",
    )
    assert duplicate["task_id"] == first["task_id"]

    complete_background_tool_task(first["task_id"], {"ok": True, "result": {"summary": "done"}})
    after_terminal = create_background_tool_task(
        tool_name="demo.background",
        arguments={"job_id": "same"},
        context=context,
        max_execution_ms=4_000,
        idempotency_key="same",
    )
    assert after_terminal["task_id"] == first["task_id"]
    assert after_terminal["status"] == "completed"

    other_owner = create_background_tool_task(
        tool_name="demo.background",
        arguments={"job_id": "same"},
        context=ToolInvokeContext(bot_id=1, group_id=2, user_id=4),
        max_execution_ms=4_000,
        idempotency_key="same",
    )
    assert other_owner["task_id"] != first["task_id"]
    rows = background_store_rows()
    assert len(rows) == 2


def background_store_rows() -> list[dict]:
    from pallas.product.llm.tools.background_store import _load_unlocked, background_tool_tasks_path

    return _load_unlocked(background_tool_tasks_path())

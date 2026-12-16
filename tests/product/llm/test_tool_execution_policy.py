import asyncio

import pytest

from pallas.product.llm.tools import registry
from pallas.product.llm.tools.background import (
    clear_background_tool_state,
    drain_background_tool_events,
    resume_background_tool_tasks,
    start_background_tool,
)
from pallas.product.llm.tools.background_store import create_background_tool_task
from pallas.product.llm.tools.context import ToolInvokeContext
from pallas.product.llm.tools.contracts import ToolCapability


def test_tool_execution_requires_approval_when_declared(monkeypatch) -> None:
    monkeypatch.setattr(registry, "ensure_tools_loaded", lambda: None)
    registry.clear_tool_registry()
    registry.register_tool(
        registry.LlmToolSpec(
            name="demo.approved",
            description="approval demo",
            parameters={"type": "object"},
            domains=frozenset({"demo"}),
            handler=lambda _args, _ctx: {"ok": True},
            approval_required=True,
        )
    )

    result = asyncio.run(registry.execute_tool_async("demo.approved", {}))

    assert result["ok"] is False
    assert result["error"] == "approval_required"


@pytest.mark.asyncio
async def test_background_tool_result_is_replayed_only_to_its_original_session(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    clear_background_tool_state()
    monkeypatch.setattr(registry, "ensure_tools_loaded", lambda: None)
    registry.clear_tool_registry()
    context = ToolInvokeContext(bot_id=1, group_id=2, user_id=3)

    async def execute(_args, _context) -> dict[str, object]:
        return {"ok": True, "result": {"summary": "done"}}

    registry.register_tool(
        registry.LlmToolSpec(
            name="demo.background",
            description="background demo",
            parameters={"type": "object"},
            domains=frozenset({"demo"}),
            handler=execute,
            background_ok=True,
        )
    )

    queued = start_background_tool(
        tool_name="demo.background",
        arguments={},
        context=context,
        max_execution_ms=1000,
    )
    await asyncio.sleep(0)

    assert queued["status"] == "running"
    assert drain_background_tool_events(ToolInvokeContext(bot_id=1, group_id=2, user_id=4)) == []
    events = drain_background_tool_events(context)
    assert events[0]["tool"] == "demo.background"
    assert events[0]["status"] == "completed"
    assert events[0]["result"] == {"summary": "done"}


@pytest.mark.asyncio
@pytest.mark.parametrize("already_finished", [False, True])
async def test_background_tool_recovery_re_resolves_an_allowlisted_tool(monkeypatch, tmp_path, already_finished) -> None:
    from pallas.product.llm.tools.background_store import complete_background_tool_task

    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    clear_background_tool_state()
    monkeypatch.setattr(registry, "ensure_tools_loaded", lambda: None)
    registry.clear_tool_registry()
    calls: list[dict[str, object]] = []

    async def handler(args, _context):
        calls.append(args)
        return {"ok": True, "result": {"summary": "recovered"}}

    registry.register_tool(
        registry.LlmToolSpec(
            name="demo.background",
            description="background demo",
            parameters={"type": "object"},
            domains=frozenset({"demo"}),
            handler=handler,
            background_ok=True,
        )
    )
    context = ToolInvokeContext(bot_id=1, group_id=2, user_id=3, approved_tools=frozenset({"demo.background"}))
    task = create_background_tool_task(
        tool_name="demo.background",
        arguments={"value": "saved"},
        context=context,
        max_execution_ms=1_000,
    )

    assert await resume_background_tool_tasks() == 1
    if already_finished:
        complete_background_tool_task(task["task_id"], {"ok": True, "result": {"summary": "done"}})
    await asyncio.sleep(0)

    if already_finished:
        assert not calls
        assert drain_background_tool_events(context)[0]["result"] == {"summary": "done"}
        return
    assert calls == [{"value": "saved"}]
    assert drain_background_tool_events(context)[0]["result"] == {"summary": "recovered"}


@pytest.mark.asyncio
async def test_background_recovery_rejects_non_idempotent_side_effects(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    clear_background_tool_state()
    monkeypatch.setattr(registry, "ensure_tools_loaded", lambda: None)
    registry.clear_tool_registry()
    called = False

    async def handler(_args, _context):
        nonlocal called
        called = True
        return {"ok": True}

    registry.register_tool(
        registry.LlmToolSpec(
            name="demo.side_effect",
            description="side effect demo",
            parameters={"type": "object"},
            domains=frozenset({"demo"}),
            handler=handler,
            capabilities=frozenset({ToolCapability.SIDE_EFFECTING.value}),
            background_ok=True,
        )
    )
    context = ToolInvokeContext(bot_id=1, group_id=2, user_id=3)
    create_background_tool_task(
        tool_name="demo.side_effect",
        arguments={},
        context=context,
        max_execution_ms=1_000,
    )

    assert await resume_background_tool_tasks() == 0
    assert called is False
    event = drain_background_tool_events(context)[0]
    assert event["status"] == "failed"
    assert event["error"] == "background_recovery_not_idempotent"


@pytest.mark.asyncio
async def test_background_tool_idempotency_prevents_duplicate_schedule(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    clear_background_tool_state()
    monkeypatch.setattr(registry, "ensure_tools_loaded", lambda: None)
    registry.clear_tool_registry()
    calls: list[str] = []

    async def handler(args, _context):
        calls.append(str(args["job_id"]))
        return {"ok": True, "result": {"summary": "done"}}

    registry.register_tool(
        registry.LlmToolSpec(
            name="demo.background",
            description="background demo",
            parameters={"type": "object", "properties": {"job_id": {"type": "string"}}},
            domains=frozenset({"demo"}),
            handler=handler,
            background_ok=True,
            idempotency_key="job_id",
        )
    )
    context = ToolInvokeContext(bot_id=1, group_id=2, user_id=3)

    from pallas.product.llm.tools import background as background_mod

    first = await registry.execute_tool_async("demo.background", {"job_id": "same"}, context=context, background=True)
    for running in list(background_mod._running):
        await running
    second = await registry.execute_tool_async("demo.background", {"job_id": "same"}, context=context, background=True)
    assert second["ok"] is True
    assert second["result"]["task_id"] == first["result"]["task_id"]
    assert second["result"]["status"] == "completed"
    assert calls == ["same"]

    other = await registry.execute_tool_async("demo.background", {"job_id": "other"}, context=context, background=True)
    for running in list(background_mod._running):
        await running
    assert other["result"]["task_id"] != first["result"]["task_id"]
    assert calls == ["same", "other"]


@pytest.mark.asyncio
async def test_background_tool_completion_enqueues_result_wake(monkeypatch, tmp_path) -> None:
    from pallas.product.llm.orchestration import task_store
    from pallas.product.llm.tools import background as bg

    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    bg.clear_background_tool_state()
    monkeypatch.setattr(registry, "ensure_tools_loaded", lambda: None)
    registry.clear_tool_registry()

    async def execute(_args, _context) -> dict[str, object]:
        return {"ok": True, "result": {"summary": "done"}}

    registry.register_tool(
        registry.LlmToolSpec(
            name="demo.background",
            description="background demo",
            parameters={"type": "object", "properties": {}},
            domains=frozenset({"demo"}),
            handler=execute,
            background_ok=True,
        )
    )
    context = ToolInvokeContext(bot_id=1, group_id=2, user_id=3)
    queued = await registry.execute_tool_async("demo.background", {}, context=context, background=True)
    for running in list(bg._running):
        await running
    assert queued["result"]["status"] == "running"
    wakes = [task for task in task_store.list_tasks() if task.name == "background_result"]
    assert len(wakes) == 1
    wake = wakes[0]
    assert wake.status == "pending"
    assert wake.payload["source_task_id"] == queued["result"]["task_id"]
    assert wake.payload["summary"] == "done"

    events = bg.drain_background_tool_events(context)
    assert events
    assert events[0]["tool"] == "demo.background"
    assert task_store.get_task(wake.task_id).status == "cancelled"


@pytest.mark.asyncio
async def test_tool_loop_explicit_background_argument_strips_flag(monkeypatch, tmp_path) -> None:
    import json

    from pallas.product.llm.tool_loop import complete_with_tool_loop

    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    clear_background_tool_state()
    monkeypatch.setattr(registry, "ensure_tools_loaded", lambda: None)
    registry.clear_tool_registry()
    seen_args: list[dict] = []

    async def handler(args: dict, _context) -> dict[str, object]:
        seen_args.append(dict(args))
        return {"ok": True, "result": {"summary": "done"}}

    registry.register_tool(
        registry.LlmToolSpec(
            name="demo.bg",
            description="background demo",
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "background": {"type": "boolean"},
                },
                "required": ["query"],
            },
            domains=frozenset({"demo"}),
            handler=handler,
            read_only=True,
            capabilities=frozenset({ToolCapability.READ_ONLY.value}),
            background_ok=True,
        )
    )
    responses = iter([
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "bg-1",
                    "type": "function",
                    "function": {
                        "name": "demo__bg",
                        "arguments": json.dumps({"query": "公告", "background": True}),
                    },
                }
            ],
        },
        {"role": "assistant", "content": "已转到后台"},
    ])

    async def fake_complete(_messages, **_kwargs):
        return next(responses)

    monkeypatch.setattr("pallas.product.llm.tool_loop.complete_chat_message", fake_complete)
    from pallas.product.llm.config import LlmConfig

    content, assistant = await complete_with_tool_loop(
        system_prompt="sys",
        messages=[{"role": "user", "content": "后台查公告"}],
        metadata={
            "task": "llm_chat",
            "tools_enabled": True,
            "tool_schemas": [{"type": "function", "function": {"name": "demo__bg"}}],
            "bot_id": 1,
            "group_id": 2,
            "user_id": 3,
        },
        cfg=LlmConfig(
            llm_base_url="http://example.test/v1",
            llm_model="demo",
            llm_tools_enabled=True,
            llm_tools_max_rounds=2,
        ),
    )
    assert content == "已转到后台"
    assert assistant["_agent_trace"]["rounds"][0]["calls"][0]["execution_mode"] == "background"
    from pallas.product.llm.tools import background as bg

    for running in list(bg._running):
        await running
    assert seen_args == [{"query": "公告"}]

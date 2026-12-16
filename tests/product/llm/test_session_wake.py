import asyncio
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from pallas.product.llm.orchestration import scheduler, task_store
from pallas.product.llm.tools import tasks
from pallas.product.llm.tools.context import ToolInvokeContext


@pytest.fixture
def owner(tmp_path, monkeypatch):
    monkeypatch.setattr(task_store, "_path", lambda: tmp_path / "tasks.json")
    return ToolInvokeContext(11, 22, 33, request_id="turn", approved_tools=frozenset({"task.wait", "task.schedule"}))


@pytest.mark.parametrize(("kind", "delivered"), [("wait", True), ("schedule", True), ("schedule", False)])
def test_wake_once(owner, monkeypatch, kind, delivered):
    now = int(time.time())
    args = {"seconds": 10} if kind == "wait" else {"run_at": now + 10}
    from pallas.product.llm.tools import registry
    from pallas.product.llm.tools.bootstrap import ensure_llm_tools_bootstrapped

    ensure_llm_tools_bootstrapped(force=True)
    monkeypatch.setattr(registry, "tool_spec_is_eligible", lambda spec: True)
    result = asyncio.run(registry.execute_tool_async(f"task.{kind}", {"text": "开会", **args}, context=owner))
    task_id = result["result"]["task_id"]
    bot = SimpleNamespace(self_id="11")
    monkeypatch.setattr(scheduler, "get_bot", lambda key: bot if key == "11" else None)
    monkeypatch.setattr("pallas.product.llm.availability.llm_chat_exit_gate_reason", AsyncMock(return_value=""))
    history = AsyncMock(return_value=[SimpleNamespace(role="user", content="开会")])
    monkeypatch.setattr("pallas.product.llm.session_store.build_llm_chat_messages", history)
    model = AsyncMock(return_value={"content": "开会啦"})
    monkeypatch.setattr("pallas.product.llm.provider_client.complete_chat_message", model)
    send = AsyncMock(return_value=SimpleNamespace(delivered=delivered, message_id=None))
    monkeypatch.setattr("pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt", send)
    append = AsyncMock()
    monkeypatch.setattr("pallas.product.llm.delivery.append_llm_message", append)
    monkeypatch.setattr("pallas.product.llm.memory.auto_episode.schedule_auto_save_group_episode", lambda **kw: None)
    monkeypatch.setattr("pallas.product.llm.delivery.maybe_append_llm_repeater_feedback", lambda *a, **kw: None)

    async def race():
        await scheduler.run_due_wakes(now=now)
        send.assert_not_called()
        await asyncio.gather(*(scheduler.run_due_wakes(now=now + 20) for _ in range(4)))

    asyncio.run(race())
    assert history.await_args.args[:3] == (11, 22, 33)
    assert not model.await_args.kwargs.get("tools")
    send.assert_awaited_once()
    assert send.await_args.args == (bot, 22, "开会啦")
    row = task_store.get_task(task_id)
    if delivered:
        append.assert_awaited_once_with(11, 22, 33, "assistant", "开会啦")
        assert row.status == "done"
    else:
        append.assert_not_called()
        assert (row.status, row.error) == ("failed", "delivery_failed")


def test_wrong_bot_fails_closed(owner, monkeypatch):
    result = asyncio.run(tasks.handle_task_wait({"text": "开会", "seconds": 10}, owner))
    monkeypatch.setattr(scheduler, "get_bot", lambda key: SimpleNamespace(self_id="99"))
    asyncio.run(scheduler.run_due_wakes(now=int(time.time()) + 20))
    row = task_store.get_task(result["result"]["task_id"])
    assert (row.status, row.error) == ("failed", "bot_unavailable")


def test_cancel_and_interrupted_claim_never_replay(owner, monkeypatch):
    due = int(time.time()) + 20
    args = {"text": "开会", "run_at": due}
    cancelled = asyncio.run(tasks.handle_task_schedule(args, owner))["result"]["task_id"]
    assert task_store.cancel_task(cancelled, owner=(11, 22, 33))
    task_id = asyncio.run(tasks.handle_task_schedule(args, replace(owner, request_id="next")))["result"]["task_id"]
    assert task_store.claim_due_wake(now=due).task_id == task_id
    assert not task_store.cancel_task(task_id)
    assert not task_store.claim_due_wake(now=due + 1)
    assert not task_store.claim_due_wake(now=due + 301)
    assert task_store.get_task(task_id).error == "wake_interrupted"
    assert task_store.get_task(cancelled).status == "cancelled"


def test_reject_invalid_wake(owner):
    for seconds in (True, 0, -1, 604801):
        assert not asyncio.run(tasks.handle_task_wait({"seconds": seconds, "text": "开会"}, owner))["ok"]
    args = {"text": "开会", "run_at": int(time.time()) + 10}
    assert not asyncio.run(tasks.handle_task_schedule(args, ToolInvokeContext(11, None, 33)))["ok"]
    assert not asyncio.run(tasks.handle_task_schedule(dict(args, bot_id=99), owner))["ok"]
    assert not task_store.list_tasks()


def test_approval_and_turn_dedupe(owner):
    args = {"text": "开会", "seconds": 10}
    denied = replace(owner, approved_tools=frozenset({"task.schedule"}))
    assert asyncio.run(tasks.handle_task_wait(args, denied))["error"] == "approval_required"
    assert not asyncio.run(tasks.handle_task_wait(dict(args, approved_tools=["task.wait"]), denied))["ok"]
    assert asyncio.run(tasks.handle_task_wait(args, owner))["ok"]
    assert not asyncio.run(tasks.handle_task_wait(args, owner))["ok"]
    assert len(task_store.list_tasks()) == 1

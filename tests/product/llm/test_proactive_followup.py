import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from pallas.product.llm import provider_client
from pallas.product.llm.orchestration import scheduler, task_store
from pallas.product.llm.proactive_emitter import reset_proactive_budget_for_tests
from pallas.product.llm.tools.context import ToolInvokeContext
from pallas.product.llm.tools.tasks import handle_task_followup


def set_followup_limit(monkeypatch, limit: int) -> None:
    from pallas.product.llm import config as llm_config

    cfg = llm_config.get_llm_config().model_copy(
        update={
            "llm_agent_followup_daily_limit": limit,
            "llm_reply_postprocess_enabled": False,
            "llm_reply_typo_enabled": False,
        }
    )
    monkeypatch.setattr(llm_config, "_cached_llm_config", cfg)


@pytest.fixture(autouse=True)
def isolated_store(tmp_path, monkeypatch):
    monkeypatch.setattr(task_store, "_path", lambda: tmp_path / "tasks.json")
    reset_proactive_budget_for_tests()
    set_followup_limit(monkeypatch, 3)
    yield
    reset_proactive_budget_for_tests()


def test_followup_tool_is_registered_as_approval_required(monkeypatch):
    from pallas.product.llm.tools import registry
    from pallas.product.llm.tools.bootstrap import ensure_llm_tools_bootstrapped

    monkeypatch.setattr(registry, "tool_spec_is_eligible", lambda _spec: True)
    ensure_llm_tools_bootstrapped(force=True)
    specs = {spec.name: spec for spec in registry.iter_registered_tools()}
    assert specs["task.followup"].approval_required is True
    assert "proactive_send" in specs["task.followup"].capabilities
    result = asyncio.run(
        registry.execute_tool_async(
            "task.followup",
            {"text": "问问面试结果", "run_at": int(time.time()) + 60},
            context=ToolInvokeContext(11, 22, 33),
        )
    )
    assert result["error"] == "approval_required"


def test_followup_requires_explicit_approval_group_and_bounds():
    now = int(time.time())
    owner = ToolInvokeContext(11, 22, 33, approved_tools=frozenset({"task.followup"}))
    denied = ToolInvokeContext(11, 22, 33)
    result = asyncio.run(handle_task_followup({"text": "问问面试结果", "run_at": now + 60}, denied))
    assert result["error"] == "approval_required"
    assert not asyncio.run(
        handle_task_followup(
            {"text": "问问面试结果", "run_at": now + 60},
            ToolInvokeContext(11, 0, 33, approved_tools=frozenset({"task.followup"})),
        )
    )["ok"]
    for bad in (
        {"text": " ", "run_at": now + 60},
        {"text": "问问", "run_at": now - 1},
        {"text": "问问", "run_at": now + 8 * 86400},
        {"text": "问问", "run_at": now + 60, "repeat_sec": 10},
    ):
        assert not asyncio.run(handle_task_followup(bad, owner))["ok"]


def _patch_delivery(monkeypatch):
    from pallas.product.llm import delivery as llm_delivery

    bot = SimpleNamespace(self_id="11")
    monkeypatch.setattr(scheduler, "get_bot", lambda key: bot if key == "11" else None)
    monkeypatch.setattr("pallas.product.llm.availability.llm_chat_exit_gate_reason", AsyncMock(return_value=""))
    history = AsyncMock(return_value=[SimpleNamespace(role="user", content="面试")])
    monkeypatch.setattr("pallas.product.llm.session_store.build_llm_chat_messages", history)
    model = AsyncMock(return_value={"content": "面试有消息了吗？"})
    monkeypatch.setattr(provider_client, "complete_chat_message", model)
    send = AsyncMock(return_value=SimpleNamespace(delivered=True, message_id=None))
    monkeypatch.setattr("pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt", send)
    append = AsyncMock()
    monkeypatch.setattr(llm_delivery, "append_llm_message", append)
    monkeypatch.setattr("pallas.product.llm.memory.auto_episode.schedule_auto_save_group_episode", lambda **_: None)
    monkeypatch.setattr(llm_delivery, "maybe_append_llm_repeater_feedback", lambda *_a, **_k: None)
    return send, model


@pytest.mark.asyncio
async def test_followup_delivery_counts_once_and_obeys_group_limit(monkeypatch):
    set_followup_limit(monkeypatch, 1)
    now = int(time.time())
    owner = ToolInvokeContext(11, 22, 33, approved_tools=frozenset({"task.followup"}))
    first = await handle_task_followup({"text": "问问面试结果", "run_at": now + 10}, owner)
    second = await handle_task_followup({"text": "问问体检结果", "run_at": now + 11}, owner)
    other = ToolInvokeContext(11, 44, 33, approved_tools=frozenset({"task.followup"}))
    third = await handle_task_followup({"text": "问问天气", "run_at": now + 12}, other)
    assert first["ok"]
    assert second["ok"]
    assert third["ok"]
    send, _model = _patch_delivery(monkeypatch)
    await scheduler.run_due_wakes(now=now + 20)
    assert send.await_count == 2
    assert task_store.get_task(first["result"]["task_id"]).status == "done"
    assert task_store.get_task(second["result"]["task_id"]).error == "followup_daily_limit"
    assert task_store.get_task(third["result"]["task_id"]).status == "done"


@pytest.mark.asyncio
async def test_followup_disabled_does_not_send(monkeypatch):
    set_followup_limit(monkeypatch, 0)
    now = int(time.time())
    owner = ToolInvokeContext(11, 22, 33, approved_tools=frozenset({"task.followup"}))
    created = await handle_task_followup({"text": "跟进", "run_at": now + 10}, owner)
    send, model = _patch_delivery(monkeypatch)
    await scheduler.run_due_wakes(now=now + 20)
    assert task_store.get_task(created["result"]["task_id"]).error == "followup_disabled"
    send.assert_not_awaited()
    model.assert_not_awaited()


@pytest.mark.asyncio
async def test_followup_repeat_reschedules_only_while_valid(monkeypatch):
    now = int(time.time())
    owner = ToolInvokeContext(11, 22, 33, approved_tools=frozenset({"task.followup"}))
    created = await handle_task_followup({"text": "继续跟进", "run_at": now + 10, "repeat_sec": 3600}, owner)
    assert created["ok"]
    send, _model = _patch_delivery(monkeypatch)
    await scheduler.run_due_wakes(now=now + 20)
    row = task_store.get_task(created["result"]["task_id"])
    assert row.status == "pending"
    assert row.run_at == now + 10 + 3600
    assert row.artifacts == []
    assert send.await_count == 1

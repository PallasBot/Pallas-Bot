import asyncio

import pytest

from pallas.product.llm import provider_client
from pallas.product.llm.tools import registry
from pallas.product.llm.tools.context import ToolInvokeContext
from pallas.product.llm.turn_budget import LlmTurnBudget


def call(name):
    return {"tool_calls": [{"id": "one", "type": "function", "function": {"name": name, "arguments": "{}"}}]}


@pytest.fixture
def delegate(monkeypatch):
    from pallas.product.llm.tools.bootstrap import ensure_llm_tools_bootstrapped, reset_llm_tools_bootstrap_for_tests

    cfg = registry.get_llm_config().model_copy(update={"llm_tools_enabled": True, "llm_tools_blacklist": []})
    monkeypatch.setattr(registry, "get_llm_config", lambda: cfg)
    ensure_llm_tools_bootstrapped(force=True)
    yield lambda ctx: asyncio.run(registry.execute_tool_async("agent.delegate", {"goal": "核对时间"}, context=ctx))
    reset_llm_tools_bootstrap_for_tests()


def test_delegate_model_tool_model(delegate, monkeypatch):
    ctx = ToolInvokeContext(1, None, 2, approved_tools=frozenset({"task.create"}), turn_budget=LlmTurnBudget())
    seen = []

    async def complete(messages, **kwargs):
        seen.append(kwargs)
        if len(seen) == 1:
            return call("time__now")
        assert "Asia/Shanghai" in messages[-1]["content"]
        return {"content": "已核对北京时间"}

    monkeypatch.setattr(provider_client, "complete_chat_message", complete)
    result = delegate(ctx)
    assert result["ok"], result
    assert result["result"]["artifacts"][0]["content"] == "已核对北京时间"
    assert len(seen) == 2
    assert all(item["turn_budget"] is ctx.turn_budget for item in seen)
    assert {s["function"]["name"] for s in seen[0]["tools"]} <= {"time__now", "web__search"}


def test_parent_receives_artifact_without_sharing_history(delegate, monkeypatch):
    from pallas.product.llm.tool_experience_eval import run_scripted_loop, tool_call

    async def complete(messages, **kwargs):
        assert [message["role"] for message in messages] == ["system", "user"]
        assert messages[-1]["content"] == "核对时区"
        return {"content": "北京时间为 UTC+8"}

    monkeypatch.setattr(provider_client, "complete_chat_message", complete)
    text = "请委派子代理独立调研时区，群内备注不外传"
    meta = registry.tool_metadata_for_chat(task="llm_chat", user_text=text, bot_id=1, group_id=2, user_id=3)
    steps = [
        tool_call("delegate", "agent__delegate", '{"goal":"核对时区"}'),
        {"role": "assistant", "content": "UTC+8"},
    ]
    result = asyncio.run(run_scripted_loop(meta, text, steps))
    assert "agent__delegate" in result["tools"][0]
    assert "北京时间为 UTC+8" in str(result["messages"][1])


@pytest.mark.parametrize("name", ["agent__delegate", "task__create", "web__fetch"])
def test_delegate_denies_ungranted_tools(delegate, monkeypatch, name):
    async def complete(*args, **kwargs):
        return call(name)

    monkeypatch.setattr(provider_client, "complete_chat_message", complete)
    assert delegate(None)["error"] == "subagent_context_required"
    result = delegate(ToolInvokeContext(1, 2, 3))
    assert not result["ok"]
    assert result["error"] == "tool_denied"


@pytest.mark.parametrize("reason", ["expired", "budget_exhausted", "empty_response", "subagent_failed"])
def test_delegate_no_false_artifacts(delegate, monkeypatch, reason):
    from pallas.product.llm.orchestration import subagent

    async def complete(*args, **kwargs):
        if reason == "expired":
            await asyncio.sleep(1)
        if reason == "budget_exhausted":
            return call("time__now")
        if reason == "empty_response":
            return {"content": " "}
        raise RuntimeError("private provider details")

    if reason == "expired":
        monkeypatch.setattr(subagent, "TIMEOUT", 0.01)
    monkeypatch.setattr(provider_client, "complete_chat_message", complete)
    result = delegate(ToolInvokeContext(1, 2, 3))
    assert not result["ok"]
    assert result["error"] == reason
    assert not result["result"]["artifacts"]

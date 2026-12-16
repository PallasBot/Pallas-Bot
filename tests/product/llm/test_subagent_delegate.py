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


@pytest.mark.parametrize("mixed", [False, True])
def test_delegate_timeout(delegate, monkeypatch, mixed):
    original = registry.execute_tool_async
    attempts = []

    async def execute(name, *args, **kwargs):
        if name == "time.now":
            attempts.append(name)
            if len(attempts) == 1:
                return {"ok": False, "error": "tool_timeout"}
        return await original(name, *args, **kwargs)

    async def complete(messages, **kwargs):
        if not attempts:
            batch = call("time__now")
            if mixed:
                batch["tool_calls"].append(dict(batch["tool_calls"][0], id="two"))
            return batch
        assert "tool_timeout" in messages[-2]["content"]
        return {"content": "北京时间"}

    monkeypatch.setattr(registry, "execute_tool_async", execute)
    monkeypatch.setattr(provider_client, "complete_chat_message", complete)
    result = delegate(ToolInvokeContext(1, 2, 3))
    if mixed:
        assert result["ok"], result
        assert "部分" in result["result"]["artifacts"][0]["content"]
    else:
        assert result["error"] == "tool_timeout"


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
    assert all(item["turn_budget"] is not None for item in seen)
    assert all(item["turn_budget"] is not ctx.turn_budget for item in seen)
    offered = {s["function"]["name"] for s in seen[0]["tools"]}
    assert {"time__now", "web__search", "web__fetch"} <= offered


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


@pytest.mark.parametrize("name", ["agent__delegate", "task__create", "social__member__find"])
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


def test_delegate_runs_multiple_read_only_tools_in_one_round(monkeypatch):
    from pallas.product.llm.tools import web
    from pallas.product.llm.tools.bootstrap import ensure_llm_tools_bootstrapped, reset_llm_tools_bootstrap_for_tests

    calls: list[str] = []

    async def fake_search(args, ctx=None):
        calls.append(f"search:{args['query']}")
        return {"ok": True, "result": {"results": [{"title": "A", "url": "https://example.test/a", "snippet": "s"}]}}

    async def fake_fetch(args, ctx=None):
        calls.append(f"fetch:{args['url']}")
        return {"ok": True, "result": {"url": args["url"], "text": "正文"}}

    monkeypatch.setattr(web, "handle_web_search", fake_search)
    monkeypatch.setattr(web, "handle_web_fetch", fake_fetch)
    cfg = registry.get_llm_config().model_copy(update={"llm_tools_enabled": True, "llm_tools_blacklist": []})
    monkeypatch.setattr(registry, "get_llm_config", lambda: cfg)
    reset_llm_tools_bootstrap_for_tests()
    ensure_llm_tools_bootstrapped(force=True)
    try:
        responses = [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "search-1",
                        "type": "function",
                        "function": {"name": "web__search", "arguments": '{"query":"测试"}'},
                    },
                    {
                        "id": "fetch-1",
                        "type": "function",
                        "function": {"name": "web__fetch", "arguments": '{"url":"https://example.test/a"}'},
                    },
                ],
            },
            {"role": "assistant", "content": "综合结论"},
        ]

        async def complete(messages, **kwargs):
            return responses.pop(0)

        monkeypatch.setattr(provider_client, "complete_chat_message", complete)
        result = asyncio.run(
            registry.execute_tool_async(
                "agent.delegate",
                {"goal": "搜索并抓取网页"},
                context=ToolInvokeContext(1, 2, 3),
            )
        )
        assert result["ok"] is True
        assert result["result"]["artifacts"][0]["content"] == "综合结论"
        assert calls == ["search:测试", "fetch:https://example.test/a"]
        assert set(result["result"]["allowed_tools"]) >= {"web.search", "web.fetch"}
    finally:
        reset_llm_tools_bootstrap_for_tests()

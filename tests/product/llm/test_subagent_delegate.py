import asyncio
import json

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


@pytest.mark.parametrize("fallback", [False, True])
def test_planned_delegate_preserves_progress(delegate, monkeypatch, fallback):
    from pallas.product.llm.tools.delegate import handle_delegate

    seen = []
    tools = []

    async def execute(name, args, **kwargs):
        tools.append(name)
        if len(tools) == 2:
            return {"ok": False, "error": "tool_timeout"}
        return {"ok": True, "result": {"text": "有效依据"}}

    async def complete(messages, **kwargs):
        seen.append(messages[-1]["content"])
        if len(seen) == 1:
            assert "核对时间" in seen[-1]
            return call("time__now")
        if len(seen) == 2:
            assert "查公告" in seen[-1] and "有效依据" in str(messages)
            response = call("web__search")
            response["tool_calls"][0]["function"]["arguments"] = '{"query":"公告"}'
            return response
        if len(seen) == 3:
            assert "超时" in seen[-1]
            response = call("web__search")
            query = "替代来源" if fallback else "公告"
            response["tool_calls"][0]["function"]["arguments"] = '{"query":"' + query + '"}'
            return response
        assert kwargs["tools"] is None
        return {"content": "综合结论"}

    monkeypatch.setattr(provider_client, "complete_chat_message", complete)
    monkeypatch.setattr(registry, "execute_tool_async", execute)
    args = {"goal": "核对最新公告", "steps": ["核对时间", "查公告"]}
    result = asyncio.run(handle_delegate(args, ToolInvokeContext(1, 2, 3)))
    assert result["ok"], result
    assert tools == ["time.now", "web.search"] + (["web.search"] if fallback else [])
    job = result["result"]
    assert [step["status"] for step in job["checkpoints"]] == ["completed", "completed" if fallback else "timeout"]
    assert "有效依据" not in str(job["checkpoints"])
    content = job["artifacts"][0]["content"]
    assert "部分结果" in content and "综合结论" in content
    assert ("网页原文无法核验" if fallback else "第 2 步超时") in content
    assert len(seen) == 4


@pytest.mark.parametrize("steps", [[], ["a"], ["a", " "], ["a", 1], ["a", "b", "c", "d"]])
def test_invalid_plan_rejected(steps):
    from pallas.product.llm.tools.delegate import handle_delegate

    result = asyncio.run(handle_delegate({"goal": "查公告", "steps": steps}, ToolInvokeContext(1, 2, 3)))
    assert result["error"] == "invalid_steps"


def test_three_step_timeouts_do_not_manufacture_results(delegate, monkeypatch):
    from pallas.product.llm.tools.delegate import handle_delegate

    prompts = []

    async def complete(messages, **kwargs):
        prompts.append(messages[-1]["content"])
        return call("time__now")

    async def timeout(*args, **kwargs):
        return {"ok": False, "error": "tool_timeout"}

    monkeypatch.setattr(provider_client, "complete_chat_message", complete)
    monkeypatch.setattr(registry, "execute_tool_async", timeout)
    args = {"goal": "查时间", "steps": ["核对甲", "核对乙", "核对丙"]}
    result = asyncio.run(handle_delegate(args, ToolInvokeContext(1, 2, 3)))
    assert result["error"] == "tool_timeout"
    assert len(prompts) == 3
    assert not result["result"]["artifacts"]
    assert all(item["status"] == "timeout" for item in result["result"]["checkpoints"])


@pytest.mark.asyncio
@pytest.mark.parametrize("revoked", [False, True])
async def test_background_plan_restarts_from_completed_step(delegate, monkeypatch, tmp_path, revoked):
    from pallas.product.llm.tools import background, background_store

    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    context = ToolInvokeContext(1, 2, 3)
    interrupted = asyncio.Event()
    prompts = []

    async def complete(messages, **kwargs):
        prompts.append(messages[-1]["content"])
        if len(prompts) == 2:
            interrupted.set()
            await asyncio.Future()
        if kwargs["tools"]:
            return call("time__now")
        assert "Asia/Shanghai" in str(messages)
        return {"content": "核对完成"}

    monkeypatch.setattr(provider_client, "complete_chat_message", complete)
    args = {"goal": "核对时间", "steps": ["查询甲", "查询乙"]}
    queued = await registry.execute_tool_async("agent.delegate", args, context=context, background=True)
    assert queued["ok"], queued
    await asyncio.wait_for(interrupted.wait(), 3)
    running = list(background._running)
    for worker in running:
        worker.cancel()
    await asyncio.gather(*running, return_exceptions=True)
    saved = background_store.list_recoverable_background_tool_tasks()[0]
    assert len(saved["progress"]) == 1
    if revoked:
        from pallas.product.llm.orchestration import subagent

        monkeypatch.setattr(subagent, "authorized_tools", lambda run: {})
    assert await background.resume_background_tool_tasks() == 1
    await asyncio.gather(*background._running)
    assert not background.drain_background_tool_events(ToolInvokeContext(1, 2, 4))
    (event,) = background.drain_background_tool_events(context)
    if revoked:
        assert event["error"] == "tool_denied" and len(prompts) == 2
    else:
        assert len(prompts) == 4 and "查询乙" in prompts[2]
        assert event["result"]["summary"] == "核对完成"
    assert "Asia/Shanghai" not in background_store.background_tool_tasks_path().read_text()


@pytest.mark.parametrize("payload", [{"count": 0, "results": []}, {"value": []}, None])
def test_empty_search_cannot_be_reported_as_evidence(delegate, monkeypatch, payload):
    from pallas.product.llm.tools.delegate import handle_delegate

    async def complete(messages, **kwargs):
        if not kwargs["tools"]:
            return {"content": "找到了公告"}
        response = call("web__search")
        response["tool_calls"][0]["function"]["arguments"] = '{"query":"公告"}'
        return response

    async def empty(*args, **kwargs):
        return {"ok": True, "result": payload}

    monkeypatch.setattr(provider_client, "complete_chat_message", complete)
    monkeypatch.setattr(registry, "execute_tool_async", empty)
    args = {"goal": "核对公告", "steps": ["查甲", "查乙"]}
    result = asyncio.run(handle_delegate(args, ToolInvokeContext(1, 2, 3)))
    assert result["error"] == "no_evidence"
    assert not result["result"]["artifacts"]
    assert [step["status"] for step in result["result"]["checkpoints"]] == ["empty", "empty"]


@pytest.mark.parametrize("mode", ["agree", "same_host", "conflict", "invented", "plain", "missing_url"])
def test_web_evidence(delegate, monkeypatch, mode):
    from pallas.product.llm.tools.delegate import handle_delegate

    host = "www.a.example" if mode == "same_host" else "b.example"
    sources = [
        {"url": "https://a.example/1", "snippet": "报名截止日期为十月一日"},
        {"url": f"https://{host}/2", "snippet": "十月二日截止报名" if mode == "conflict" else "十月一日截止报名"},
    ]
    if mode == "missing_url":
        for source in sources:
            source["url"] = ""
    pending = iter(sources)

    async def execute(*args, **kwargs):
        return {"ok": True, "result": {"results": [next(pending)]}}

    async def complete(messages, **kwargs):
        if kwargs["tools"]:
            response = call("web__search")
            response["tool_calls"][0]["function"]["arguments"] = '{"query":"报名"}'
            return response
        if mode == "plain":
            return {"content": "确定是十月一日"}
        citations = [{"url": s["url"], "quote": s["snippet"]} for s in sources]
        if mode == "invented":
            citations[1]["quote"] = "完全虚构的引用"
        return {
            "content": json.dumps({"answer": "确定是十月一日", "conflict": mode == "conflict", "citations": citations})
        }

    monkeypatch.setattr(provider_client, "complete_chat_message", complete)
    monkeypatch.setattr(registry, "execute_tool_async", execute)
    args = {"goal": "核对报名时间", "steps": ["查公告", "查报道"]}
    result = asyncio.run(handle_delegate(args, ToolInvokeContext(1, 2, 3)))
    if mode in {"plain", "invented", "missing_url"}:
        assert result["error"] == "no_evidence"
        assert not result["result"]["artifacts"]
        return
    text = result["result"]["artifacts"][0]["content"]
    if mode == "conflict":
        assert "冲突" in text and "确定是" not in text
    elif mode == "same_host":
        assert "单站" in text and "确定是" not in text
    else:
        assert "确定是十月一日" in text
    assert "a.example" in text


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

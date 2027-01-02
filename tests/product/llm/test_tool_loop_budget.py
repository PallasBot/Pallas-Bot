from __future__ import annotations

import pytest

from pallas.product.llm.config import LlmConfig
from pallas.product.llm.tool_loop import complete_with_tool_loop
from pallas.product.llm.tools.bootstrap import reset_llm_tools_bootstrap_for_tests
from pallas.product.llm.tools.contracts import ToolCapability
from pallas.product.llm.tools.registry import LlmToolSource, LlmToolSpec, clear_tool_registry, register_tool


def test_query_stats_without_explicit_count():
    from pallas.product.llm.tool_loop import _query_result_stats

    assert _query_result_stats({"result": {"matches": [{"name": "hit"}]}}) == (True, False)
    assert _query_result_stats({"matches": []}) == (False, True)
    assert _query_result_stats({"result": {"count": 2, "items": []}}) == (True, False)
    assert _query_result_stats({"summary": "unknown"}) == (False, False)


@pytest.fixture(autouse=True)
def reset_tools() -> None:
    reset_llm_tools_bootstrap_for_tests()
    clear_tool_registry()
    yield
    reset_llm_tools_bootstrap_for_tests()
    clear_tool_registry()


@pytest.mark.asyncio
async def test_duplicate_query_call_forces_final_answer_without_third_tool_call(monkeypatch) -> None:
    async def search(_args, _ctx=None):
        return {"ok": True, "result": {"count": 0, "items": []}}

    register_tool(
        LlmToolSpec(
            name="demo.search",
            description="查询资料",
            parameters={"type": "object", "properties": {"query": {"type": "string"}}},
            domains=frozenset({"demo"}),
            handler=search,
            source=LlmToolSource.BUILTIN,
            capabilities=frozenset({ToolCapability.READ_ONLY.value}),
        )
    )
    calls: list[object] = []

    async def fake_complete(messages, *, tools=None, **_kwargs):
        calls.append(tools)
        if len(calls) == 2:
            assert "user_hint" in messages[-1]["content"]
        if len(calls) <= 2:
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": f"c{len(calls)}",
                        "type": "function",
                        "function": {"name": "demo__search", "arguments": '{"query":"相同"}'},
                    }
                ],
            }
        assert [m["content"] for m in messages if m["role"] == "user"] == ["查资料"]
        assert messages[-1]["role"] == "tool"
        return {"role": "assistant", "content": "这是最终答案。"}

    monkeypatch.setattr("pallas.product.llm.tool_loop.complete_chat_message", fake_complete)
    content, assistant = await complete_with_tool_loop(
        system_prompt="sys",
        messages=[{"role": "user", "content": "查资料"}],
        metadata={
            "tools_enabled": True,
            "tool_schemas": [{"type": "function", "function": {"name": "demo__search"}}],
            "bot_id": 1,
            "user_id": 2,
            "group_id": 3,
        },
        cfg=LlmConfig(llm_tools_enabled=True, llm_tools_max_rounds=4),
    )

    trace = assistant["_agent_trace"]
    assert content == "这是最终答案。"
    assert len(calls) == 3
    assert calls[-1] is None
    assert trace["duplicate_tool_call_blocked"] == 1
    assert trace["successful_query_call_count"] == 1
    assert trace["final_stage"] == "final_answer"


@pytest.mark.asyncio
async def test_last_round_duplicate_still_runs_final_answer(monkeypatch) -> None:
    async def search(_args, _ctx=None):
        return {"ok": True, "result": {"count": 1, "items": [{"title": "命中"}]}}

    register_tool(
        LlmToolSpec(
            name="demo.search",
            description="查询资料",
            parameters={"type": "object", "properties": {"query": {"type": "string"}}},
            domains=frozenset({"demo"}),
            handler=search,
            source=LlmToolSource.BUILTIN,
            capabilities=frozenset({ToolCapability.READ_ONLY.value}),
        )
    )
    calls: list[object] = []

    async def fake_complete(messages, *, tools=None, **_kwargs):
        del messages
        calls.append(tools)
        if len(calls) == 1:
            call = {
                "type": "function",
                "function": {"name": "demo__search", "arguments": '{"query":"相同"}'},
            }
            return {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", **call}, {"id": "c2", **call}]}
        return {"role": "assistant", "content": "最后一轮也能回答。"}

    monkeypatch.setattr("pallas.product.llm.tool_loop.complete_chat_message", fake_complete)
    content, assistant = await complete_with_tool_loop(
        system_prompt="sys",
        messages=[{"role": "user", "content": "查资料"}],
        metadata={
            "tools_enabled": True,
            "tool_schemas": [{"type": "function", "function": {"name": "demo__search"}}],
            "bot_id": 1,
            "user_id": 2,
            "group_id": 3,
        },
        cfg=LlmConfig(llm_tools_enabled=True, llm_tools_max_rounds=1),
    )

    trace = assistant["_agent_trace"]
    assert content == "最后一轮也能回答。"
    assert len(calls) == 2
    assert calls[-1] is None
    assert trace["duplicate_tool_call_blocked"] == 1
    assert trace["final_stage"] == "final_answer"


@pytest.mark.asyncio
async def test_approaching_last_round_closes_tools_for_natural_reply(monkeypatch) -> None:
    async def search(args, _ctx=None):
        return {"ok": True, "result": {"count": 1, "items": [{"title": f"条目-{args.get('query', '')}"}]}}

    register_tool(
        LlmToolSpec(
            name="demo.search",
            description="查询资料",
            parameters={"type": "object", "properties": {"query": {"type": "string"}}},
            domains=frozenset({"demo"}),
            handler=search,
            source=LlmToolSource.BUILTIN,
            capabilities=frozenset({ToolCapability.READ_ONLY.value}),
        )
    )
    seen_tools: list[object] = []
    seen_systems: list[str] = []

    async def fake_complete(messages, *, tools=None, **_kwargs):
        seen_tools.append(tools)
        seen_systems.append(str(messages[0].get("content") or ""))
        step = len(seen_tools)
        if step <= 3:
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": f"s{step}",
                        "type": "function",
                        "function": {"name": "demo__search", "arguments": f'{{"query":"词{step}"}}'},
                    }
                ],
            }
        return {"role": "assistant", "content": "查了三轮，大概就是这几条。"}

    monkeypatch.setattr("pallas.product.llm.tool_loop.complete_chat_message", fake_complete)
    content, assistant = await complete_with_tool_loop(
        system_prompt="sys",
        messages=[{"role": "user", "content": "帮我查一下"}],
        metadata={
            "tools_enabled": True,
            "tool_schemas": [{"type": "function", "function": {"name": "demo__search"}}],
            "bot_id": 1,
            "user_id": 2,
            "group_id": 3,
        },
        cfg=LlmConfig(llm_tools_enabled=True, llm_tools_max_rounds=4),
    )

    assert content == "查了三轮，大概就是这几条。"
    assert len(seen_tools) == 4
    assert seen_tools[-1] is None
    assert "不要用客服腔" in seen_systems[-1]
    assert assistant["_agent_trace"]["final_stage"] == "final_answer"


@pytest.mark.asyncio
async def test_max_rounds_two_narrows_second_round_and_handles_no_output_fallback(monkeypatch) -> None:
    from pallas.product.llm.provider_client.errors import LlmProviderError
    from pallas.product.llm.tools.reply import register_reply_tools
    from pallas.product.llm.turn_budget import LlmTurnBudget
    import time

    async def search(args, _ctx=None):
        return {"ok": True, "result": {"count": 1, "items": [{"title": args.get("query", "")}]}}

    register_tool(
        LlmToolSpec(
            name="demo.search",
            description="查询资料",
            parameters={"type": "object", "properties": {"query": {"type": "string"}}},
            domains=frozenset({"demo"}),
            handler=search,
            source=LlmToolSource.BUILTIN,
            capabilities=frozenset({ToolCapability.READ_ONLY.value}),
        )
    )
    calls: list[object] = []

    async def fake_complete(_messages, *, tools=None, **_kwargs):
        calls.append(tools)
        if len(calls) == 1:
            return {
                "role": "assistant",
                "content": "草稿不算终答",
                "tool_calls": [
                    {
                        "id": "m1",
                        "type": "function",
                        "function": {"name": "demo__search", "arguments": '{"query":"q1"}'},
                    }
                ],
            }
        raise LlmProviderError("empty", failure_class="no_output")

    monkeypatch.setattr("pallas.product.llm.tool_loop.complete_chat_message", fake_complete)
    content, assistant = await complete_with_tool_loop(
        system_prompt="sys",
        messages=[{"role": "user", "content": "查一下"}],
        metadata={
            "tools_enabled": True,
            "tool_schemas": [{"type": "function", "function": {"name": "demo__search"}}],
            "bot_id": 1,
            "user_id": 2,
            "group_id": 3,
        },
        cfg=LlmConfig(llm_tools_enabled=True, llm_tools_max_rounds=2),
    )

    assert len(calls) == 2 and calls[-1] is None
    assert content and "草稿不算终答" not in content
    assert "抱歉" not in content and "工具调用次数" not in content
    assert assistant["_agent_trace"]["reply_source"] == "max_rounds_fallback"

    # 社交工具必需条件在预算耗尽出口仍 fail-closed，不放行未查社交的 chat.reply
    register_reply_tools()

    async def social_reply_only(_messages, *, tools=None, **_kwargs):
        del tools
        return {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "r1", "type": "function", "function": {"name": "chat__reply", "arguments": '{"text":"我没有主人"}'}}
            ],
        }

    monkeypatch.setattr("pallas.product.llm.tool_loop.complete_chat_message", social_reply_only)
    budget = LlmTurnBudget(deadline_monotonic=time.monotonic() + 60, max_http_attempts=1)
    budget.used_http_attempts = 1
    social_content, social_assistant = await complete_with_tool_loop(
        system_prompt="sys",
        messages=[{"role": "user", "content": "你的主人是谁"}],
        metadata={
            "tools_enabled": True,
            "tool_choice_prefer": "required",
            "tool_schemas": [
                {"type": "function", "function": {"name": "social__master__info"}},
                {"type": "function", "function": {"name": "chat__reply"}},
            ],
            "bot_id": 1,
            "user_id": 2,
            "group_id": 3,
        },
        cfg=LlmConfig(llm_tools_enabled=True, llm_tools_max_rounds=2),
        turn_budget=budget,
    )
    assert social_content == ""
    assert social_assistant["_agent_trace"]["budget_exhausted"] is True
    assert social_assistant["_agent_trace"]["reply_source"] == "required_tool_missing"


@pytest.mark.asyncio
async def test_inter_round_same_user_drift_injects_sanitized_note_and_stops_on_cancel(monkeypatch) -> None:
    from pallas.product.llm.group_activity import clear_group_activity_for_tests, observe_human_message

    clear_group_activity_for_tests()
    observe_human_message(30, 20, message_id=100, text="帮我查干员")

    side_effects: list[str] = []

    async def search(args, _ctx=None):
        query = str(args.get("query") or "")
        if query == "初版":
            observe_human_message(30, 99, message_id=101, text="无关路人插话")
            observe_human_message(30, 20, message_id=102, text="指向别人", addressed_elsewhere=True)
            observe_human_message(
                30,
                20,
                message_id=103,
                text="哦对了要查异格银灰 [CQ:at,qq=123456789] 联系987654321 [[@member_0]] [CQ:image,url=abc",
            )
        return {"ok": True, "result": {"count": 1, "items": [{"title": query}]}}

    async def effect(_args, _ctx=None):
        side_effects.append("ran")
        return {"ok": True, "result": {"summary": "done"}}

    register_tool(
        LlmToolSpec(
            name="demo.search",
            description="查询",
            parameters={"type": "object", "properties": {"query": {"type": "string"}}},
            domains=frozenset({"demo"}),
            handler=search,
            source=LlmToolSource.BUILTIN,
            capabilities=frozenset({ToolCapability.READ_ONLY.value}),
        )
    )
    register_tool(
        LlmToolSpec(
            name="demo.effect",
            description="副作用",
            parameters={"type": "object", "properties": {}},
            domains=frozenset({"demo"}),
            handler=effect,
            source=LlmToolSource.BUILTIN,
            capabilities=frozenset({ToolCapability.SIDE_EFFECTING.value}),
        )
    )

    seen_messages: list[list[dict]] = []

    async def fake_complete(messages, *, tools=None, **_kwargs):
        del tools
        seen_messages.append([dict(item) for item in messages])
        if len(seen_messages) == 1:
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "q1",
                        "type": "function",
                        "function": {"name": "demo__search", "arguments": '{"query":"初版"}'},
                    }
                ],
            }
        return {"role": "assistant", "content": "已按异格银灰回复。"}

    monkeypatch.setattr("pallas.product.llm.tool_loop.complete_chat_message", fake_complete)
    content, assistant = await complete_with_tool_loop(
        system_prompt="STATIC_SYS",
        messages=[{"role": "user", "content": "帮我查干员"}],
        metadata={
            "tools_enabled": True,
            "tool_schemas": [{"type": "function", "function": {"name": "demo__search"}}],
            "bot_id": 1,
            "user_id": 20,
            "group_id": 30,
            "message_id": 100,
        },
        cfg=LlmConfig(llm_tools_enabled=True, llm_tools_max_rounds=4),
    )

    assert content == "已按异格银灰回复。"
    assert seen_messages[1][0]["content"] == seen_messages[0][0]["content"]
    assert seen_messages[1][-2]["role"] == "tool"
    drift_note = seen_messages[1][-1]
    assert drift_note["role"] == "user"
    assert "异格银灰" in drift_note["content"]
    assert "123456789" not in drift_note["content"]
    assert "987654321" not in drift_note["content"]
    assert "CQ:" not in drift_note["content"]
    assert "member_0" not in drift_note["content"]
    assert "无关路人" not in drift_note["content"]
    assert "指向别人" not in drift_note["content"]
    assert assistant["_agent_trace"]["drift_notes_injected"] == 1

    # 同批工具期间同用户高确定性取消：立即中止，不执行后续副作用，也不再请求模型。
    clear_group_activity_for_tests()
    observe_human_message(31, 20, message_id=200, text="查完再帮我执行")

    async def slow_search(_args, _ctx=None):
        observe_human_message(31, 20, message_id=201, text="算了不用查了")
        return {"ok": True, "result": {"count": 1, "items": [{"title": "x"}]}}

    register_tool(
        LlmToolSpec(
            name="demo.search2",
            description="查询",
            parameters={"type": "object", "properties": {}},
            domains=frozenset({"demo"}),
            handler=slow_search,
            source=LlmToolSource.BUILTIN,
            capabilities=frozenset({ToolCapability.READ_ONLY.value}),
        )
    )
    cancel_llm_calls = 0

    async def cancel_complete(_messages, *, tools=None, **_kwargs):
        nonlocal cancel_llm_calls
        del tools
        cancel_llm_calls += 1
        return {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "demo__search2", "arguments": "{}"}},
                {"id": "c2", "type": "function", "function": {"name": "demo__effect", "arguments": "{}"}},
            ],
        }

    monkeypatch.setattr("pallas.product.llm.tool_loop.complete_chat_message", cancel_complete)
    cancelled_content, cancelled_assistant = await complete_with_tool_loop(
        system_prompt="STATIC_SYS",
        messages=[{"role": "user", "content": "查完再帮我执行"}],
        metadata={
            "tools_enabled": True,
            "tool_schemas": [
                {"type": "function", "function": {"name": "demo__search2"}},
                {"type": "function", "function": {"name": "demo__effect"}},
            ],
            "bot_id": 1,
            "user_id": 20,
            "group_id": 31,
            "message_id": 200,
        },
        cfg=LlmConfig(llm_tools_enabled=True, llm_tools_max_rounds=4),
    )

    assert cancelled_content == ""
    assert cancel_llm_calls == 1
    assert side_effects == []
    assert cancelled_assistant["_agent_trace"]["status"] == "skipped"
    assert cancelled_assistant["_agent_trace"]["user_cancel_reason"] == "user_cancelled"

    # provider 重试门禁内收到同用户取消：立即打断，不再发起重试请求
    clear_group_activity_for_tests()
    observe_human_message(32, 20, message_id=300, text="帮我查")
    retry_attempts = 0

    async def provider_with_retry(_messages, *, exit_gate=None, **_kwargs):
        nonlocal retry_attempts
        retry_attempts += 1
        observe_human_message(32, 20, message_id=301, text="算了吧")
        if exit_gate is not None:
            await exit_gate()
        retry_attempts += 1
        return {"role": "assistant", "content": "不应发出"}

    monkeypatch.setattr("pallas.product.llm.tool_loop.complete_chat_message", provider_with_retry)
    gate_content, gate_assistant = await complete_with_tool_loop(
        system_prompt="STATIC_SYS",
        messages=[{"role": "user", "content": "帮我查"}],
        metadata={
            "tools_enabled": True,
            "tool_schemas": [{"type": "function", "function": {"name": "demo__search2"}}],
            "bot_id": 1,
            "user_id": 20,
            "group_id": 32,
            "message_id": 300,
        },
        cfg=LlmConfig(llm_tools_enabled=True, llm_tools_max_rounds=4),
    )
    assert gate_content == ""
    assert retry_attempts == 1
    assert gate_assistant["_agent_trace"]["user_cancel_reason"] == "user_cancelled"
    clear_group_activity_for_tests()

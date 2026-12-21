from __future__ import annotations

from typing import Any

import pytest

from pallas.product.llm.config import LlmConfig
from pallas.product.llm.tool_loop import complete_with_tool_loop
from pallas.product.llm.tools.contracts import ToolCapability
from pallas.product.llm.tools.registry import (
    LlmToolSource,
    LlmToolSpec,
    clear_tool_registry,
    register_tool,
)


@pytest.fixture(autouse=True)
def reset_tools() -> None:
    from pallas.product.llm.tools.pending_args import clear_pending_tool_drafts_for_tests

    clear_tool_registry()
    clear_pending_tool_drafts_for_tests()
    yield
    clear_pending_tool_drafts_for_tests()
    clear_tool_registry()


def register_query_tool(name: str, handler, *, properties=None) -> None:
    register_tool(
        LlmToolSpec(
            name=name,
            description=name,
            parameters={"type": "object", "properties": properties or {}},
            domains=frozenset({"demo"}),
            handler=handler,
            source=LlmToolSource.BUILTIN,
            capabilities=frozenset({ToolCapability.READ_ONLY.value}),
        )
    )


def make_responses(*items: dict[str, Any]) -> dict[str, Any]:
    return {"items": iter(items)}


async def run_tool_loop(
    monkeypatch: pytest.MonkeyPatch,
    tool_names: list[str],
    responses: dict[str, Any],
    *,
    messages: list[list[dict[str, Any]]] | None = None,
    group_id: int = 3,
) -> tuple[str, dict[str, Any]]:
    async def fake_complete(current_messages, *, tools=None, **_kwargs):
        del tools
        if messages is not None:
            messages.append([dict(item) for item in current_messages])
        return next(responses["items"])

    monkeypatch.setattr("pallas.product.llm.tool_loop.complete_chat_message", fake_complete)
    return await complete_with_tool_loop(
        system_prompt="sys",
        messages=[{"role": "user", "content": "查资料"}],
        metadata={
            "tools_enabled": True,
            "tool_schemas": [{"type": "function", "function": {"name": name}} for name in tool_names],
            "bot_id": 1,
            "user_id": 2,
            "group_id": group_id,
        },
        cfg=LlmConfig(
            llm_base_url="http://example.test/v1",
            llm_model="demo",
            llm_tools_enabled=True,
            llm_tools_max_rounds=4,
        ),
    )


@pytest.mark.asyncio
async def test_parallel_queries_keep_success_and_failure_results(monkeypatch: pytest.MonkeyPatch) -> None:
    executed: list[str] = []

    async def skill_handler(_args, _ctx=None):
        executed.append("skill")
        return {"ok": True, "result": {"items": ["技能甲"], "summary": "技能甲是群攻。"}}

    async def announce_handler(_args, _ctx=None):
        executed.append("announce")
        return {"ok": False, "error": "source_unavailable"}

    register_query_tool("demo.skill", skill_handler)
    register_query_tool("demo.announce", announce_handler)
    captured: list[list[dict[str, Any]]] = []
    content, assistant = await run_tool_loop(
        monkeypatch,
        ["demo__skill", "demo__announce"],
        make_responses(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "skill-1",
                        "type": "function",
                        "function": {"name": "demo__skill", "arguments": '{"query":"技能甲"}'},
                    },
                    {
                        "id": "announce-1",
                        "type": "function",
                        "function": {"name": "demo__announce", "arguments": "{}"},
                    },
                ],
            },
            {"role": "assistant", "content": "技能甲是群攻；公告暂时查不到。"},
        ),
        messages=captured,
    )

    assert content == "技能甲是群攻；公告暂时查不到。"
    assert executed == ["skill", "announce"]
    trace = assistant["_agent_trace"]
    assert trace["successful_query_call_count"] == 1
    assert trace["failed_tool_call_count"] == 1
    second_prompt = str(captured[1])
    assert "技能甲是群攻" in second_prompt
    assert "source_unavailable" in second_prompt
    from pallas.product.llm.assembler import assemble_tool_bundle

    scope = {"task": "llm_chat", "bot_id": 1, "group_id": 3, "user_id": 2}
    followup = assemble_tool_bundle(user_text="那技能乙呢？", **scope)
    assert followup["query_followup"] == {"tool": "demo.skill", "previous": "技能甲"}
    assert "demo__skill" in {item["function"]["name"] for item in followup["tool_schemas"]}
    assert not followup.get("tool_choice_prefer")
    assert not assemble_tool_bundle(user_text="那技能乙呢？", **{**scope, "user_id": 9}).get("query_followup")


@pytest.mark.asyncio
async def test_readonly_timeout_retries_once_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm import task_metrics

    task_metrics.clear_llm_task_metrics_for_tests()
    calls: list[int] = []

    async def flaky(_args, _ctx=None):
        calls.append(len(calls) + 1)
        if len(calls) == 1:
            return {"ok": False, "error": "tool_timeout"}
        return {"ok": True, "result": {"text": "恢复成功"}}

    register_query_tool("demo.flaky", flaky)
    content, assistant = await run_tool_loop(
        monkeypatch,
        ["demo__flaky"],
        make_responses(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "flaky-1",
                        "type": "function",
                        "function": {"name": "demo__flaky", "arguments": "{}"},
                    }
                ],
            },
            {"role": "assistant", "content": "查到了：恢复成功。"},
        ),
    )

    assert content == "查到了：恢复成功。"
    assert task_metrics.llm_task_metrics_snapshot()["by_tool"] == {"demo.flaky": {"retry_ok": 1}}
    assert calls == [1, 2]
    trace = assistant["_agent_trace"]
    assert trace["tool_retry_count"] == 1
    assert trace["successful_query_call_count"] == 1
    assert trace["failed_tool_call_count"] == 0


@pytest.mark.asyncio
async def test_readonly_timeout_retry_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    async def always_timeout(_args, _ctx=None):
        calls.append(len(calls) + 1)
        return {"ok": False, "error": "tool_timeout"}

    register_query_tool("demo.timeout", always_timeout, properties={"query": {"type": "string"}})
    content, assistant = await run_tool_loop(
        monkeypatch,
        ["demo__timeout"],
        make_responses(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "timeout-1",
                        "type": "function",
                        "function": {"name": "demo__timeout", "arguments": "{}"},
                    }
                ],
            },
            {
                "role": "assistant",
                "tool_calls": [{
                    "id": "timeout-2",
                    "type": "function",
                    "function": {"name": "demo__timeout", "arguments": '{"query":"新公告"}'},
                }],
            },
            {"role": "assistant", "content": "公告暂时查不到。"},
        ),
    )

    assert content == "公告暂时查不到。"
    assert calls == [1, 2, 3]
    trace = assistant["_agent_trace"]
    assert trace["tool_retry_count"] == 1
    assert trace["failed_tool_call_count"] == 2
    assert trace["rounds"][1]["calls"][0]["retry_skipped"] == "turn_retry_limit"
    assert trace["rounds"][0]["calls"][0]["error"] == "tool_timeout"


@pytest.mark.asyncio
async def test_retry_cooldown_is_scoped_and_recovers(monkeypatch):
    from pallas.product.llm.tools import retry_history

    now = 1000
    monkeypatch.setattr(retry_history, "monotonic", lambda: now)
    error = "tool_timeout"
    calls = []

    async def handler(_args, _ctx=None):
        calls.append(error)
        return {"ok": not error, "error": error}

    register_query_tool("demo.lookup", handler)

    async def query(group=3):
        call = {"id": "q", "type": "function", "function": {"name": "demo__lookup", "arguments": "{}"}}
        _, assistant = await run_tool_loop(
            monkeypatch,
            ["demo__lookup"],
            make_responses({"role": "assistant", "tool_calls": [call]}, {"role": "assistant", "content": "结束"}),
            group_id=group,
        )
        return assistant["_agent_trace"]["rounds"][0]["calls"][0]

    assert (await query())["retry_count"] == 1
    assert (await query())["retry_count"] == 1
    assert (await query())["retry_skipped"] == "recent_failures"
    assert len(calls) == 5
    assert (await query(4))["retry_count"] == 1
    now += 121
    assert (await query())["retry_count"] == 1
    await query()
    error = ""
    assert (await query())["ok"]
    error = "tool_timeout"
    assert (await query())["retry_count"] == 1
    error = "rate_limited"
    assert (await query())["retry_skipped"] == "rate_limited"


@pytest.mark.asyncio
async def test_side_effect_timeout_is_never_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    async def side_fail(_args, _ctx=None):
        calls.append(len(calls) + 1)
        return {"ok": False, "error": "tool_timeout"}

    register_tool(
        LlmToolSpec(
            name="demo.side_fail",
            description="副作用工具",
            parameters={"type": "object", "properties": {}},
            domains=frozenset({"demo"}),
            handler=side_fail,
            source=LlmToolSource.BUILTIN,
            capabilities=frozenset({ToolCapability.SIDE_EFFECTING.value}),
        )
    )
    content, assistant = await run_tool_loop(
        monkeypatch,
        ["demo__side_fail"],
        make_responses(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "side-1",
                        "type": "function",
                        "function": {"name": "demo__side_fail", "arguments": "{}"},
                    }
                ],
            },
            {"role": "assistant", "content": "动作没执行成功。"},
        ),
    )

    assert content == "动作没执行成功。"
    assert calls == [1]
    trace = assistant["_agent_trace"]
    assert trace["tool_retry_count"] == 0
    assert trace["failed_tool_call_count"] == 1

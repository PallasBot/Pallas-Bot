from __future__ import annotations

import pytest

from pallas.product.llm.tools.arguments import (
    MAX_TOOL_CALLS_PER_RESPONSE,
    normalize_and_validate_tool_arguments,
    parse_tool_arguments_strict,
)


def test_nested_required_path():
    schema = {"properties": {"addresses": {"type": "array", "items": {"type": "object", "required": ["city"]}}}}
    _, errors = normalize_and_validate_tool_arguments(schema, {"addresses": [{"city": "上海"}, {}]})
    assert errors == {"addresses": "addresses[1].city: missing_required"}


def test_parse_tool_arguments_strict_distinguishes_empty_and_broken_json() -> None:
    assert parse_tool_arguments_strict(None) == ({}, "")
    assert parse_tool_arguments_strict("") == ({}, "")
    assert parse_tool_arguments_strict('{"name":"amiya"}') == ({"name": "amiya"}, "")
    assert parse_tool_arguments_strict('["not", "object"]') == ({}, "invalid_arguments_json")
    assert parse_tool_arguments_strict("{bad") == ({}, "invalid_arguments_json")


def test_normalize_and_validate_coerces_numbers_and_validates_constraints() -> None:
    schema = {
        "type": "object",
        "properties": {
            "limit": {"type": "integer", "minimum": 1, "maximum": 10},
            "ratio": {"type": "number", "minimum": 0},
            "mode": {"type": "string", "enum": ["fast", "full"]},
            "query": {"type": "string", "minLength": 2, "maxLength": 5},
            "tags": {"type": "array", "maxItems": 2, "items": {"type": "string"}},
            "meta": {
                "type": "object",
                "properties": {"count": {"type": "integer"}},
            },
        },
        "additionalProperties": False,
    }

    normalized, errors = normalize_and_validate_tool_arguments(
        schema,
        {"limit": "3", "ratio": "1.5", "mode": "fast", "query": "abc", "tags": ["a"], "meta": {"count": "2"}},
    )
    assert errors == {}
    assert normalized == {
        "limit": 3,
        "ratio": 1.5,
        "mode": "fast",
        "query": "abc",
        "tags": ["a"],
        "meta": {"count": 2},
    }

    _, errors = normalize_and_validate_tool_arguments(
        schema,
        {
            "limit": 11,
            "mode": "slow",
            "query": "x",
            "tags": ["a", "b", "c"],
            "meta": {"count": "bad"},
            "extra": 1,
        },
    )
    assert errors["limit"].endswith("above_maximum")
    assert errors["mode"].endswith("value_not_allowed")
    assert errors["query"].endswith("too_short")
    assert errors["tags"].endswith("too_many_items")
    assert errors["meta"].endswith("expected_integer")
    assert errors["extra"] == "unexpected_argument"


@pytest.mark.asyncio
async def test_tool_loop_rejects_broken_json_then_allows_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm.config import LlmConfig
    from pallas.product.llm.tool_loop import complete_with_tool_loop
    from pallas.product.llm.tools.registry import LlmToolSource, LlmToolSpec, clear_tool_registry, register_tool

    clear_tool_registry()
    calls: list[str] = []

    async def handler(args, _ctx=None):
        calls.append(str(args["value"]))
        return {"ok": True, "result": {"value": args["value"]}}

    try:
        register_tool(
            LlmToolSpec(
                name="demo.echo",
                description="echo",
                parameters={
                    "type": "object",
                    "properties": {"value": {"type": "string"}},
                    "required": ["value"],
                },
                domains=frozenset({"demo"}),
                handler=handler,
                source=LlmToolSource.BUILTIN,
            )
        )
        responses = iter([
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "bad-1",
                        "type": "function",
                        "function": {"name": "demo__echo", "arguments": "{broken"},
                    }
                ],
            },
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "good-1",
                        "type": "function",
                        "function": {"name": "demo__echo", "arguments": '{"value":"ok"}'},
                    }
                ],
            },
            {"role": "assistant", "content": "完成了。"},
        ])

        async def fake_complete(messages, *, tools=None, **_kwargs):
            del messages, tools
            return next(responses)

        monkeypatch.setattr("pallas.product.llm.tool_loop.complete_chat_message", fake_complete)
        content, assistant = await complete_with_tool_loop(
            system_prompt="sys",
            messages=[{"role": "user", "content": "调用工具"}],
            metadata={
                "tools_enabled": True,
                "tool_schemas": [{"type": "function", "function": {"name": "demo__echo"}}],
                "bot_id": 1,
                "group_id": 2,
                "user_id": 3,
            },
            cfg=LlmConfig(
                llm_base_url="http://example.test/v1",
                llm_model="demo",
                llm_tools_enabled=True,
                llm_tools_max_rounds=4,
            ),
        )

        assert content == "完成了。"
        assert calls == ["ok"]
        trace = assistant["_agent_trace"]
        assert trace["invalid_arguments_rejected"] == 1
        assert trace["rounds"][0]["calls"][0]["error"] == "invalid_arguments_json"
        assert trace["rounds"][1]["calls"][0]["ok"] is True
    finally:
        clear_tool_registry()


@pytest.mark.asyncio
async def test_tool_loop_validates_types_and_retries_with_normalized_value(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm.config import LlmConfig
    from pallas.product.llm.tool_loop import complete_with_tool_loop
    from pallas.product.llm.tools.registry import LlmToolSource, LlmToolSpec, clear_tool_registry, register_tool

    clear_tool_registry()
    received: list[int] = []

    async def handler(args, _ctx=None):
        received.append(args["limit"])
        return {"ok": True, "result": {"limit": args["limit"]}}

    try:
        register_tool(
            LlmToolSpec(
                name="demo.limit",
                description="limit",
                parameters={
                    "type": "object",
                    "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 5}},
                    "required": ["limit"],
                },
                domains=frozenset({"demo"}),
                handler=handler,
                source=LlmToolSource.BUILTIN,
            )
        )
        responses = iter([
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "bad-1",
                        "type": "function",
                        "function": {"name": "demo__limit", "arguments": '{"limit":"bad"}'},
                    }
                ],
            },
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "good-1",
                        "type": "function",
                        "function": {"name": "demo__limit", "arguments": '{"limit":"2"}'},
                    }
                ],
            },
            {"role": "assistant", "content": "好了。"},
        ])

        async def fake_complete(messages, *, tools=None, **_kwargs):
            del messages, tools
            return next(responses)

        monkeypatch.setattr("pallas.product.llm.tool_loop.complete_chat_message", fake_complete)
        content, assistant = await complete_with_tool_loop(
            system_prompt="sys",
            messages=[{"role": "user", "content": "调用工具"}],
            metadata={
                "tools_enabled": True,
                "tool_schemas": [{"type": "function", "function": {"name": "demo__limit"}}],
                "bot_id": 1,
                "group_id": 2,
                "user_id": 3,
            },
            cfg=LlmConfig(
                llm_base_url="http://example.test/v1",
                llm_model="demo",
                llm_tools_enabled=True,
                llm_tools_max_rounds=4,
            ),
        )

        assert content == "好了。"
        assert received == [2]
        trace = assistant["_agent_trace"]
        assert trace["invalid_arguments_rejected"] == 1
        bad_result = trace["rounds"][0]["calls"][0]
        assert bad_result["error"] == "invalid_tool_arguments"
    finally:
        clear_tool_registry()


@pytest.mark.asyncio
async def test_tool_loop_caps_calls_per_response_and_injects_failure_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm.config import LlmConfig
    from pallas.product.llm.tool_loop import complete_with_tool_loop
    from pallas.product.llm.tools.contracts import ToolCapability
    from pallas.product.llm.tools.registry import LlmToolSource, LlmToolSpec, clear_tool_registry, register_tool

    clear_tool_registry()
    executed: list[int] = []

    async def handler(args, _ctx=None):
        executed.append(int(args["index"]))
        return {"ok": True, "result": {"index": args["index"]}}

    try:
        register_tool(
            LlmToolSpec(
                name="demo.action",
                description="action",
                parameters={
                    "type": "object",
                    "properties": {"index": {"type": "integer"}},
                    "required": ["index"],
                },
                domains=frozenset({"demo"}),
                handler=handler,
                source=LlmToolSource.BUILTIN,
                capabilities=frozenset({ToolCapability.SIDE_EFFECTING.value}),
            )
        )
        calls = [
            {
                "id": f"call-{index}",
                "type": "function",
                "function": {"name": "demo__action", "arguments": f'{{"index":{index}}}'},
            }
            for index in range(MAX_TOOL_CALLS_PER_RESPONSE + 1)
        ]
        responses = iter([
            {"role": "assistant", "content": "", "tool_calls": calls},
            {"role": "assistant", "content": "已经处理。"},
        ])
        captured: list[list[dict]] = []

        async def fake_complete(messages, *, tools=None, **_kwargs):
            captured.append([dict(item) for item in messages])
            del tools
            return next(responses)

        monkeypatch.setattr("pallas.product.llm.tool_loop.complete_chat_message", fake_complete)
        content, assistant = await complete_with_tool_loop(
            system_prompt="sys",
            messages=[{"role": "user", "content": "批量执行"}],
            metadata={
                "tools_enabled": True,
                "tool_schemas": [{"type": "function", "function": {"name": "demo__action"}}],
                "bot_id": 1,
                "group_id": 2,
                "user_id": 3,
            },
            cfg=LlmConfig(
                llm_base_url="http://example.test/v1",
                llm_model="demo",
                llm_tools_enabled=True,
                llm_tools_max_rounds=4,
            ),
        )

        assert content == ""
        assert len(executed) == MAX_TOOL_CALLS_PER_RESPONSE
        trace = assistant["_agent_trace"]
        assert trace["tool_call_limit_blocked"] == 1
        assert trace["rounds"][0]["calls"][-1]["error"] == "too_many_tool_calls"
        assert any("工具结果约束" in str(message.get("content") or "") for message in captured[1])
    finally:
        clear_tool_registry()

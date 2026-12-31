"""Theo 串文启发的 Agent 工具失败离线回放。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from pallas.product.llm.config import LlmConfig
from pallas.product.llm.tool_loop import complete_with_tool_loop
from pallas.product.llm.tools.bootstrap import reset_llm_tools_bootstrap_for_tests
from pallas.product.llm.tools.contracts import ToolCapability
from pallas.product.llm.tools.registry import LlmToolSource, LlmToolSpec, clear_tool_registry, register_tool

FIXTURE = Path(__file__).with_name("fixtures") / "theo_tooling_failures.json"
_TOOL_FAILURE_CONTRACT = "【工具结果约束】上一轮有工具调用失败或未执行。"


@pytest.fixture(autouse=True)
def reset_tools() -> None:
    reset_llm_tools_bootstrap_for_tests()
    clear_tool_registry()
    yield
    reset_llm_tools_bootstrap_for_tests()
    clear_tool_registry()


@pytest.mark.asyncio
async def test_tool_failure_contract_stays_system_instruction(monkeypatch: pytest.MonkeyPatch) -> None:
    case = json.loads(FIXTURE.read_text(encoding="utf-8"))
    calls: list[list[dict[str, object]]] = []

    async def fail_tool(_args, _ctx=None):
        raise RuntimeError(case["tool_failure"])

    register_tool(
        LlmToolSpec(
            name=case["tool_name"].replace("__", "."),
            description="离线失败工具",
            parameters={"type": "object", "properties": {}},
            domains=frozenset({"demo"}),
            handler=fail_tool,
            source=LlmToolSource.BUILTIN,
            capabilities=frozenset({ToolCapability.READ_ONLY.value}),
        )
    )

    async def complete(messages, *, tools=None, **_kwargs):
        del tools
        calls.append([dict(message) for message in messages])
        if len(calls) == 1:
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "failure-1",
                        "type": "function",
                        "function": {"name": case["tool_name"], "arguments": "{}"},
                    }
                ],
            }
        return {"role": "assistant", "content": case["expected"]["final_reply"]}

    from pallas.product.llm import tool_loop

    monkeypatch.setattr(tool_loop, "complete_chat_message", complete)
    content, _assistant = await complete_with_tool_loop(
        system_prompt=case["system_prompt"],
        messages=[{"role": "user", "content": case["user_message"]}],
        metadata={
            "tools_enabled": True,
            "tool_schemas": [{"type": "function", "function": {"name": case["tool_name"]}}],
            "bot_id": 1,
            "user_id": 2,
            "group_id": 3,
        },
        cfg=LlmConfig(llm_tools_enabled=True, llm_tools_max_rounds=2),
    )

    assert content == case["expected"]["final_reply"]
    assert len(calls) == 2
    retry_messages = calls[1]
    assert [message["content"] for message in retry_messages if message["role"] == "user"] == case["expected"][
        "user_messages"
    ]
    assert any(
        message["role"] == case["expected"]["internal_instruction_role"]
        and _TOOL_FAILURE_CONTRACT in str(message["content"])
        for message in retry_messages
    )

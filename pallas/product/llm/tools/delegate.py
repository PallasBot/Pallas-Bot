from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

from pallas.product.llm.orchestration.subagent import TIMEOUT, create_subagent_run, run_subagent_job
from pallas.product.llm.tools.registry import LlmToolSpec, register_tool

if TYPE_CHECKING:
    from pallas.product.llm.tools.context import ToolInvokeContext


def register_delegate_tool() -> None:
    register_tool(
        LlmToolSpec(
            name="agent.delegate",
            description=(
                "委派独立的只读研究任务，同步返回子代理文本产物。可使用时间、网页搜索/抓取、"
                "群记忆/群历史及人物档案查询等只读工具；不要传入隐私，结果上限约 30 秒。"
            ),
            parameters={
                "type": "object",
                "properties": {"goal": {"type": "string", "minLength": 1, "maxLength": 1000}},
                "required": ["goal"],
                "additionalProperties": False,
            },
            domains=frozenset({"task", "chat"}),
            hints=frozenset({"委派", "子代理", "独立调研", "agent.delegate"}),
            visibility="deferred",
            handler=handle_delegate,
            capabilities=frozenset({"read_only", "external_network"}),
            max_execution_ms=(TIMEOUT + 1) * 1000,
        )
    )


async def handle_delegate(arguments: dict[str, Any], context: ToolInvokeContext | None = None) -> dict[str, Any]:
    goal = arguments.get("goal")
    if set(arguments) != {"goal"} or not isinstance(goal, str) or not 1 <= len(goal.strip()) <= 1000:
        return {"ok": False, "error": "invalid_goal"}
    run = create_subagent_run(f"delegate-{uuid.uuid4().hex[:12]}", allowed_tools=None)
    job = await run_subagent_job(run, [goal], context=context)
    ok = job.status == "completed"
    return {"ok": ok, "error": "" if ok else job.status, "result": job.model_dump(mode="json")}

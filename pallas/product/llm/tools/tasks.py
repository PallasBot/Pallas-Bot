from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from pallas.product.llm.orchestration.task_store import TaskStoreError, cancel_task, create_reminder, get_task
from pallas.product.llm.tools.contracts import ToolCapability
from pallas.product.llm.tools.registry import LlmToolSpec, register_tool

if TYPE_CHECKING:
    from pallas.product.llm.orchestration.models import TaskRecord
    from pallas.product.llm.tools.context import ToolInvokeContext


def _owner(context: ToolInvokeContext | None) -> tuple[int, int, int] | None:
    if context is None:
        return None
    if any(not hasattr(context, field) for field in ("bot_id", "group_id", "user_id")):
        return None
    bot_id = getattr(context, "bot_id", None)
    group_id = getattr(context, "group_id", None)
    user_id = getattr(context, "user_id", None)
    if (
        isinstance(bot_id, bool)
        or not isinstance(bot_id, int)
        or bot_id <= 0
        or (group_id is not None and (isinstance(group_id, bool) or not isinstance(group_id, int) or group_id < 0))
        or isinstance(user_id, bool)
        or not isinstance(user_id, int)
        or user_id <= 0
    ):
        return None
    return bot_id, 0 if group_id is None else group_id, user_id


def task_result(task: TaskRecord) -> dict[str, Any]:
    result = task.model_dump(mode="json")
    result["result_preview"] = task.status
    return result


def register_task_tools() -> None:
    register_tool(
        LlmToolSpec(
            name="task.create",
            description="创建一条到期后可在本会话查询的一次性提醒。",
            parameters={
                "type": "object",
                "properties": {
                    "text": {"type": "string", "minLength": 1, "maxLength": 200},
                    "run_at": {"type": "integer"},
                },
                "required": ["text", "run_at"],
                "additionalProperties": False,
            },
            domains=frozenset({"task", "chat"}),
            handler=handle_task_create,
            capabilities=frozenset({ToolCapability.SIDE_EFFECTING.value, ToolCapability.BACKGROUND_TASK.value}),
            hints=frozenset({"提醒我", "提醒一下", "提醒下", "定个提醒", "设个提醒", "帮我提醒"}),
            approval_required=True,
        )
    )
    register_tool(
        LlmToolSpec(
            name="task.cancel",
            description="取消一个后台任务。",
            parameters={"type": "object", "properties": {"task_id": {"type": "string"}}, "required": ["task_id"]},
            domains=frozenset({"task"}),
            handler=handle_task_cancel,
            capabilities=frozenset({ToolCapability.SIDE_EFFECTING.value, ToolCapability.BACKGROUND_TASK.value}),
            approval_required=True,
        )
    )
    register_tool(
        LlmToolSpec(
            name="task.status",
            description="查看后台任务状态。",
            parameters={"type": "object", "properties": {"task_id": {"type": "string"}}, "required": ["task_id"]},
            domains=frozenset({"task"}),
            handler=handle_task_status,
            capabilities=frozenset({ToolCapability.READ_ONLY.value}),
            hints=frozenset({"任务状态", "查看任务", "查看提醒", "提醒状态", "task.status"}),
        )
    )


async def handle_task_create(arguments: dict[str, Any], context: ToolInvokeContext | None = None) -> dict[str, Any]:
    owner = _owner(context)
    if owner is None:
        return {"ok": False, "error": "task_context_required"}
    try:
        task = await asyncio.to_thread(
            create_reminder,
            bot_id=owner[0],
            group_id=owner[1],
            user_id=owner[2],
            text=(arguments or {}).get("text"),
            run_at=(arguments or {}).get("run_at"),
        )
    except ValueError:
        return {"ok": False, "error": "invalid_reminder"}
    except TaskStoreError:
        return {"ok": False, "error": "task_store_error"}
    return {"ok": True, "result": task_result(task)}


async def handle_task_cancel(arguments: dict[str, Any], context: ToolInvokeContext | None = None) -> dict[str, Any]:
    owner = _owner(context)
    if owner is None:
        return {"ok": False, "error": "task_context_required", "result": None}
    try:
        task = await asyncio.to_thread(cancel_task, str((arguments or {}).get("task_id") or ""), owner=owner)
    except TaskStoreError:
        return {"ok": False, "error": "task_store_error", "result": None}
    return {
        "ok": task is not None,
        "error": "" if task else "task_not_found",
        "result": task_result(task) if task else None,
    }


async def handle_task_status(arguments: dict[str, Any], context: ToolInvokeContext | None = None) -> dict[str, Any]:
    owner = _owner(context)
    if owner is None:
        return {"ok": False, "error": "task_context_required", "result": None}
    try:
        task = await asyncio.to_thread(get_task, str((arguments or {}).get("task_id") or ""), owner=owner)
    except TaskStoreError:
        return {"ok": False, "error": "task_store_error", "result": None}
    return {
        "ok": task is not None,
        "error": "" if task else "task_not_found",
        "result": task_result(task) if task else None,
    }

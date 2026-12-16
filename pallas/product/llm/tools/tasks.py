from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any

from pallas.product.llm.orchestration.task_store import (
    TaskStoreError,
    cancel_task,
    create_reminder,
    get_task,
    list_owner_tasks,
)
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
    for name, field, description, handler in (
        ("task.wait", "seconds", "等待指定秒数后在原群继续当前会话一次。", handle_task_wait),
        (
            "task.schedule",
            "run_at",
            "在指定 Unix 时间戳（秒）到达时在原群继续会话一次。",
            handle_task_schedule,
        ),
    ):
        register_tool(
            LlmToolSpec(
                name=name,
                description=description + "限未来七天，text 须逐字保留用户指定的事项，不含时间和提醒指令。",
                parameters={
                    "type": "object",
                    "properties": {
                        "text": {"type": "string", "minLength": 1, "maxLength": 200},
                        field: {"type": "integer", "minimum": 1},
                    },
                    "required": ["text", field],
                    "additionalProperties": False,
                },
                domains=frozenset({"task", "chat"}),
                handler=handler,
                capabilities=frozenset({ToolCapability.SIDE_EFFECTING.value, ToolCapability.BACKGROUND_TASK.value}),
                visibility="deferred",
                approval_required=True,
            )
        )
    register_tool(
        LlmToolSpec(
            name="task.create",
            description="创建一条到期后主动提醒的一次性提醒（执行前会请用户明确确认）。",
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
            description="取消一个当前用户创建的未完成提醒或会话任务。需要先查询真实 task_id。",
            parameters={"type": "object", "properties": {"task_id": {"type": "string"}}, "required": ["task_id"]},
            domains=frozenset({"task", "chat"}),
            handler=handle_task_cancel,
            capabilities=frozenset({ToolCapability.SIDE_EFFECTING.value, ToolCapability.BACKGROUND_TASK.value}),
            hints=frozenset({"取消提醒", "取消任务", "取消唤醒", "删掉提醒", "task.cancel"}),
            approval_required=True,
        )
    )
    register_tool(
        LlmToolSpec(
            name="task.list",
            description="列出当前用户在本会话创建的未完成提醒和定时任务。",
            parameters={"type": "object", "properties": {}, "required": []},
            domains=frozenset({"task", "chat"}),
            handler=handle_task_list,
            capabilities=frozenset({ToolCapability.READ_ONLY.value}),
            hints=frozenset({"我的提醒", "提醒列表", "任务列表", "列出提醒", "有哪些提醒", "查提醒"}),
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
    return await create_timed_task("reminder", arguments, context)


async def handle_task_wait(arguments: dict[str, Any], context: ToolInvokeContext | None = None) -> dict[str, Any]:
    seconds = arguments.get("seconds")
    if type(seconds) is not int or not 1 <= seconds <= 604800 or set(arguments) != {"text", "seconds"}:
        return {"ok": False, "error": "invalid_wait"}
    return await create_timed_task(
        "task.wait", {"text": arguments["text"], "run_at": int(time.time()) + seconds}, context
    )


async def handle_task_schedule(arguments: dict[str, Any], context: ToolInvokeContext | None = None) -> dict[str, Any]:
    if set(arguments) != {"text", "run_at"}:
        return {"ok": False, "error": "invalid_schedule"}
    return await create_timed_task("task.schedule", arguments, context)


async def create_timed_task(name: str, arguments: dict[str, Any], context: ToolInvokeContext | None) -> dict[str, Any]:
    owner = _owner(context)
    if owner is None or (name != "reminder" and not owner[1]):
        return {"ok": False, "error": "task_context_required"}
    if name != "reminder" and (context is None or not context.is_tool_approved(name)):
        return {"ok": False, "error": "approval_required"}
    try:
        task = await asyncio.to_thread(
            create_reminder,
            name=name,
            wake_request_id=(context.request_id if context is not None and context.request_id else ""),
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


async def handle_task_list(arguments: dict[str, Any], context: ToolInvokeContext | None = None) -> dict[str, Any]:
    del arguments
    owner = _owner(context)
    if owner is None:
        return {"ok": False, "error": "task_context_required", "result": None}
    try:
        tasks = await asyncio.to_thread(list_owner_tasks, owner, limit=20)
    except TaskStoreError:
        return {"ok": False, "error": "task_store_error", "result": None}
    return {"ok": True, "result": {"tasks": [task_result(task) for task in tasks]}}

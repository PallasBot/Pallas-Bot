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
            description="创建未来七天内的一次性提醒。时间或事项不清先追问，不猜时间；执行前请用户明确确认。",
            parameters={
                "type": "object",
                "properties": {
                    "text": {"type": "string", "minLength": 1, "maxLength": 200},
                    "run_at": {"type": "integer", "description": "提醒时间，按北京时间换算为 Unix 秒级时间戳。"},
                },
                "required": ["text", "run_at"],
                "additionalProperties": False,
            },
            domains=frozenset({"task", "chat"}),
            handler=handle_task_create,
            capabilities=frozenset({ToolCapability.SIDE_EFFECTING.value, ToolCapability.BACKGROUND_TASK.value}),
            hints=frozenset({
                "提醒我",
                "提醒一下",
                "提醒下",
                "定个提醒",
                "设个提醒",
                "帮我提醒",
                "叫我起床",
                "喊我起床",
                "定个闹钟",
            }),
            approval_required=True,
        )
    )
    register_tool(
        LlmToolSpec(
            name="task.followup",
            description=(
                "安排一次经当前用户明确确认后生效的主动跟进，在指定时间回到原群结合上下文询问进展。"
                "仅限群聊，限未来七天；repeat_sec 可选，按间隔重复直到过期。"
                "用户只提到考试、面试等计划时，可以先问是否需要跟进，不调用工具；同意后问清具体时间。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "text": {"type": "string", "minLength": 1, "maxLength": 200},
                    "run_at": {"type": "integer"},
                    "repeat_sec": {"type": "integer", "minimum": 3600, "maximum": 604800},
                },
                "required": ["text", "run_at"],
                "additionalProperties": False,
            },
            domains=frozenset({"task", "chat"}),
            handler=handle_task_followup,
            capabilities=frozenset({
                ToolCapability.SIDE_EFFECTING.value,
                ToolCapability.BACKGROUND_TASK.value,
                ToolCapability.PROACTIVE_SEND.value,
            }),
            hints=frozenset({"主动跟进", "跟进一下", "问问进展", "后来问我", "回头问问", "持续关注"}),
            approval_required=True,
        )
    )
    register_tool(
        LlmToolSpec(
            name="task.cancel",
            description="先用 task.list 按创建时间定位提醒。有歧义先询问，用真实 task_id 经确认后取消。",
            parameters={"type": "object", "properties": {"task_id": {"type": "string"}}, "required": ["task_id"]},
            domains=frozenset({"task", "chat"}),
            handler=handle_task_cancel,
            capabilities=frozenset({ToolCapability.SIDE_EFFECTING.value, ToolCapability.BACKGROUND_TASK.value}),
            hints=frozenset({
                "取消提醒",
                "取消任务",
                "取消唤醒",
                "取消跟进",
                "删掉提醒",
                "取消刚才那个提醒",
                "取消上一个提醒",
                "取消刚才的提醒",
                "task.cancel",
            }),
            approval_required=True,
        )
    )
    register_tool(
        LlmToolSpec(
            name="task.list",
            description="列出当前用户在本会话创建的未完成提醒、主动跟进和定时任务。",
            parameters={"type": "object", "properties": {}, "required": []},
            domains=frozenset({"task", "chat"}),
            handler=handle_task_list,
            capabilities=frozenset({ToolCapability.READ_ONLY.value}),
            hints=frozenset({
                "我的提醒",
                "提醒列表",
                "任务列表",
                "列出提醒",
                "有哪些提醒",
                "有什么提醒",
                "查提醒",
                "我的跟进",
            }),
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


async def handle_task_followup(arguments: dict[str, Any], context: ToolInvokeContext | None = None) -> dict[str, Any]:
    if not isinstance(arguments, dict) or not set(arguments) <= {"text", "run_at", "repeat_sec"}:
        return {"ok": False, "error": "invalid_followup"}
    if not {"text", "run_at"} <= set(arguments):
        return {"ok": False, "error": "invalid_followup"}
    owner = _owner(context)
    if owner is None:
        return {"ok": False, "error": "task_context_required"}
    if not owner[1]:
        return {"ok": False, "error": "followup_group_required"}
    if context is None or not context.is_tool_approved("task.followup"):
        return {"ok": False, "error": "approval_required"}
    return await create_timed_task("followup", arguments, context)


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
    if name == "followup" and not owner[1]:
        return {"ok": False, "error": "followup_group_required"}
    approval_name = "task.followup" if name == "followup" else name
    if name != "reminder" and (context is None or not context.is_tool_approved(approval_name)):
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
            repeat_sec=(arguments or {}).get("repeat_sec", 0),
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
    return {
        "ok": True,
        "result": {"tasks": [task_result(task) for task in tasks], "result_preview": f"count:{len(tasks)}"},
    }

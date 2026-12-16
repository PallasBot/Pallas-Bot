"""启动后刷新插件 LLM tools。"""

from __future__ import annotations

import asyncio

from nonebot import get_driver

from pallas.core.foundation.startup_report import register_startup_ready, register_startup_scheduled

_HOOK_REGISTERED = False
_TASK_WORKER: asyncio.Task[None] | None = None


def _start_task_worker() -> None:
    global _TASK_WORKER
    if _TASK_WORKER is None or _TASK_WORKER.done():
        from pallas.product.llm.orchestration.scheduler import run_task_worker

        _TASK_WORKER = asyncio.create_task(run_task_worker(), name="llm-due-task-worker")


def register_llm_tools_startup_hook() -> None:
    global _HOOK_REGISTERED
    if _HOOK_REGISTERED:
        return
    driver = get_driver()

    @driver.on_startup
    async def refresh_plugin_llm_tools() -> None:
        _start_task_worker()
        register_startup_scheduled("LLM 到期任务", "每 15 秒检查提醒与原群唤醒；task.status 查询状态")
        from pallas.product.llm.availability import llm_calls_enabled

        if not llm_calls_enabled():
            return
        from pallas.product.llm.feedback_embedding_cache import schedule_feedback_trigger_backfill
        from pallas.product.llm.repeater_feedback import schedule_feedback_index_prewarm
        from pallas.product.llm.tools.background import resume_background_tool_tasks
        from pallas.product.llm.tools.bootstrap import ensure_llm_tools_bootstrapped

        ensure_llm_tools_bootstrapped(force=True)
        await resume_background_tool_tasks()
        schedule_feedback_trigger_backfill()
        schedule_feedback_index_prewarm()
        register_startup_ready("LLM 工具")
        register_startup_scheduled("反馈向量回填")

    @driver.on_shutdown
    async def stop_task_worker() -> None:
        global _TASK_WORKER
        if _TASK_WORKER is None:
            return
        _TASK_WORKER.cancel()
        try:
            await _TASK_WORKER
        except asyncio.CancelledError:
            pass
        _TASK_WORKER = None

    _HOOK_REGISTERED = True

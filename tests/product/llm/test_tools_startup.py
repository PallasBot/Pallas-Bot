from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace


def test_llm_tools_startup_schedules_feedback_backfill_once(monkeypatch) -> None:
    from pallas.product.llm import feedback_embedding_cache, repeater_feedback
    from pallas.product.llm.orchestration import scheduler
    from pallas.product.llm.tools import background, bootstrap, startup

    startup_hooks = []
    shutdown_hooks = []
    backfills = []
    worker_thread_ids = []

    def on_startup(callback):
        startup_hooks.append(callback)
        return callback

    def on_shutdown(callback):
        shutdown_hooks.append(callback)
        return callback

    monkeypatch.setattr(startup, "_HOOK_REGISTERED", False)
    monkeypatch.setattr(startup, "_TASK_WORKER", None)
    monkeypatch.setattr(
        startup,
        "get_driver",
        lambda: SimpleNamespace(on_startup=on_startup, on_shutdown=on_shutdown),
    )
    monkeypatch.setattr(scheduler, "run_due_tasks", lambda: worker_thread_ids.append(threading.get_ident()) or 0)
    monkeypatch.setattr("pallas.product.llm.availability.llm_calls_enabled", lambda: True)
    monkeypatch.setattr(feedback_embedding_cache, "schedule_feedback_trigger_backfill", lambda: backfills.append(True))
    monkeypatch.setattr(repeater_feedback, "schedule_feedback_index_prewarm", lambda: None)
    monkeypatch.setattr(bootstrap, "ensure_llm_tools_bootstrapped", lambda **_kwargs: None)

    async def resume_background_tool_tasks() -> None:
        return None

    monkeypatch.setattr(background, "resume_background_tool_tasks", resume_background_tool_tasks)
    monkeypatch.setattr(startup, "register_startup_ready", lambda *_args: None)
    monkeypatch.setattr(startup, "register_startup_scheduled", lambda *_args: None)

    startup.register_llm_tools_startup_hook()
    startup.register_llm_tools_startup_hook()

    assert len(startup_hooks) == 1

    async def run_startup_and_shutdown() -> None:
        await startup_hooks[0]()
        await asyncio.sleep(0.02)
        await shutdown_hooks[0]()

    asyncio.run(run_startup_and_shutdown())
    assert backfills == [True]
    assert worker_thread_ids
    assert all(thread_id != threading.get_ident() for thread_id in worker_thread_ids)
    assert startup._TASK_WORKER is None


def test_due_task_worker_starts_when_llm_calls_are_disabled(monkeypatch) -> None:
    from pallas.product.llm.tools import startup

    startup_hooks = []
    worker_starts = []

    def register(callback):
        startup_hooks.append(callback)
        return callback

    monkeypatch.setattr(startup, "_HOOK_REGISTERED", False)
    monkeypatch.setattr(startup, "get_driver", lambda: SimpleNamespace(on_startup=register, on_shutdown=register))
    monkeypatch.setattr(startup, "_start_task_worker", lambda: worker_starts.append(True))
    monkeypatch.setattr("pallas.product.llm.availability.llm_calls_enabled", lambda: False)
    monkeypatch.setattr(startup, "register_startup_scheduled", lambda *_args: None)

    startup.register_llm_tools_startup_hook()
    asyncio.run(startup_hooks[0]())

    assert worker_starts == [True]

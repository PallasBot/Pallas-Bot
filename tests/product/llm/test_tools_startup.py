from __future__ import annotations

import asyncio
from types import SimpleNamespace


def test_llm_tools_startup_schedules_feedback_backfill_once(monkeypatch) -> None:
    from pallas.product.llm import feedback_embedding_cache, repeater_feedback
    from pallas.product.llm.tools import background, bootstrap, startup

    startup_hooks = []
    backfills = []

    def on_startup(callback):
        startup_hooks.append(callback)
        return callback

    monkeypatch.setattr(startup, "_HOOK_REGISTERED", False)
    monkeypatch.setattr(startup, "get_driver", lambda: SimpleNamespace(on_startup=on_startup))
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
    asyncio.run(startup_hooks[0]())
    assert backfills == [True]

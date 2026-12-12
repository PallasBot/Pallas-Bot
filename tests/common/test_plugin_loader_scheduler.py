from __future__ import annotations

import sys
import types

import nonebot

from pallas.core.platform.bot_runtime.plugin_loader import (
    _prioritize_scheduler_modules,
    clear_poisoned_apscheduler_import,
    load_apscheduler_plugin_first,
)


def test_prioritize_scheduler_modules_puts_apscheduler_first():
    paths = ["my_pack", "nonebot_plugin_apscheduler", "other"]
    assert _prioritize_scheduler_modules(paths) == [
        "nonebot_plugin_apscheduler",
        "my_pack",
        "other",
    ]


def test_clear_poisoned_apscheduler_import_removes_unregistered_module():
    stub = types.ModuleType("nonebot_plugin_apscheduler")
    sys.modules["nonebot_plugin_apscheduler"] = stub
    try:
        assert clear_poisoned_apscheduler_import(role_label="test") is True
        assert "nonebot_plugin_apscheduler" not in sys.modules
    finally:
        sys.modules.pop("nonebot_plugin_apscheduler", None)


def test_load_apscheduler_plugin_first_recovers_from_poisoned_preimport(isolated_nonebot_plugin_state):
    nonebot.init()
    stub = types.ModuleType("nonebot_plugin_apscheduler")
    sys.modules["nonebot_plugin_apscheduler"] = stub
    loaded_short: set[str] = set()
    try:
        assert load_apscheduler_plugin_first(role_label="test", loaded_short=loaded_short) is True
        module = sys.modules.get("nonebot_plugin_apscheduler")
        assert module is not None
        assert getattr(module, "__plugin__", None) is not None
    finally:
        sys.modules.pop("nonebot_plugin_apscheduler", None)
        for name in list(sys.modules):
            if name.startswith("nonebot_plugin_apscheduler."):
                sys.modules.pop(name, None)


def test_retention_bind_failure_does_not_break_loaded_scheduler(monkeypatch) -> None:
    from pallas.core.platform.bot_runtime import plugin_loader
    from pallas.product.llm import runtime_retention_scheduler

    logged: list[str] = []

    def unexpected_plugin_load(*_args, **_kwargs):
        raise AssertionError("already-loaded scheduler must not be loaded again")

    def fail_bind() -> None:
        raise RuntimeError("optional retention unavailable")

    monkeypatch.setattr(plugin_loader, "_load_slot_key", lambda _module: "scheduler")
    monkeypatch.setattr(plugin_loader, "_load_plugin_module", unexpected_plugin_load)
    monkeypatch.setattr(plugin_loader, "register_apscheduler_startup_hook", unexpected_plugin_load)
    monkeypatch.setattr(runtime_retention_scheduler, "bind_llm_observability_retention_lifecycle", fail_bind)
    monkeypatch.setattr(plugin_loader.logger, "exception", lambda message: logged.append(message))

    assert plugin_loader.load_apscheduler_plugin_first(role_label="test", loaded_short={"scheduler"}) is True
    assert logged == ["LLM observability retention lifecycle binding failed; scheduler startup will continue"]

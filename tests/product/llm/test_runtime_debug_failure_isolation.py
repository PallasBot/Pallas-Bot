"""runtime_debug 落盘失败时内核正常产出不受影响的入口级隔离。"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

from pallas.product.llm.config import LlmConfig


def _runtime_trace_row(tmp_path, request_id: str) -> dict:
    paths = sorted((tmp_path / "runtime_traces" / "v2").glob("runtime_traces-*.jsonl"))
    rows = [
        json.loads(line)
        for path in paths
        for line in path.read_text(encoding="utf-8").splitlines()
    ]
    return next(row for row in reversed(rows) if row.get("request_id") == request_id)


def _allow_live_llm_gate(monkeypatch: pytest.MonkeyPatch, cfg: LlmConfig) -> None:
    monkeypatch.setattr("pallas.product.llm.config.get_llm_config", lambda: cfg)
    monkeypatch.setattr("pallas.product.llm.availability.get_llm_config", lambda: cfg)
    monkeypatch.setattr("pallas.product.llm.availability.is_llm_plugin_globally_disabled", lambda: False)
    monkeypatch.setattr("pallas.product.llm.availability.llm_plugin_disabled_for_scope", AsyncMock(return_value=False))


@pytest.mark.asyncio
async def test_kernel_success_delivers_when_runtime_debug_persistence_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pallas.product.llm import kernel_runner

    cfg = LlmConfig(
        llm_base_url="http://example.test/v1",
        llm_model="demo",
        llm_chat_enabled=True,
        use_unified_chat_api=True,
        llm_governance_enabled=False,
        llm_tools_enabled=False,
        llm_persona_output_firewall={"enabled": False},
    )
    _allow_live_llm_gate(monkeypatch, cfg)

    delivered: list[tuple[str, str, str]] = []

    async def fake_complete(**_kwargs):
        return "内核回复", {"role": "assistant", "content": "内核回复"}

    async def fake_deliver(task_id, *, status, text=None, **_kwargs):
        delivered.append((task_id, status, text or ""))
        return {"message": "ok"}

    def broken_runtime_debug_dir():
        raise OSError("runtime debug dir unavailable")

    monkeypatch.setattr(kernel_runner, "complete_with_tool_loop", fake_complete)
    monkeypatch.setattr(kernel_runner, "deliver_llm_chat_result", fake_deliver)
    monkeypatch.setattr(kernel_runner.TaskManager, "remove_task", AsyncMock())
    monkeypatch.setattr(
        "pallas.product.llm.runtime_debug.runtime_debug_dir",
        broken_runtime_debug_dir,
    )

    await kernel_runner.run_kernel_chat_job(
        "trace-fail-task",
        system_prompt="sys",
        messages=[{"role": "user", "content": "hi"}],
        metadata={"bot_id": 1, "group_id": 2},
        cfg=cfg,
    )

    assert delivered == [("trace-fail-task", "success", "内核回复")]


@pytest.mark.asyncio
async def test_kernel_no_tools_trace_is_saved_once_and_raw_trace_reaches_delivery(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pallas.product.llm import kernel_runner

    cfg = LlmConfig(
        llm_base_url="http://example.test/v1",
        llm_model="demo",
        llm_chat_enabled=True,
        use_unified_chat_api=True,
        llm_governance_enabled=False,
        llm_tools_enabled=False,
        llm_persona_output_firewall={"enabled": False},
    )
    _allow_live_llm_gate(monkeypatch, cfg)
    monkeypatch.setattr("pallas.product.llm.runtime_debug.runtime_debug_dir", lambda: tmp_path)

    provider_trace = {"request_method": "chat.completions", "response": "private provider data"}

    async def fake_provider(_messages, **_kwargs):
        return {"role": "assistant", "content": "reply", "_provider_trace": provider_trace}

    delivered = []

    async def capture_delivery(task_id, **kwargs):
        delivered.append((task_id, kwargs))
        return {"message": "ok"}

    monkeypatch.setattr("pallas.product.llm.tool_loop.complete_chat_message", fake_provider)
    monkeypatch.setattr(kernel_runner, "deliver_llm_chat_result", capture_delivery)
    monkeypatch.setattr(kernel_runner.TaskManager, "remove_task", AsyncMock())

    await kernel_runner.run_kernel_chat_job(
        "no-tool-trace",
        system_prompt="sys",
        messages=[{"role": "user", "content": "hello"}],
        metadata={"bot_id": 1, "group_id": 2},
        cfg=cfg,
    )

    row = _runtime_trace_row(tmp_path, "no-tool-trace")
    assert row["trace"]["status"] == "success"
    assert delivered[0][0] == "no-tool-trace"
    assert delivered[0][1]["record_runtime_trace"] is False
    assert json.loads(delivered[0][1]["agent_trace"]) == {"provider_calls": [provider_trace]}
    assert provider_trace == {"request_method": "chat.completions", "response": "private provider data"}
    assert "private provider data" not in json.dumps(row)


@pytest.mark.asyncio
async def test_kernel_failure_trace_keeps_error_class_without_exception_text(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    from pallas.product.llm import kernel_runner

    cfg = LlmConfig(
        llm_base_url="http://example.test/v1",
        llm_model="demo",
        llm_chat_enabled=True,
        use_unified_chat_api=True,
        llm_governance_enabled=False,
        llm_tools_enabled=False,
        llm_persona_output_firewall={"enabled": False},
    )
    _allow_live_llm_gate(monkeypatch, cfg)

    async def fail_complete(**_kwargs):
        raise TimeoutError("failure body must not persist")

    async def fake_deliver(*_args, **_kwargs):
        return {"message": "ok"}

    monkeypatch.setattr(kernel_runner, "complete_with_tool_loop", fail_complete)
    monkeypatch.setattr(kernel_runner, "deliver_llm_chat_result", fake_deliver)
    monkeypatch.setattr(kernel_runner.TaskManager, "remove_task", AsyncMock())
    monkeypatch.setattr("pallas.product.llm.runtime_debug.runtime_debug_dir", lambda: tmp_path)

    await kernel_runner.run_kernel_chat_job(
        "failed-trace-task",
        system_prompt="sys",
        messages=[{"role": "user", "content": "hi"}],
        metadata={"bot_id": 1, "group_id": 2},
        cfg=cfg,
    )

    trace_row = _runtime_trace_row(tmp_path, "failed-trace-task")
    assert trace_row["trace"] == {"status": "failed", "error_class": "TimeoutError", "agent_trace": None}
    assert "failure body must not persist" not in json.dumps(trace_row)

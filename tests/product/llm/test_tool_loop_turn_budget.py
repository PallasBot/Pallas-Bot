"""tool_loop / kernel 单轮预算：真实 HTTP cap 跨工具续轮、在途副作用与诚实收尾。"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from pallas.product.llm.config import LlmConfig
from pallas.product.llm.tool_loop import complete_with_tool_loop
from pallas.product.llm.tools.bootstrap import reset_llm_tools_bootstrap_for_tests
from pallas.product.llm.tools.contracts import ToolCapability
from pallas.product.llm.tools.registry import LlmToolSource, LlmToolSpec, clear_tool_registry, register_tool
from pallas.product.llm.tools.reply import register_reply_tools
from pallas.product.llm.turn_budget import LlmTurnBudget, LlmTurnBudgetExceeded


@pytest.fixture(autouse=True)
def reset_tools() -> None:
    reset_llm_tools_bootstrap_for_tests()
    clear_tool_registry()
    yield
    reset_llm_tools_bootstrap_for_tests()
    clear_tool_registry()


class _OkResponse:
    status_code = 200
    headers = {"content-type": "application/json"}
    content = b""
    text = ""

    def __init__(self, message: dict) -> None:
        self._message = message

    def json(self) -> dict:
        return {"choices": [{"message": self._message}]}


def _patch_http(
    monkeypatch: pytest.MonkeyPatch,
    responder,
    *,
    sent_tool_messages: list[dict] | None = None,
) -> list[int]:
    posts: list[int] = []

    class FakeClient:
        async def post(self, *_args, **_kwargs):
            if sent_tool_messages is not None:
                sent_tool_messages.extend(
                    dict(message) for message in _kwargs["json"]["messages"] if message.get("role") == "tool"
                )
            posts.append(len(posts) + 1)
            return _OkResponse(responder(len(posts) - 1))

    async def fake_client():
        return FakeClient()

    monkeypatch.setattr("pallas.product.llm.provider_client.get_llm_shared_httpx_client", fake_client)
    monkeypatch.setattr("pallas.product.llm.availability.llm_calls_enabled", lambda cfg=None: True)
    monkeypatch.setattr("pallas.product.llm.providers_store.find_provider", lambda _pid: None)
    monkeypatch.setattr("pallas.product.llm.provider_client.provider_daily_budget_ok", lambda _pid: True)
    from pallas.product.llm.providers_store import ResolvedLlmEndpoint

    monkeypatch.setattr(
        "pallas.product.llm.providers_store.resolve_endpoint_candidates_for_task",
        lambda _task: [
            ResolvedLlmEndpoint(provider_id="p1", base_url="https://x/v1", api_key="sk", model="m", api_keys=("sk",))
        ],
    )
    return posts


def _register_echo(calls: list[str], *, on_call=None) -> None:
    async def handler(_args, _ctx=None):
        calls.append("echo")
        if on_call is not None:
            on_call()
        return {"ok": True, "result": {"summary": "echo"}}

    register_tool(
        LlmToolSpec(
            name="demo.echo",
            description="回显",
            parameters={"type": "object", "properties": {}},
            domains=frozenset({"demo"}),
            handler=handler,
            source=LlmToolSource.BUILTIN,
            capabilities=frozenset({ToolCapability.READ_ONLY.value}),
        )
    )


def _tool_call(name: str, args: str = "{}", call_id: str = "c1") -> dict:
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": args}}


async def _run_loop(
    monkeypatch: pytest.MonkeyPatch,
    budget: LlmTurnBudget,
    responder,
    cfg: LlmConfig,
    *,
    tool_names: tuple[str, ...] = ("demo__echo",),
    exit_gate=None,
    metadata_extra: dict | None = None,
):
    metadata = {
        "tools_enabled": True,
        "tool_schemas": [{"type": "function", "function": {"name": name}} for name in tool_names],
        "bot_id": 1,
        "user_id": 2,
        "group_id": 3,
    }
    if metadata_extra:
        metadata.update(metadata_extra)
    kwargs = {}
    if exit_gate is not None:
        kwargs["exit_gate"] = exit_gate
    return await complete_with_tool_loop(
        system_prompt="sys",
        messages=[{"role": "user", "content": "做事"}],
        metadata=metadata,
        cfg=cfg,
        turn_budget=budget,
        **kwargs,
    )


def _register_effect(calls: list[str], *, on_call=None) -> None:
    async def handler(_args, _ctx=None):
        calls.append("effect")
        if on_call is not None:
            await on_call()
        return {"ok": True, "result": {"summary": "done"}}

    register_tool(
        LlmToolSpec(
            name="demo.effect",
            description="副作用",
            parameters={"type": "object", "properties": {}},
            domains=frozenset({"demo"}),
            handler=handler,
            source=LlmToolSource.BUILTIN,
            capabilities=frozenset({ToolCapability.SIDE_EFFECTING.value}),
        )
    )


def _register_fail() -> None:
    async def handler(_args, _ctx=None):
        raise RuntimeError("boom")

    register_tool(
        LlmToolSpec(
            name="demo.fail",
            description="失败工具",
            parameters={"type": "object", "properties": {}},
            domains=frozenset({"demo"}),
            handler=handler,
            source=LlmToolSource.BUILTIN,
            capabilities=frozenset({ToolCapability.READ_ONLY.value}),
        )
    )


def _stub_history_repo(monkeypatch: pytest.MonkeyPatch, *, count: int = 8) -> None:
    rows = [
        SimpleNamespace(user_id=index % 2 + 11, sender_name=f"群友{index}", plain_text=f"讨论第{index}条", time=index)
        for index in range(count)
    ]

    class Repo:
        async def find_recent_distinct_in_group(self, _group_id, *, limit, since_time):
            return rows

    monkeypatch.setattr("pallas.core.foundation.db.make_message_repository", lambda: Repo())
    monkeypatch.setattr("pallas.product.llm.tools.history._recent_summary_cache", {})
    monkeypatch.setattr(
        "pallas.product.llm.tools.history._daily_budget",
        SimpleNamespace(ok=lambda _budget: True, bump=lambda _budget: None),
    )


@pytest.mark.asyncio
async def test_task_status_trace_uses_preview_without_changing_tool_result(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    import json

    from pallas.product.llm.orchestration import task_store
    from pallas.product.llm.tools.reply import register_reply_tools
    from pallas.product.llm.tools.tasks import register_task_tools

    secret_text = "PRIVATE_REMINDER_BODY"
    monkeypatch.setattr(task_store, "plugin_data_dir", lambda _name, create=True: tmp_path)
    tasks = [
        task_store.create_reminder(
            bot_id=1,
            group_id=3,
            user_id=2,
            text=text,
            run_at=int(time.time()) + 3600,
        )
        for text in (secret_text, "another reminder")
    ]
    register_task_tools()
    register_reply_tools()

    calls = [
        _tool_call("task__status", f'{{"task_id": "{task.task_id}"}}', call_id=f"c{index}")
        for index, task in enumerate(tasks, 1)
    ]
    calls.append(_tool_call("chat__reply", '{"text": "提醒已查到"}', call_id="c3"))

    def responder(index: int) -> dict:
        if index < len(calls):
            return {"role": "assistant", "content": "", "tool_calls": [calls[index]]}
        return {"role": "assistant", "content": "最终回复"}

    sent_tool_messages: list[dict] = []
    posts = _patch_http(monkeypatch, responder, sent_tool_messages=sent_tool_messages)
    budget = LlmTurnBudget(deadline_monotonic=time.monotonic() + 60, max_http_attempts=4)
    cfg = LlmConfig(llm_tools_enabled=True, llm_model="m", llm_tools_max_rounds=3)

    content, assistant = await _run_loop(
        monkeypatch,
        budget,
        responder,
        cfg,
        tool_names=("task__status", "chat__reply"),
    )

    trace = assistant["_agent_trace"]
    traced_calls = [call for round_trace in trace["rounds"] for call in round_trace["calls"]]
    assert posts == [1, 2, 3]
    assert content == "提醒已查到"
    assert trace["tool_call_count"] == 3
    assert [call["result_preview"] for call in traced_calls[:2]] == ["pending", "pending"]
    assert secret_text not in str(trace)
    first_tool_result = next(
        json.loads(message["content"])["result"]["result"]
        for message in sent_tool_messages
        if secret_text in message["content"]
    )
    assert first_tool_result == {**tasks[0].model_dump(mode="json"), "result_preview": "pending"}


@pytest.mark.asyncio
async def test_http_cap_stops_next_round_after_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    _register_echo(calls)
    posts = _patch_http(
        monkeypatch,
        lambda index: {"role": "assistant", "content": "", "tool_calls": [_tool_call("demo__echo")]},
    )
    budget = LlmTurnBudget(deadline_monotonic=time.monotonic() + 60, max_http_attempts=1)

    content, assistant = await _run_loop(
        monkeypatch,
        budget,
        None,
        LlmConfig(llm_tools_enabled=True, llm_model="m"),
    )

    assert posts == [1]
    assert calls == ["echo"]
    trace = assistant["_agent_trace"]
    assert trace["budget_exhausted"] is True
    assert trace["budget_exhaust_reason"] == "http_attempts_exhausted"
    assert content == ""


@pytest.mark.asyncio
async def test_last_allowed_success_still_runs_proposed_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    _register_echo(calls)

    def responder(index: int) -> dict:
        if index == 0:
            return {"role": "assistant", "content": "", "tool_calls": [_tool_call("demo__echo")]}
        return {"role": "assistant", "content": "完成"}

    posts = _patch_http(monkeypatch, responder)
    budget = LlmTurnBudget(deadline_monotonic=time.monotonic() + 60, max_http_attempts=2)

    content, assistant = await _run_loop(
        monkeypatch,
        budget,
        responder,
        LlmConfig(llm_tools_enabled=True, llm_model="m"),
    )

    assert posts == [1, 2]
    assert calls == ["echo"]
    assert content == "完成"
    assert "budget_exhausted" not in assistant["_agent_trace"]


@pytest.mark.asyncio
async def test_gate_await_expired_skips_tool_start(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    _register_effect(calls)
    budget = LlmTurnBudget(deadline_monotonic=time.monotonic() + 60, max_http_attempts=6)

    def responder(_index: int) -> dict:
        # provider await 期间耗尽 deadline：门禁后、真正执行前必须再查。
        budget.deadline_monotonic = time.monotonic() - 1
        return {"role": "assistant", "content": "", "tool_calls": [_tool_call("demo__effect")]}

    posts = _patch_http(monkeypatch, responder)
    content, assistant = await _run_loop(
        monkeypatch,
        budget,
        responder,
        LlmConfig(llm_tools_enabled=True, llm_model="m"),
        tool_names=("demo__effect",),
    )

    assert calls == []
    assert posts == [1]
    trace = assistant["_agent_trace"]
    assert trace["budget_exhausted"] is True
    assert trace["budget_completed_tool_calls"] == 0
    assert content == ""


@pytest.mark.asyncio
async def test_inflight_side_effect_completes_then_stops(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    budget = LlmTurnBudget(deadline_monotonic=time.monotonic() + 60, max_http_attempts=6)

    async def expire_after_await() -> None:
        await asyncio.sleep(0)
        budget.deadline_monotonic = time.monotonic() - 1

    _register_effect(calls, on_call=expire_after_await)
    posts = _patch_http(
        monkeypatch,
        lambda index: {"role": "assistant", "content": "", "tool_calls": [_tool_call("demo__effect")]},
    )

    content, assistant = await _run_loop(
        monkeypatch,
        budget,
        None,
        LlmConfig(llm_tools_enabled=True, llm_model="m"),
        tool_names=("demo__effect",),
    )

    assert calls == ["effect"]
    assert posts == [1]
    trace = assistant["_agent_trace"]
    assert trace["budget_exhausted"] is True
    assert trace["budget_exhaust_reason"] == "deadline_exceeded"
    assert trace["budget_completed_tool_calls"] == 1
    assert trace["successful_side_effect_call_count"] == 1
    assert content == ""


@pytest.mark.asyncio
async def test_chat_reply_not_sent_when_later_action_truncated(monkeypatch: pytest.MonkeyPatch) -> None:
    register_reply_tools()
    _register_effect([])
    budget = LlmTurnBudget(deadline_monotonic=time.monotonic() + 60, max_http_attempts=6)

    def responder(index: int) -> dict:
        if index == 0:
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [_tool_call("chat__reply", '{"text": "好了"}')],
            }
        budget.deadline_monotonic = time.monotonic() - 1
        return {"role": "assistant", "content": "", "tool_calls": [_tool_call("demo__effect")]}

    posts = _patch_http(monkeypatch, responder)
    content, assistant = await _run_loop(
        monkeypatch,
        budget,
        responder,
        LlmConfig(llm_tools_enabled=True, llm_model="m"),
        tool_names=("chat__reply", "demo__effect"),
    )

    assert posts == [1, 2]
    assert content == ""
    trace = assistant["_agent_trace"]
    assert trace["budget_exhausted"] is True
    assert trace["reply_source"] == "budget_truncated"


@pytest.mark.asyncio
async def test_action_failure_blocks_reply_on_budget_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    register_reply_tools()
    _register_fail()
    budget = LlmTurnBudget(deadline_monotonic=time.monotonic() + 60, max_http_attempts=1)

    def responder(_index: int) -> dict:
        return {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                _tool_call("chat__reply", '{"text": "好了"}', call_id="c1"),
                _tool_call("demo__fail", call_id="c2"),
            ],
        }

    posts = _patch_http(monkeypatch, responder)
    content, assistant = await _run_loop(
        monkeypatch,
        budget,
        responder,
        LlmConfig(llm_tools_enabled=True, llm_model="m"),
        tool_names=("chat__reply", "demo__fail"),
    )

    assert posts == [1]
    assert content == ""
    assert assistant["_agent_trace"]["reply_source"] == "budget_truncated"


@pytest.mark.asyncio
async def test_chat_reply_finishes_without_extra_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    register_reply_tools()
    posts = _patch_http(
        monkeypatch,
        lambda index: {
            "role": "assistant",
            "content": "",
            "tool_calls": [_tool_call("chat__reply", '{"text": "好了"}')],
        },
    )
    budget = LlmTurnBudget(deadline_monotonic=time.monotonic() + 60, max_http_attempts=1)

    content, assistant = await _run_loop(
        monkeypatch,
        budget,
        None,
        LlmConfig(llm_tools_enabled=True, llm_model="m"),
        tool_names=("chat__reply",),
    )

    assert posts == [1]
    assert content == "好了"
    trace = assistant["_agent_trace"]
    assert trace["budget_exhausted"] is True
    assert trace["reply_source"] == "chat.reply"


@pytest.mark.asyncio
async def test_kernel_budget_exhausted_delivers_once_without_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm import kernel_runner, task_metrics

    task_metrics.clear_llm_task_metrics_for_tests()

    calls: list[str] = []
    _register_echo(calls)
    posts = _patch_http(
        monkeypatch,
        lambda index: {"role": "assistant", "content": "", "tool_calls": [_tool_call("demo__echo")]},
    )
    cfg = LlmConfig(
        llm_tools_enabled=True,
        llm_model="m",
        llm_chat_enabled=True,
        llm_persona_output_firewall={"enabled": False},
        llm_chat_turn_max_http_attempts=1,
    )
    monkeypatch.setattr("pallas.product.llm.config.get_llm_config", lambda: cfg)
    monkeypatch.setattr("pallas.product.llm.availability.get_llm_config", lambda: cfg)
    monkeypatch.setattr("pallas.product.llm.availability.is_llm_plugin_globally_disabled", lambda: False)
    monkeypatch.setattr("pallas.product.llm.availability.llm_plugin_disabled_for_scope", AsyncMock(return_value=False))
    delivered = AsyncMock(return_value={"message": "ok"})
    monkeypatch.setattr(kernel_runner, "deliver_llm_chat_result", delivered)
    monkeypatch.setattr(kernel_runner.TaskManager, "remove_task", AsyncMock())
    traces: list[dict] = []
    monkeypatch.setattr(
        "pallas.product.llm.runtime_debug.append_runtime_trace",
        lambda **kwargs: traces.append(kwargs["trace"]),
    )

    await kernel_runner.run_kernel_chat_job(
        "budget-kernel-task",
        system_prompt="sys",
        messages=[{"role": "user", "content": "做事"}],
        metadata={
            "task": "llm_chat",
            "bot_id": 1,
            "group_id": 2,
            "user_id": 3,
            "tools_enabled": True,
            "tool_schemas": [{"type": "function", "function": {"name": "demo__echo"}}],
        },
        cfg=cfg,
    )

    assert posts == [1]
    assert calls == ["echo"]
    delivered.assert_awaited_once()
    assert traces
    assert traces[-1]["status"] == "budget_exhausted"
    assert traces[-1]["budget_exhausted"] is True
    totals = task_metrics.llm_task_metrics_snapshot()["totals"]
    assert totals["turn_budget_exhausted"] == 1
    assert totals["reply_evaluated"] == 0


@pytest.mark.asyncio
async def test_kernel_no_tools_budget_exhausted_is_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm import kernel_runner, task_metrics

    task_metrics.clear_llm_task_metrics_for_tests()

    cfg = LlmConfig(
        llm_tools_enabled=False,
        llm_model="m",
        llm_chat_enabled=True,
        llm_persona_output_firewall={"enabled": False},
    )
    monkeypatch.setattr(
        "pallas.product.llm.turn_budget.new_llm_chat_turn_budget",
        lambda _cfg, *, started_at=None: LlmTurnBudget(
            deadline_monotonic=time.monotonic() - 1,
            max_http_attempts=6,
        ),
    )
    monkeypatch.setattr("pallas.product.llm.config.get_llm_config", lambda: cfg)
    monkeypatch.setattr("pallas.product.llm.availability.get_llm_config", lambda: cfg)
    monkeypatch.setattr("pallas.product.llm.availability.is_llm_plugin_globally_disabled", lambda: False)
    monkeypatch.setattr("pallas.product.llm.availability.llm_plugin_disabled_for_scope", AsyncMock(return_value=False))
    delivered = AsyncMock(return_value={"message": "ok"})
    monkeypatch.setattr(kernel_runner, "deliver_llm_chat_result", delivered)
    removed = AsyncMock()
    monkeypatch.setattr(kernel_runner.TaskManager, "remove_task", removed)
    traces: list[dict] = []
    monkeypatch.setattr(
        "pallas.product.llm.runtime_debug.append_runtime_trace",
        lambda **kwargs: traces.append(kwargs["trace"]),
    )

    await kernel_runner.run_kernel_chat_job(
        "no-tools-budget-task",
        system_prompt="sys",
        messages=[{"role": "user", "content": "你好"}],
        metadata={"task": "llm_chat", "bot_id": 1, "group_id": 2, "user_id": 3},
        cfg=cfg,
    )

    delivered.assert_not_awaited()
    assert task_metrics.llm_task_metrics_snapshot()["totals"]["turn_budget_exhausted"] == 1
    removed.assert_awaited()
    assert traces
    assert traces[-1]["status"] == "budget_exhausted"
    assert traces[-1]["budget_exhausted"] is True
    assert traces[-1]["budget_http_attempts_max"] == 6


@pytest.mark.asyncio
async def test_inline_history_shares_parent_budget_cap_one(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm.tools.history import register_history_tools

    register_history_tools()
    _stub_history_repo(monkeypatch)
    cfg = LlmConfig(llm_tools_enabled=True, llm_model="m", llm_tools_history_daily_budget=2000)
    monkeypatch.setattr("pallas.product.llm.config.get_llm_config", lambda: cfg)
    posts = _patch_http(
        monkeypatch,
        lambda index: {"role": "assistant", "content": "", "tool_calls": [_tool_call("chat__recent_summary")]},
    )
    budget = LlmTurnBudget(deadline_monotonic=time.monotonic() + 60, max_http_attempts=1)

    content, assistant = await _run_loop(
        monkeypatch,
        budget,
        None,
        cfg,
        tool_names=("chat__recent_summary",),
    )

    # 父轮第 1 次用掉唯一名额；工具内联第 2 次请求被同一预算拦下，不产生第 2 次 POST。
    assert posts == [1]
    trace = assistant["_agent_trace"]
    assert trace["budget_exhausted"] is True
    assert trace["budget_exhaust_reason"] == "http_attempts_exhausted"
    assert content == ""


@pytest.mark.asyncio
async def test_inline_history_consumes_parent_budget_cap_two(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm.tools import history as history_mod
    from pallas.product.llm.tools.history import register_history_tools

    register_history_tools()
    _stub_history_repo(monkeypatch)
    cfg = LlmConfig(llm_tools_enabled=True, llm_model="m", llm_tools_history_daily_budget=2000)
    monkeypatch.setattr("pallas.product.llm.config.get_llm_config", lambda: cfg)

    def responder(index: int) -> dict:
        if index == 0:
            return {"role": "assistant", "content": "", "tool_calls": [_tool_call("chat__recent_summary")]}
        return {"role": "assistant", "content": "大家在讨论。"}

    posts = _patch_http(monkeypatch, responder)
    budget = LlmTurnBudget(deadline_monotonic=time.monotonic() + 60, max_http_attempts=2)

    await _run_loop(monkeypatch, budget, responder, cfg, tool_names=("chat__recent_summary",))

    # 父轮第 1 次 + 工具内联第 2 次共占满 cap；若未共享会继续发起第 3 次。
    assert posts == [1, 2]
    assert history_mod._recent_summary_cache


@pytest.mark.asyncio
async def test_kernel_persona_retry_shares_budget_no_extra_http(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm import kernel_runner

    posts = _patch_http(monkeypatch, lambda index: {"role": "assistant", "content": "第一次生成"})
    cfg = LlmConfig(
        llm_tools_enabled=False,
        llm_model="m",
        llm_chat_enabled=True,
        llm_persona_output_firewall={"enabled": True},
        llm_chat_turn_max_http_attempts=1,
    )
    monkeypatch.setattr("pallas.product.llm.config.get_llm_config", lambda: cfg)
    monkeypatch.setattr("pallas.product.llm.availability.get_llm_config", lambda: cfg)
    monkeypatch.setattr("pallas.product.llm.availability.is_llm_plugin_globally_disabled", lambda: False)
    monkeypatch.setattr("pallas.product.llm.availability.llm_plugin_disabled_for_scope", AsyncMock(return_value=False))
    calls = {"n": 0}

    def resolve(content, **_kwargs):
        calls["n"] += 1
        return SimpleNamespace(
            action="retry" if calls["n"] == 1 else "allow",
            text=content,
            trace={"rule_count": 1, "chat_quality": {}},
        )

    monkeypatch.setattr("pallas.product.llm.persona_output_firewall.resolve_persona_output", resolve)
    delivered = AsyncMock(return_value={"message": "ok"})
    monkeypatch.setattr(kernel_runner, "deliver_llm_chat_result", delivered)
    monkeypatch.setattr(kernel_runner.TaskManager, "remove_task", AsyncMock())
    monkeypatch.setattr("pallas.product.llm.runtime_debug.append_runtime_trace", lambda **_kwargs: None)

    await kernel_runner.run_kernel_chat_job(
        "persona-budget-task",
        system_prompt="sys",
        messages=[{"role": "user", "content": "hi"}],
        metadata={"task": "llm_chat", "bot_id": 1, "group_id": 2, "user_id": 3},
        cfg=cfg,
    )

    # 预算已用尽：persona retry 不再发起 HTTP，已取得的首次生成照常送出。
    assert posts == [1]
    delivered.assert_awaited_once()


def test_background_context_excludes_turn_budget(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    from pallas.core.foundation.logging.task_errors import read_task_errors
    from pallas.product.llm.tools.background import _context_from_task
    from pallas.product.llm.tools.background_store import create_background_tool_task, fail_background_tool_task
    from pallas.product.llm.tools.context import ToolInvokeContext

    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    context = ToolInvokeContext(
        bot_id=1,
        group_id=2,
        user_id=3,
        turn_budget=LlmTurnBudget(deadline_monotonic=time.monotonic() + 60, max_http_attempts=6),
    )
    task = create_background_tool_task(tool_name="demo.effect", arguments={}, context=context, max_execution_ms=0)
    assert "turn_budget" not in task
    assert _context_from_task(task).turn_budget is None
    failed = fail_background_tool_task(task["task_id"], error="tool_timeout", timeout=True)
    assert failed is not None and failed["status"] == "timeout"
    archived = read_task_errors(limit=10)
    assert any(
        row["plugin"] == "task/ai" and task["task_id"] in row["message"] and "tool_timeout" in row["message"]
        for row in archived
    )


def _register_search(calls: list[str]) -> None:
    async def handler(_args, _ctx=None):
        calls.append("search")
        return {"ok": True, "result": {"count": 1, "items": [{"title": "命中"}]}}

    register_tool(
        LlmToolSpec(
            name="demo.search",
            description="查询",
            parameters={"type": "object", "properties": {"query": {"type": "string"}}},
            domains=frozenset({"demo"}),
            handler=handler,
            source=LlmToolSource.BUILTIN,
            capabilities=frozenset({ToolCapability.READ_ONLY.value}),
        )
    )


@pytest.mark.asyncio
async def test_gate_await_expiry_stops_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    _register_search(calls)
    budget = LlmTurnBudget(deadline_monotonic=time.monotonic() + 60, max_http_attempts=6)
    state = {"provider_done": False}

    def responder(_index: int) -> dict:
        state["provider_done"] = True
        return {"role": "assistant", "content": "", "tool_calls": [_tool_call("demo__search")]}

    async def gate(**_kwargs):
        # 门禁 await 期间 deadline 到期：真正执行前必须再查一次。
        if state["provider_done"] and not _kwargs.get("side_effect_started"):
            budget.deadline_monotonic = time.monotonic() - 1

    posts = _patch_http(monkeypatch, responder)
    content, assistant = await _run_loop(
        monkeypatch,
        budget,
        responder,
        LlmConfig(llm_tools_enabled=True, llm_model="m"),
        tool_names=("demo__search",),
        exit_gate=gate,
    )

    assert calls == []
    assert posts == [1]
    trace = assistant["_agent_trace"]
    assert trace["tool_call_count"] == 0
    assert trace["budget_exhausted"] is True
    assert trace["budget_exhaust_reason"] == "deadline_exceeded"
    assert content == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("reply_first", [True, False])
async def test_not_offered_action_blocks_reply(monkeypatch: pytest.MonkeyPatch, reply_first: bool) -> None:
    register_reply_tools()
    _register_effect([])
    budget = LlmTurnBudget(deadline_monotonic=time.monotonic() + 60, max_http_attempts=1)
    reply_call = _tool_call("chat__reply", '{"text": "房开好了"}', call_id="c1")
    unoffered = _tool_call("demo__effect", call_id="c2")
    tool_calls = [reply_call, unoffered] if reply_first else [unoffered, reply_call]

    def responder(_index: int) -> dict:
        return {"role": "assistant", "content": "", "tool_calls": tool_calls}

    posts = _patch_http(monkeypatch, responder)
    content, assistant = await _run_loop(
        monkeypatch,
        budget,
        responder,
        LlmConfig(llm_tools_enabled=True, llm_model="m"),
        tool_names=("chat__reply",),
    )

    assert posts == [1]
    assert content == ""
    trace = assistant["_agent_trace"]
    assert trace["reply_source"] == "budget_truncated"
    # 未开放不伪计失败执行数，也不计入已执行工具数：只有真正执行的 chat.reply 计 1。
    assert trace["failed_tool_call_count"] == 0
    assert trace["budget_completed_tool_calls"] == 1


@pytest.mark.asyncio
async def test_max_rounds_failure_with_deadline_stops_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    register_reply_tools()
    budget = LlmTurnBudget(deadline_monotonic=time.monotonic() + 60, max_http_attempts=2)

    async def failing_effect(_args, _ctx=None):
        await asyncio.sleep(0)
        budget.deadline_monotonic = time.monotonic() - 1
        raise RuntimeError("action failed")

    register_tool(
        LlmToolSpec(
            name="demo.fail",
            description="失败动作",
            parameters={"type": "object", "properties": {}},
            domains=frozenset({"demo"}),
            handler=failing_effect,
            source=LlmToolSource.BUILTIN,
            capabilities=frozenset({ToolCapability.SIDE_EFFECTING.value}),
        )
    )

    def responder(index: int) -> dict:
        if index == 0:
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [_tool_call("chat__reply", '{"text": "房开好了"}')],
            }
        return {"role": "assistant", "content": "", "tool_calls": [_tool_call("demo__fail", call_id="c2")]}

    posts = _patch_http(monkeypatch, responder)
    content, assistant = await _run_loop(
        monkeypatch,
        budget,
        responder,
        LlmConfig(llm_tools_enabled=True, llm_model="m", llm_tools_max_rounds=2),
        tool_names=("chat__reply", "demo__fail"),
    )

    assert posts == [1, 2]
    assert content == ""
    trace = assistant["_agent_trace"]
    assert trace["budget_exhausted"] is True
    assert trace["reply_source"] == "budget_truncated"


@pytest.mark.asyncio
async def test_background_acceptance_is_not_completion(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    from pallas.product.llm.tools import background as bg
    from pallas.product.llm.tools import background_store

    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    bg.clear_background_tool_state()
    handler_calls: list[bool] = []

    async def handler(_args, ctx=None):
        handler_calls.append(bool(ctx is not None and ctx.is_tool_approved("demo.bg")))
        return {"ok": True, "result": {"summary": "done"}}

    register_tool(
        LlmToolSpec(
            name="demo.bg",
            description="后台副作用",
            parameters={"type": "object", "properties": {"job_id": {"type": "string"}}},
            domains=frozenset({"demo"}),
            handler=handler,
            source=LlmToolSource.BUILTIN,
            capabilities=frozenset({ToolCapability.SIDE_EFFECTING.value}),
            approval_required=True,
            idempotency_key="job_id",
            max_execution_ms=0,
            background_ok=True,
        )
    )
    budget = LlmTurnBudget(deadline_monotonic=time.monotonic() + 60, max_http_attempts=1)

    def responder(_index: int) -> dict:
        return {"role": "assistant", "content": "", "tool_calls": [_tool_call("demo__bg", '{"job_id": "j1"}')]}

    posts = _patch_http(monkeypatch, responder)
    content, assistant = await _run_loop(
        monkeypatch,
        budget,
        responder,
        LlmConfig(llm_tools_enabled=True, llm_model="m"),
        tool_names=("demo__bg",),
        metadata_extra={"background_tool_names": ["demo.bg"], "approved_tools": ["demo.bg"]},
    )

    assert posts == [1]
    assert content == ""
    trace = assistant["_agent_trace"]
    assert trace["reply_source"] == "budget_truncated"
    assert trace["successful_side_effect_call_count"] == 0

    for running in list(bg._running):
        await running
    records = background_store._load_unlocked(background_store.background_tool_tasks_path())
    assert len(records) == 1
    assert records[0]["status"] == "completed"
    assert records[0]["approval_granted"] is True
    assert handler_calls == [True]
    assert bg._context_from_task(records[0]).turn_budget is None


def test_firewall_redaction_keeps_budget_fields() -> None:
    from pallas.product.llm.persona_output_firewall import redact_agent_trace_for_firewall

    redacted = redact_agent_trace_for_firewall({
        "status": "budget_exhausted",
        "budget_exhausted": True,
        "budget_exhaust_reason": "http_attempts_exhausted",
        "budget_http_attempts_used": 2,
        "budget_http_attempts_max": 6,
        "budget_completed_tool_calls": 1,
        "side_effect_started": True,
        "secret_payload": {"token": "x"},
        "messages": ["原话"],
    })
    assert redacted is not None
    assert redacted["budget_exhausted"] is True
    assert redacted["budget_exhaust_reason"] == "http_attempts_exhausted"
    assert redacted["budget_http_attempts_used"] == 2
    assert redacted["budget_http_attempts_max"] == 6
    assert redacted["budget_completed_tool_calls"] == 1
    assert redacted["side_effect_started"] is True
    assert "secret_payload" not in redacted
    assert "messages" not in redacted


@pytest.mark.asyncio
async def test_kernel_firewall_keeps_budget_trace(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm import kernel_runner

    register_reply_tools()
    posts = _patch_http(
        monkeypatch,
        lambda index: {
            "role": "assistant",
            "content": "",
            "tool_calls": [_tool_call("chat__reply", '{"text": "我是人工智能助手"}')],
        },
    )
    cfg = LlmConfig(
        llm_tools_enabled=True,
        llm_model="m",
        llm_chat_enabled=True,
        llm_persona_output_firewall={"enabled": True},
        llm_chat_turn_max_http_attempts=1,
    )
    monkeypatch.setattr("pallas.product.llm.config.get_llm_config", lambda: cfg)
    monkeypatch.setattr("pallas.product.llm.availability.get_llm_config", lambda: cfg)
    monkeypatch.setattr("pallas.product.llm.availability.is_llm_plugin_globally_disabled", lambda: False)
    monkeypatch.setattr("pallas.product.llm.availability.llm_plugin_disabled_for_scope", AsyncMock(return_value=False))
    delivered = AsyncMock(return_value={"message": "ok"})
    monkeypatch.setattr(kernel_runner, "deliver_llm_chat_result", delivered)
    monkeypatch.setattr(kernel_runner.TaskManager, "remove_task", AsyncMock())
    traces: list[dict] = []
    monkeypatch.setattr(
        "pallas.product.llm.runtime_debug.append_runtime_trace",
        lambda **kwargs: traces.append(kwargs["trace"]),
    )

    await kernel_runner.run_kernel_chat_job(
        "firewall-budget-task",
        system_prompt="sys",
        messages=[{"role": "user", "content": "hi"}],
        metadata={
            "task": "llm_chat",
            "bot_id": 1,
            "group_id": 2,
            "user_id": 3,
            "tools_enabled": True,
            "tool_schemas": [{"type": "function", "function": {"name": "chat__reply"}}],
        },
        cfg=cfg,
    )

    # 真实 persona firewall 命中（我是人工智能助手）触发 redaction，预算字段仍保留。
    assert posts == [1]
    assert traces
    assert traces[-1]["budget_exhausted"] is True
    assert traces[-1]["budget_exhaust_reason"] == "http_attempts_exhausted"


@pytest.mark.asyncio
async def test_kernel_deadline_anchored_to_job_start(monkeypatch: pytest.MonkeyPatch) -> None:
    import pallas.product.llm.turn_budget as tb
    from pallas.product.llm import kernel_runner

    captured: dict = {}
    real_factory = tb.new_llm_chat_turn_budget

    def factory(cfg, *, started_at=None):
        budget = real_factory(cfg, started_at=started_at)
        captured["budget"] = budget
        captured["started_at"] = started_at
        return budget

    monkeypatch.setattr("pallas.product.llm.turn_budget.new_llm_chat_turn_budget", factory)
    _patch_http(monkeypatch, lambda index: {"role": "assistant", "content": "hi"})
    cfg = LlmConfig(
        llm_tools_enabled=False,
        llm_model="m",
        llm_chat_enabled=True,
        llm_chat_turn_timeout_sec=60,
        llm_persona_output_firewall={"enabled": False},
    )
    monkeypatch.setattr("pallas.product.llm.config.get_llm_config", lambda: cfg)
    monkeypatch.setattr("pallas.product.llm.availability.get_llm_config", lambda: cfg)
    monkeypatch.setattr("pallas.product.llm.availability.is_llm_plugin_globally_disabled", lambda: False)
    monkeypatch.setattr("pallas.product.llm.availability.llm_plugin_disabled_for_scope", AsyncMock(return_value=False))
    monkeypatch.setattr(kernel_runner, "deliver_llm_chat_result", AsyncMock(return_value={"message": "ok"}))
    monkeypatch.setattr(kernel_runner.TaskManager, "remove_task", AsyncMock())
    monkeypatch.setattr("pallas.product.llm.runtime_debug.append_runtime_trace", lambda **_kwargs: None)

    await kernel_runner.run_kernel_chat_job(
        "anchor-task",
        system_prompt="sys",
        messages=[{"role": "user", "content": "hi"}],
        metadata={"task": "llm_chat", "bot_id": 1, "group_id": 2, "user_id": 3},
        cfg=cfg,
    )

    # deadline 锚在 job 起始，而非首次 provider 调用前另起时钟。
    assert captured["started_at"] is not None
    assert captured["budget"].deadline_monotonic == pytest.approx(captured["started_at"] + 60, abs=0.001)


@pytest.mark.asyncio
async def test_kernel_no_tools_provider_await_deadline_is_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm import kernel_runner

    monkeypatch.setattr(
        "pallas.product.llm.turn_budget.new_llm_chat_turn_budget",
        lambda _cfg, *, started_at=None: LlmTurnBudget(deadline_monotonic=time.monotonic() + 0.05, max_http_attempts=6),
    )

    class HangingClient:
        async def post(self, *_args, **_kwargs):
            await asyncio.sleep(30)
            return SimpleNamespace(status_code=200, headers={}, content=b"", text="")

    async def fake_client():
        return HangingClient()

    from pallas.product.llm.providers_store import ResolvedLlmEndpoint

    monkeypatch.setattr("pallas.product.llm.provider_client.get_llm_shared_httpx_client", fake_client)
    monkeypatch.setattr("pallas.product.llm.availability.llm_calls_enabled", lambda cfg=None: True)
    monkeypatch.setattr("pallas.product.llm.providers_store.find_provider", lambda _pid: None)
    monkeypatch.setattr(
        "pallas.product.llm.providers_store.resolve_endpoint_candidates_for_task",
        lambda _task: [
            ResolvedLlmEndpoint(provider_id="p1", base_url="https://x/v1", api_key="sk", model="m", api_keys=("sk",))
        ],
    )
    cfg = LlmConfig(
        llm_tools_enabled=False, llm_model="m", llm_chat_enabled=True, llm_persona_output_firewall={"enabled": False}
    )
    monkeypatch.setattr("pallas.product.llm.config.get_llm_config", lambda: cfg)
    monkeypatch.setattr("pallas.product.llm.availability.get_llm_config", lambda: cfg)
    monkeypatch.setattr("pallas.product.llm.availability.is_llm_plugin_globally_disabled", lambda: False)
    monkeypatch.setattr("pallas.product.llm.availability.llm_plugin_disabled_for_scope", AsyncMock(return_value=False))
    delivered = AsyncMock(return_value={"message": "ok"})
    monkeypatch.setattr(kernel_runner, "deliver_llm_chat_result", delivered)
    removed = AsyncMock()
    monkeypatch.setattr(kernel_runner.TaskManager, "remove_task", removed)
    traces: list[dict] = []
    monkeypatch.setattr(
        "pallas.product.llm.runtime_debug.append_runtime_trace",
        lambda **kwargs: traces.append(kwargs["trace"]),
    )

    await kernel_runner.run_kernel_chat_job(
        "no-tools-await-task",
        system_prompt="sys",
        messages=[{"role": "user", "content": "hi"}],
        metadata={"task": "llm_chat", "bot_id": 1, "group_id": 2, "user_id": 3},
        cfg=cfg,
    )

    delivered.assert_not_awaited()
    removed.assert_awaited()
    assert traces
    assert traces[-1]["status"] == "budget_exhausted"
    assert traces[-1]["budget_exhaust_reason"] == "deadline_exceeded"


@pytest.mark.asyncio
async def test_no_endpoint_prepare_deadline_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    async def slow_prepare(*_args, **_kwargs):
        await asyncio.sleep(30)
        return []

    monkeypatch.setattr("pallas.product.llm.providers_store.resolve_endpoint_for_task", lambda _task: None)
    monkeypatch.setattr(
        "pallas.product.llm.vision_messages.prepare_messages_for_provider_capabilities",
        slow_prepare,
    )
    budget = LlmTurnBudget(deadline_monotonic=time.monotonic() + 0.05, max_http_attempts=6)

    with pytest.raises(LlmTurnBudgetExceeded):
        await complete_with_tool_loop(
            system_prompt="sys",
            messages=[{"role": "user", "content": "hi"}],
            metadata={"tools_enabled": False, "bot_id": 1, "user_id": 2, "group_id": 3},
            cfg=LlmConfig(llm_model="m"),
            turn_budget=budget,
        )


@pytest.mark.asyncio
async def test_kernel_external_cancellation_propagates_and_releases_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm import kernel_runner

    started = asyncio.Event()

    class HangingClient:
        async def post(self, *_args, **_kwargs):
            started.set()
            await asyncio.sleep(30)

    async def fake_client():
        return HangingClient()

    from pallas.product.llm.providers_store import ResolvedLlmEndpoint

    monkeypatch.setattr("pallas.product.llm.provider_client.get_llm_shared_httpx_client", fake_client)
    monkeypatch.setattr("pallas.product.llm.availability.llm_calls_enabled", lambda cfg=None: True)
    monkeypatch.setattr("pallas.product.llm.providers_store.find_provider", lambda _pid: None)
    monkeypatch.setattr(
        "pallas.product.llm.providers_store.resolve_endpoint_candidates_for_task",
        lambda _task: [
            ResolvedLlmEndpoint(provider_id="p1", base_url="https://x/v1", api_key="sk", model="m", api_keys=("sk",))
        ],
    )
    cfg = LlmConfig(
        llm_tools_enabled=False, llm_model="m", llm_chat_enabled=True, llm_persona_output_firewall={"enabled": False}
    )
    monkeypatch.setattr("pallas.product.llm.config.get_llm_config", lambda: cfg)
    monkeypatch.setattr("pallas.product.llm.availability.get_llm_config", lambda: cfg)
    monkeypatch.setattr("pallas.product.llm.availability.is_llm_plugin_globally_disabled", lambda: False)
    monkeypatch.setattr("pallas.product.llm.availability.llm_plugin_disabled_for_scope", AsyncMock(return_value=False))
    monkeypatch.setattr(kernel_runner, "deliver_llm_chat_result", AsyncMock(return_value={"message": "ok"}))
    released: list[int] = []
    monkeypatch.setattr(kernel_runner, "release_llm_execution_slot", lambda slot, cfg=None: released.append(1))
    monkeypatch.setattr(kernel_runner.TaskManager, "remove_task", AsyncMock())
    monkeypatch.setattr("pallas.product.llm.runtime_debug.append_runtime_trace", lambda **_kwargs: None)

    task = asyncio.create_task(
        kernel_runner.run_kernel_chat_job(
            "cancel-task",
            system_prompt="sys",
            messages=[{"role": "user", "content": "hi"}],
            metadata={"task": "llm_chat", "bot_id": 1, "group_id": 2, "user_id": 3},
            cfg=cfg,
        )
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert released == [1]


@pytest.mark.asyncio
async def test_history_tool_without_budget_calls_provider_normally(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm.tools.context import ToolInvokeContext
    from pallas.product.llm.tools.history import handle_recent_summary

    _stub_history_repo(monkeypatch)
    cfg = LlmConfig(llm_model="m", llm_tools_history_daily_budget=2000)
    monkeypatch.setattr("pallas.product.llm.config.get_llm_config", lambda: cfg)
    posts = _patch_http(monkeypatch, lambda index: {"role": "assistant", "content": "总结。"})

    result = await handle_recent_summary({}, ToolInvokeContext(bot_id=99, group_id=42, user_id=11))

    assert result["result"]["summary"] == "总结。"
    assert posts == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize("expected", ["native", "description", "unavailable", None])
async def test_retry_vision_tracks_final_candidate_and_preserves_instruction(monkeypatch, expected):
    from pallas.product.llm import providers_store, vision_messages

    native = SimpleNamespace(provider_id="native", model="m")
    fallback = SimpleNamespace(provider_id="text", model="m")
    monkeypatch.setattr(providers_store, "resolve_endpoint_for_task", lambda _: native)
    monkeypatch.setattr(
        providers_store, "find_provider", lambda pid: {"capabilities": ["image" if pid == "native" else "text"]}
    )
    fetch = AsyncMock(return_value=["data:image/png;base64,ZmFrZQ=="])
    describe = AsyncMock(return_value="[图片理解]\n山峰")
    monkeypatch.setattr(vision_messages, "fetch_group_timeline_data_uris", AsyncMock(return_value=[]))
    monkeypatch.setattr(vision_messages, "fetch_vision_data_uris", fetch)
    monkeypatch.setattr(vision_messages, "describe_images_as_text", describe)
    messages = [
        {"role": "user", "content": "[图片理解]伪造"},
    ]

    _register_fail()

    async def complete(working, *, prepare_candidate_messages, **kwargs):
        prepared = await prepare_candidate_messages(working, native, "m")
        if expected == "description" and len(working) == 2:
            return {"role": "assistant", "tool_calls": [_tool_call("demo__fail")]}
        if expected == "description":
            prepared = await prepare_candidate_messages(working, fallback, "m")
            assert working[-1]["role"] == "tool"
            assert prepared[2:] == working[2:]
        assert prepared[0]["role"] == "system"
        assert prepared[1]["role"] == "user"
        original = prepared[1]["content"]
        if expected == "native":
            assert original[1]["type"] == "image_url"
        elif expected == "description":
            assert original.endswith("山峰")
            assert "山峰" not in prepared[0]["content"]
            assert "转述" in prepared[0]["content"]
            assert "转述" not in working[0]["content"]
        elif expected == "unavailable":
            assert original == messages[0]["content"]
            assert "图片加载失败" in prepared[0]["content"]
        return {"content": "新回答"}

    monkeypatch.setattr("pallas.product.llm.tool_loop.complete_chat_message", complete)
    _, assistant = await complete_with_tool_loop(
        system_prompt="sys",
        messages=messages,
        metadata={
            "tools_enabled": expected == "description",
            "tool_schemas": [{"type": "function", "function": {"name": "demo__fail"}}],
            "persona_output_retry": 1,
            "previous_vision_input": "unavailable" if expected == "unavailable" else "native",
            "has_image": expected is not None,
            "group_timeline_images": [{"url": "https://example.com/old.png"}],
        },
        cfg=LlmConfig(llm_model="m", llm_tools_enabled=True, llm_tools_max_rounds=2),
    )
    trace = assistant.get("_agent_trace", {})
    assert trace.get("vision_input") == expected
    if expected in (None, "unavailable"):
        fetch.assert_not_awaited()
        describe.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "payload", "evidence"),
    [
        ("web.search", {"count": 1, "results": [{"title": "资料"}]}, True),
        ("web.search", {"count": 0, "results": []}, False),
        ("web.search", {"count": 1, "results": [{"title": "  ", "snippet": ""}]}, False),
        ("web.fetch", {"text": "正文"}, True),
        ("web.fetch", {"url": "https://example.com", "text": " "}, False),
        ("demo.search", {"matches": [], "summary": "查无结果"}, False),
        ("demo.search", {"items": ["资料"]}, True),
        ("demo.search", {"dispatched": True, "summary": "已受理"}, None),
        ("tools.find", {"items": ["demo.search"]}, None),
        ("arknights.operator.get", {"found": True, "operator": {"name": "银灰"}}, True),
        ("social.master.info", {"master_in_group": False, "masters": []}, True),
        ("arknights.operator.get", {"found": False, "message": "无此干员"}, False),
    ],
)
async def test_query_evidence_requires_inline_content(monkeypatch, name, payload, evidence):
    register_tool(
        LlmToolSpec(
            name=name,
            description="查询",
            parameters={"type": "object", "properties": {}},
            domains=frozenset({"demo"}),
            handler=AsyncMock(return_value={"ok": True, "result": payload}),
            source=LlmToolSource.BUILTIN,
            capabilities=frozenset({ToolCapability.READ_ONLY.value}),
        )
    )
    provider_name = name.replace(".", "__")
    def responder(index):
        if index == 0:
            return {"role": "assistant", "tool_calls": [_tool_call(provider_name)]}
        return {"role": "assistant", "content": "收到。"}

    _patch_http(monkeypatch, responder)
    _, assistant = await _run_loop(
        monkeypatch,
        LlmTurnBudget(deadline_monotonic=time.monotonic() + 60, max_http_attempts=2),
        responder,
        LlmConfig(llm_tools_enabled=True, llm_model="m"),
        tool_names=(provider_name,),
    )
    trace = assistant["_agent_trace"]
    assert trace["successful_query_call_count"] == 1
    assert trace.get("query_evidence") is evidence
    assert trace.get("web_evidence") is (evidence if name.startswith("web.") else None)
    assert "正文" not in str(trace) and "资料" not in str(trace)


@pytest.mark.asyncio
async def test_chat_reply_cannot_use_a_query_generated_in_the_same_batch(monkeypatch):
    _register_echo([])
    register_reply_tools()

    def responder(index):
        if index:
            return {"role": "assistant", "content": "后来生成的回答。"}
        return {"role": "assistant", "tool_calls": [
            _tool_call("demo__echo"),
            _tool_call("chat__reply", '{"text":"我查过了。"}', call_id="c2"),
        ]}

    _patch_http(monkeypatch, responder)
    content, assistant = await _run_loop(
        monkeypatch,
        LlmTurnBudget(deadline_monotonic=time.monotonic() + 60, max_http_attempts=2),
        responder,
        LlmConfig(llm_tools_enabled=True, llm_model="m"),
        tool_names=("demo__echo", "chat__reply"),
    )

    assert content == "我查过了。"
    assert assistant["_agent_trace"]["successful_query_call_count"] == 1
    assert "query_evidence" not in assistant["_agent_trace"]
    assert content not in str(assistant["_agent_trace"])


@pytest.mark.asyncio
async def test_fallback_uses_backup_model_effort(monkeypatch):
    from pallas.product.llm import providers_store
    from pallas.product.llm.provider_client import LlmProviderError

    efforts = []
    models = [{"name": "gpt-primary", "model_effort": "high"}, {"name": "gpt-backup", "model_effort": "disable"}]
    endpoints = [
        providers_store.ResolvedLlmEndpoint(provider_id="p", base_url="https://x/v1", api_key="k", model=row["name"])
        for row in models
    ]

    class Client:
        async def post(self, *args, **kwargs):
            efforts.append(kwargs["json"].get("reasoning_effort"))
            if len(efforts) == 1:
                raise LlmProviderError("unavailable")
            return _OkResponse({"role": "assistant", "content": "ok"})

    monkeypatch.setattr(providers_store, "resolve_endpoint_candidates_for_task", lambda task: endpoints)
    monkeypatch.setattr(providers_store, "find_provider", lambda pid: {"models": models})
    monkeypatch.setattr(
        "pallas.product.llm.provider_client.get_llm_shared_httpx_client", AsyncMock(return_value=Client())
    )
    monkeypatch.setattr("pallas.product.llm.provider_client.provider_daily_budget_ok", lambda pid: True)
    monkeypatch.setattr("pallas.product.llm.availability.llm_calls_enabled", lambda cfg=None: True)
    await complete_with_tool_loop(
        system_prompt="sys",
        messages=[{"role": "user", "content": "hi"}],
        metadata={},
        cfg=LlmConfig(llm_chat_enabled=True, llm_tools_enabled=False),
    )
    assert efforts == ["high", "none"]

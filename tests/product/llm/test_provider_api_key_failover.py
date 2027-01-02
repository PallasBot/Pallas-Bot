"""Provider 多密钥 failover。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from pallas.product.llm.provider_client import (
    LlmProviderError,
    endpoint_api_keys,
    mask_api_key_hint,
    should_failover_api_key,
)
from pallas.product.llm.providers_store import resolve_provider_api_keys


def test_provider_api_keys_preserve_order_and_prefer_tuple() -> None:
    assert resolve_provider_api_keys({"api_keys": ["sk-b", "sk-a"], "api_key": "sk-b"}) == [
        "sk-b",
        "sk-a",
    ]
    assert resolve_provider_api_keys({"api_key": "sk-only"}) == ["sk-only"]
    assert resolve_provider_api_keys({}) == []
    endpoint = SimpleNamespace(api_key="sk-old", api_keys=("sk-1", "sk-2"))
    assert endpoint_api_keys(endpoint, fallback="sk-fb") == ["sk-1", "sk-2"]
    endpoint2 = SimpleNamespace(api_key="sk-single", api_keys=())
    assert endpoint_api_keys(endpoint2, fallback="sk-fb") == ["sk-single"]


def test_should_failover_api_key_statuses() -> None:
    assert should_failover_api_key(LlmProviderError("x", status=401)) is True
    assert should_failover_api_key(LlmProviderError("x", status=403)) is True
    assert should_failover_api_key(LlmProviderError("x", status=429)) is True
    assert should_failover_api_key(LlmProviderError("x", status=502)) is True
    assert should_failover_api_key(LlmProviderError("x", status=503)) is True
    assert should_failover_api_key(LlmProviderError("x", status=400)) is False
    assert should_failover_api_key(LlmProviderError("x", status=500)) is False
    assert should_failover_api_key(RuntimeError("x")) is False


def test_mask_api_key_hint() -> None:
    assert mask_api_key_hint("sk-abcdefgh") == "sk-abc*****fgh"
    assert mask_api_key_hint("short-key") == "****"


@pytest.mark.asyncio
async def test_chat_tries_next_api_key_on_429(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm import provider_client as pc
    from pallas.product.llm.providers_store import ResolvedLlmEndpoint

    calls: list[str] = []

    async def fake_post(*_args, **kwargs):
        key = str(kwargs.get("api_key") or "")
        calls.append(key)
        if key == "sk-bad":
            raise LlmProviderError("rate", status=429)
        return {"choices": [{"message": {"content": "ok"}}]}

    monkeypatch.setattr(pc, "_post_provider_chat", fake_post)
    monkeypatch.setattr(
        "pallas.product.llm.providers_store.resolve_endpoint_candidates_for_task",
        lambda _task: [
            ResolvedLlmEndpoint(
                provider_id="p1",
                base_url="https://example.com/v1",
                api_key="sk-bad",
                model="m1",
                api_keys=("sk-bad", "sk-good"),
            )
        ],
    )
    monkeypatch.setattr(
        pc,
        "get_llm_config",
        lambda: SimpleNamespace(llm_api_key="", llm_model="", chat_timeout_sec=10.0, llm_chat_enabled=True),
    )

    result = await pc.complete_chat_message(
        [{"role": "user", "content": "hi"}],
        model="m1",
        task="llm_chat",
    )
    assert calls == ["sk-bad", "sk-good"]
    assert result["choices"][0]["message"]["content"] == "ok"


@pytest.mark.asyncio
async def test_chat_does_not_failover_key_on_400(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm import provider_client as pc
    from pallas.product.llm.providers_store import ResolvedLlmEndpoint

    calls: list[str] = []

    async def fake_post(*_args, **kwargs):
        key = str(kwargs.get("api_key") or "")
        calls.append(key)
        raise LlmProviderError("bad request", status=400)

    monkeypatch.setattr(pc, "_post_provider_chat", fake_post)
    monkeypatch.setattr(
        "pallas.product.llm.providers_store.resolve_endpoint_candidates_for_task",
        lambda _task: [
            ResolvedLlmEndpoint(
                provider_id="p1",
                base_url="https://example.com/v1",
                api_key="sk-1",
                model="m1",
                api_keys=("sk-1", "sk-2"),
            )
        ],
    )
    monkeypatch.setattr(
        pc,
        "get_llm_config",
        lambda: SimpleNamespace(llm_api_key="", llm_model="", chat_timeout_sec=10.0, llm_chat_enabled=True),
    )

    with pytest.raises(LlmProviderError) as exc_info:
        await pc.complete_chat_message(
            [{"role": "user", "content": "hi"}],
            model="m1",
            task="llm_chat",
        )
    assert exc_info.value.status == 400
    assert calls == ["sk-1"]


@pytest.mark.asyncio
async def test_model_quota_recovers_and_preserves_other_keys(monkeypatch):
    from pallas.product.llm import provider_client as pc
    from pallas.product.llm.provider_client import client

    calls = []

    async def post(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            pc.raise_provider_http_error(SimpleNamespace(status_code=429, text='{"error":{"code":"model_cooldown"}}'))
        if len(calls) == 3:
            with pytest.raises(pc.ModelQuotaCooldownError):
                await pc._post_provider_chat([], api_key="a", **opts)
        return {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}

    clock = SimpleNamespace(monotonic=lambda: 100)
    monkeypatch.setattr(client, "time", clock)
    monkeypatch.setattr(client, "_quota_until", {})
    monkeypatch.setattr("pallas.product.llm.providers_store.resolve_endpoint_candidates_for_task", lambda task: [])
    monkeypatch.setattr(pc, "_post_chat_completions", post)
    opts = dict(base_url="https://quota.test", model="m", options={}, tools=[], timeout_sec=10)
    for task in ("llm_chat", "memory"):
        with pytest.raises(LlmProviderError):
            await pc._post_provider_chat([], api_key="a", task=task, **opts)
    assert len(calls) == 1
    cfg = SimpleNamespace(llm_base_url=opts["base_url"], llm_api_key="a", llm_model="m")
    assert client.task_quota_paused("memory_ip_knowledge", cfg)
    await pc._post_provider_chat([], api_key="b", **opts)
    clock.monotonic = lambda: 401
    assert not client.task_quota_paused("memory_ip_knowledge", cfg)
    await pc._post_provider_chat([], api_key="a", **opts)
    assert len(calls) == 3
    assert not client.task_quota_paused("memory_ip_knowledge", cfg)
    with pytest.raises(LlmProviderError) as error:
        pc.raise_provider_http_error(SimpleNamespace(status_code=429, text='{"error":{"code":"rate_limit_exceeded"}}'))
    assert not error.value.quota_exhausted


@pytest.mark.asyncio
async def test_post_provider_chat_fills_provider_effort_from_config(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm import provider_client as pc

    captured: dict = {}

    async def fake_post_chat(*_args, **_kwargs):
        captured["options"] = _kwargs.get("options") or {}
        return {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}

    monkeypatch.setattr(pc, "_post_chat_completions", fake_post_chat)
    monkeypatch.setattr(
        "pallas.product.llm.providers_store.find_provider",
        lambda pid: {"id": pid, "model_effort": "disable"} if pid == "aliyun" else None,
    )

    await pc._post_provider_chat(
        [{"role": "user", "content": "hi"}],
        base_url="https://example.com/v1",
        api_key="sk",
        model="qwen3.7-max",
        options={},
        tools=[],
        timeout_sec=10.0,
        request_method="chat_completions",
        task="llm_chat",
        provider_id="aliyun",
    )
    assert captured["options"]["model_effort"] == "disable"


@pytest.mark.asyncio
async def test_post_provider_chat_keeps_explicit_effort(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm import provider_client as pc

    captured: dict = {}

    async def fake_post_chat(*_args, **_kwargs):
        captured["options"] = _kwargs.get("options") or {}
        return {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}

    monkeypatch.setattr(pc, "_post_chat_completions", fake_post_chat)
    monkeypatch.setattr("pallas.product.llm.providers_store.find_provider", lambda pid: None)

    await pc._post_provider_chat(
        [{"role": "user", "content": "hi"}],
        base_url="https://example.com/v1",
        api_key="sk",
        model="qwen3.7-max",
        options={"model_effort": "high"},
        tools=[],
        timeout_sec=10.0,
        request_method="chat_completions",
        task="llm_chat",
        provider_id="aliyun",
    )
    assert captured["options"]["model_effort"] == "high"


def test_provider_daily_budget_ok_respects_tokens_cap(monkeypatch) -> None:
    from pallas.product.llm.provider_client import provider_daily_budget_ok

    monkeypatch.setattr(
        "pallas.product.llm.providers_store.find_provider",
        lambda pid: {"daily_tokens_cap": 1000, "daily_cost_cap": 0.0},
    )
    monkeypatch.setattr(
        "pallas.product.llm.daily_budget.used_today",
        lambda *a, **k: {"calls": 1.0, "tokens": 1000.0, "cost": 0.0},
    )
    assert provider_daily_budget_ok("ds") is False
    monkeypatch.setattr(
        "pallas.product.llm.daily_budget.used_today",
        lambda *a, **k: {"calls": 1.0, "tokens": 999.0, "cost": 0.0},
    )
    assert provider_daily_budget_ok("ds") is True


def test_provider_daily_budget_ok_respects_cost_cap(monkeypatch) -> None:
    from pallas.product.llm.provider_client import provider_daily_budget_ok

    monkeypatch.setattr(
        "pallas.product.llm.providers_store.find_provider",
        lambda pid: {"daily_tokens_cap": 0, "daily_cost_cap": 5.0},
    )
    monkeypatch.setattr(
        "pallas.product.llm.daily_budget.used_today",
        lambda *a, **k: {"calls": 1.0, "tokens": 0.0, "cost": 5.0},
    )
    assert provider_daily_budget_ok("ds") is False
    monkeypatch.setattr(
        "pallas.product.llm.daily_budget.used_today",
        lambda *a, **k: {"calls": 1.0, "tokens": 0.0, "cost": 4.9},
    )
    assert provider_daily_budget_ok("ds") is True


def test_provider_daily_budget_ok_unlimited_when_no_caps(monkeypatch) -> None:
    from pallas.product.llm.provider_client import provider_daily_budget_ok

    monkeypatch.setattr(
        "pallas.product.llm.providers_store.find_provider",
        lambda pid: {"daily_tokens_cap": 0, "daily_cost_cap": 0.0},
    )
    assert provider_daily_budget_ok("ds") is True


@pytest.mark.asyncio
async def test_tool_choice_retry_stops_when_exit_gate_closes(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm import provider_client as pc
    from pallas.product.llm.availability import LlmChatExitGateError

    enabled = True
    calls = []

    async def gate() -> None:
        if not enabled:
            raise LlmChatExitGateError("global_disabled_after_submit")

    async def post(*args, **kwargs):
        nonlocal enabled
        calls.append(kwargs["options"]["tool_choice"])
        enabled = False
        raise LlmProviderError("tool_choice required is unsupported", status=400)

    monkeypatch.setattr(pc, "_post_chat_completions", post)
    monkeypatch.setattr(pc, "provider_daily_budget_ok", lambda _: True)
    monkeypatch.setattr("pallas.product.llm.providers_store.find_provider", lambda _: None)
    pc.clear_tool_choice_compatibility_cache()
    try:
        with pytest.raises(LlmChatExitGateError):
            await pc.complete_chat_message(
                [{"role": "user", "content": "hi"}],
                cfg=SimpleNamespace(llm_chat_enabled=True, llm_api_key="", chat_timeout_sec=10),
                base_url="https://example.com/v1",
                model="review-model",
                options={"tool_choice": "required"},
                tools=[{"type": "function", "function": {"name": "lookup"}}],
                exit_gate=gate,
            )
        assert calls == ["required"]
    finally:
        pc.clear_tool_choice_compatibility_cache()


@pytest.mark.asyncio
async def test_exit_gate_stops_api_key_and_provider_failover(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm import provider_client as pc
    from pallas.product.llm.availability import LlmChatExitGateError
    from pallas.product.llm.providers_store import ResolvedLlmEndpoint

    enabled = True
    calls: list[tuple[str, str]] = []

    async def gate() -> None:
        if not enabled:
            raise LlmChatExitGateError("global_disabled_after_submit")

    async def fail_request(*_args, **kwargs):
        nonlocal enabled
        calls.append((kwargs["provider_id"], kwargs["api_key"]))
        enabled = False
        raise LlmProviderError("unauthorized", status=401)

    endpoints = [
        ResolvedLlmEndpoint(
            provider_id="primary",
            base_url="https://primary.example/v1",
            api_key="sk-first",
            model="m1",
            api_keys=("sk-first", "sk-second"),
        ),
        ResolvedLlmEndpoint(
            provider_id="backup",
            base_url="https://backup.example/v1",
            api_key="sk-backup",
            model="m2",
            api_keys=("sk-backup",),
        ),
    ]
    monkeypatch.setattr(pc, "_post_chat_completions", fail_request)
    monkeypatch.setattr(pc, "provider_daily_budget_ok", lambda _: True)
    monkeypatch.setattr("pallas.product.llm.providers_store.find_provider", lambda _: None)
    monkeypatch.setattr("pallas.product.llm.providers_store.resolve_endpoint_candidates_for_task", lambda _: endpoints)
    monkeypatch.setattr("pallas.product.llm.availability.is_llm_plugin_globally_disabled", lambda: False)

    with pytest.raises(LlmChatExitGateError):
        await pc.complete_chat_message(
            [{"role": "user", "content": "hi"}],
            cfg=SimpleNamespace(llm_chat_enabled=True, llm_api_key="", chat_timeout_sec=10),
            model="m1",
            task="llm_chat",
            exit_gate=gate,
        )

    assert calls == [("primary", "sk-first")]


@pytest.mark.parametrize(
    ("method", "model", "effort", "expected"),
    [
        ("chat_completions", "gpt-6-luna", "disable", {"reasoning_effort": "none"}),
        ("chat_completions", "openai/GPT-6", "xhigh", {"reasoning_effort": "xhigh"}),
        ("chat_completions", "gpt-6-luna", "max", {"reasoning_effort": "max"}),
        ("responses", "gpt-6", "xhigh", {"reasoning": {"effort": "xhigh"}}),
        ("responses", "gpt-6", "disable", {"reasoning": {"effort": "none"}}),
        (
            "chat_completions",
            "deepseek/deepseek-flash",
            "max",
            {"thinking": {"type": "enabled"}, "reasoning_effort": "max"},
        ),
        ("chat_completions", "qwen3", "disable", {"thinking": {"type": "disabled"}, "enable_thinking": False}),
        ("anthropic_messages", "claude", "disable", {"thinking": {"type": "disabled"}}),
        (
            "anthropic_messages",
            "claude",
            "high",
            {"thinking": {"type": "enabled", "budget_tokens": 8192}, "max_tokens": 9216},
        ),
    ],
)
def test_registered_effort_wire_format(method, model, effort, expected):
    from pallas.product.llm.provider_client import apply_model_effort_to_payload
    from pallas.product.llm.providers_store import provider_model_effort

    row = {"models": [{"name": model, "model_effort": effort}]}
    payload = {}
    apply_model_effort_to_payload(
        payload, {"model_effort": provider_model_effort(row, model)}, model=model, request_method=method
    )
    assert payload == expected


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("gpt-6-luna", {"reasoning_effort": "high"}),
        ("vendor/deepseek-chat", {"thinking": {"type": "disabled"}, "reasoning_effort": "none"}),
        ("qwen3", {"thinking": {"type": "disabled"}, "enable_thinking": False, "reasoning_effort": "none"}),
    ],
)
def test_required_tool_effort_uses_actual_model(model, expected):
    from pallas.product.llm.provider_client import apply_model_effort_to_payload

    payload = {"tool_choice": "required"}
    apply_model_effort_to_payload(payload, {"model_effort": "high"}, model=model, reasoning_effort_none_on_disable=True)
    assert payload == {"tool_choice": "required", **expected}

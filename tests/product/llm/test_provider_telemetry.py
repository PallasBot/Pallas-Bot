from __future__ import annotations

import json
from typing import Any

import pytest

from pallas.product.llm.turn_telemetry import build_turn_event


def _capture_events(events: list[dict[str, object]]):
    def capture(**fields: object) -> None:
        events.append(build_turn_event(hash_key=b"provider-test-key", **fields))

    return capture


def _provider_call_kwargs() -> dict[str, Any]:
    return {
        "base_url": "https://provider.example/v1",
        "api_key": "sk-test",
        "model": "demo-model",
        "options": {"model_effort": "disable"},
        "tools": None,
        "timeout_sec": 5.0,
        "request_method": "chat_completions",
        "task": "llm_chat",
        "provider_id": "demo-provider",
        "telemetry_context": {
            "turn_id": "turn-provider",
            "request_id": "request-provider",
            "trigger_source": "alias",
        },
    }


@pytest.mark.asyncio
async def test_provider_success_emits_privacy_safe_attempt_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pallas.product.llm import provider_client as mod

    events: list[dict[str, object]] = []
    monkeypatch.setattr(mod, "record_turn_event", _capture_events(events))
    monkeypatch.setattr("pallas.product.llm.provider_request_metrics.record_provider_request", lambda **_kwargs: None)

    async def fake_post(_messages: list[dict[str, Any]], **_kwargs: object) -> dict[str, Any]:
        return {"role": "assistant", "content": "ok"}

    monkeypatch.setattr(mod, "_post_chat_completions", fake_post)

    result = await mod._post_provider_chat(
        [{"role": "user", "content": "secret prompt"}],
        **_provider_call_kwargs(),
    )

    assert result["content"] == "ok"
    assert len(events) == 1
    event = events[0]
    assert event["stage"] == "provider"
    assert event["decision"] == "success"
    assert event["turn_id"] == "turn-provider"
    assert event["request_id_hash"]
    assert event["provider"] == "demo-provider"
    assert event["model"] == "demo-model"
    assert event["request_method"] == "chat_completions"
    assert event["attempt"] == 1
    assert event["latency_ms"] >= 0
    assert "no_output_shape" not in event
    serialized = json.dumps(event, ensure_ascii=False)
    assert "secret prompt" not in serialized
    assert "messages" not in event
    assert "exception" not in event


def test_provider_usage_receives_trigger_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pallas.product.llm import provider_client as mod
    from pallas.product.llm import token_metrics

    captured: list[dict[str, object]] = []
    monkeypatch.setattr(
        token_metrics,
        "record_llm_token_usage",
        lambda **kwargs: captured.append(kwargs),
    )
    mod._record_usage_from_payload(
        {"usage": {"prompt_tokens": 3, "completion_tokens": 2}},
        task="llm_chat",
        provider_id="demo-provider",
        model="demo-model",
        telemetry_context={"trigger_source": "alias"},
    )

    assert captured[0]["trigger_source"] == "alias"
    assert captured[0]["group_id"] is None


def test_telemetry_metadata_preserves_trigger_source() -> None:
    from pallas.product.llm.turn_telemetry import telemetry_metadata

    assert telemetry_metadata({"turn_id": "turn-1", "speak_trigger": "followup"}) == {
        "turn_id": "turn-1",
        "trigger_source": "followup",
    }
    assert telemetry_metadata({"turn_id": "turn-1", "group_id": 733291779}) == {
        "turn_id": "turn-1",
        "group_id": "733291779",
    }


def test_provider_usage_receives_group_id(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm import provider_client as mod
    from pallas.product.llm import token_metrics

    captured: list[dict[str, object]] = []
    monkeypatch.setattr(
        token_metrics,
        "record_llm_token_usage",
        lambda **kwargs: captured.append(kwargs),
    )
    mod._record_usage_from_payload(
        {"usage": {"prompt_tokens": 3, "completion_tokens": 2}},
        task="llm_chat",
        provider_id="demo-provider",
        model="demo-model",
        telemetry_context={"trigger_source": "alias", "group_id": "733291779"},
    )

    assert captured[0]["group_id"] == "733291779"


@pytest.mark.asyncio
async def test_provider_tool_choice_retry_emits_failed_and_success_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pallas.product.llm import provider_client as mod

    mod.clear_tool_choice_compatibility_cache()
    events: list[dict[str, object]] = []
    monkeypatch.setattr(mod, "record_turn_event", _capture_events(events))
    monkeypatch.setattr("pallas.product.llm.provider_request_metrics.record_provider_request", lambda **_kwargs: None)
    calls = 0

    async def fake_post(_messages: list[dict[str, Any]], **kwargs: object) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            assert kwargs["options"]["tool_choice"] == "required"
            raise mod.LlmProviderError("tool_choice unsupported by provider", status=400)
        assert kwargs["options"]["tool_choice"] == "auto"
        return {"role": "assistant", "content": "retried"}

    monkeypatch.setattr(mod, "_post_chat_completions", fake_post)
    kwargs = _provider_call_kwargs()
    kwargs["options"] = {"model_effort": "disable", "tool_choice": "required"}
    kwargs["tools"] = [{"type": "function", "function": {"name": "lookup"}}]

    result = await mod._post_provider_chat(
        [{"role": "user", "content": "secret prompt"}],
        **kwargs,
    )

    assert result["content"] == "retried"
    assert [event["decision"] for event in events] == ["failed", "success"]
    assert [event["attempt"] for event in events] == [1, 2]
    assert all(event["turn_id"] == "turn-provider" for event in events)
    assert events[0]["failure_class"] == "http_400"
    assert events[0]["reason"] == "tool_choice_retry"


@pytest.mark.asyncio
async def test_no_output_retry_emits_failed_and_success_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pallas.product.llm import provider_client as mod
    from pallas.product.llm.turn_budget import LlmTurnBudget

    events: list[dict[str, object]] = []
    monkeypatch.setattr(mod, "record_turn_event", _capture_events(events))
    monkeypatch.setattr("pallas.product.llm.provider_request_metrics.record_provider_request", lambda **_kwargs: None)
    calls = 0
    seen_messages: list[list[dict[str, Any]]] = []
    budget = LlmTurnBudget(max_http_attempts=2)

    async def empty_then_ok(_messages: list[dict[str, Any]], **_kwargs: object) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        seen_messages.append(_messages)
        budget.claim_http_attempt()
        if calls == 1:
            raise mod.LlmProviderError(
                "empty provider content",
                failure_class="no_output",
                no_output_shape="json_empty_choices",
            )
        return {"role": "assistant", "content": "recovered"}

    monkeypatch.setattr(mod, "_post_chat_completions", empty_then_ok)
    kwargs = _provider_call_kwargs()
    kwargs["provider_id"] = "cpa"
    kwargs["turn_budget"] = budget

    result = await mod._post_provider_chat(
        [{"role": "user", "content": "secret prompt"}],
        **kwargs,
    )

    assert result["content"] == "recovered"
    assert calls == 2
    assert budget.used_http_attempts == 2
    assert seen_messages[0] is seen_messages[1]
    assert [event["decision"] for event in events] == ["failed", "success"]
    assert [event["attempt"] for event in events] == [1, 2]
    assert events[0]["no_output_shape"] == "json_empty_choices"
    assert "no_output_shape" not in events[1]


@pytest.mark.asyncio
async def test_no_output_retry_is_limited_to_one_extra_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pallas.product.llm import provider_client as mod
    from pallas.product.llm.turn_budget import LlmTurnBudget

    events: list[dict[str, object]] = []
    monkeypatch.setattr(mod, "record_turn_event", _capture_events(events))
    monkeypatch.setattr("pallas.product.llm.provider_request_metrics.record_provider_request", lambda **_kwargs: None)
    calls = 0
    budget = LlmTurnBudget(max_http_attempts=4)

    async def always_empty(_messages: list[dict[str, Any]], **_kwargs: object) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        budget.claim_http_attempt()
        raise mod.LlmProviderError(
            "empty provider content",
            failure_class="no_output",
            no_output_shape="sse_no_usable_output",
        )

    monkeypatch.setattr(mod, "_post_chat_completions", always_empty)
    kwargs = _provider_call_kwargs()
    kwargs["provider_id"] = "cpa"
    kwargs["turn_budget"] = budget

    with pytest.raises(mod.LlmProviderError) as caught:
        await mod._post_provider_chat(
            [{"role": "user", "content": "secret prompt"}],
            **kwargs,
        )

    assert caught.value.failure_class == "no_output"
    assert calls == 2
    assert budget.used_http_attempts == 2
    assert [event["attempt"] for event in events] == [1, 2]
    assert [event["no_output_shape"] for event in events] == [
        "sse_no_usable_output",
        "sse_no_usable_output",
    ]


@pytest.mark.asyncio
async def test_no_output_retry_is_shared_with_tool_choice_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pallas.product.llm import provider_client as mod
    from pallas.product.llm.turn_budget import LlmTurnBudget

    mod.clear_tool_choice_compatibility_cache()
    calls = 0
    budget = LlmTurnBudget(max_http_attempts=4)

    async def no_output_then_incompatible(_messages: list[dict[str, Any]], **_kwargs: object) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        budget.claim_http_attempt()
        if calls == 1:
            raise mod.LlmProviderError("empty provider content", failure_class="no_output")
        if calls == 2:
            raise mod.LlmProviderError("tool_choice unsupported by provider", status=400)
        raise mod.LlmProviderError("empty provider content", failure_class="no_output")

    monkeypatch.setattr(mod, "record_turn_event", lambda **_fields: None)
    monkeypatch.setattr("pallas.product.llm.provider_request_metrics.record_provider_request", lambda **_kwargs: None)
    monkeypatch.setattr(mod, "_post_chat_completions", no_output_then_incompatible)
    kwargs = _provider_call_kwargs()
    kwargs["options"] = {"model_effort": "disable", "tool_choice": "required"}
    kwargs["tools"] = [{"type": "function", "function": {"name": "lookup"}}]
    kwargs["turn_budget"] = budget

    with pytest.raises(mod.LlmProviderError) as caught:
        await mod._post_provider_chat(
            [{"role": "user", "content": "secret prompt"}],
            **kwargs,
        )

    assert caught.value.status == 400
    assert calls == 3
    assert budget.used_http_attempts == 3


@pytest.mark.asyncio
async def test_no_output_retry_requires_shared_turn_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pallas.product.llm import provider_client as mod

    calls = 0
    monkeypatch.setattr(mod, "record_turn_event", lambda **_fields: None)
    monkeypatch.setattr("pallas.product.llm.provider_request_metrics.record_provider_request", lambda **_kwargs: None)

    async def empty(_messages: list[dict[str, Any]], **_kwargs: object) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        raise mod.LlmProviderError("empty provider content", failure_class="no_output")

    monkeypatch.setattr(mod, "_post_chat_completions", empty)

    with pytest.raises(mod.LlmProviderError) as caught:
        await mod._post_provider_chat(
            [{"role": "user", "content": "secret prompt"}],
            **_provider_call_kwargs(),
        )

    assert caught.value.failure_class == "no_output"
    assert calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "failure_class"),
    [
        (TimeoutError("private timeout detail"), "timeout"),
        (None, "http_503"),
    ],
)
async def test_provider_failure_emits_fixed_failure_class_without_exception_text(
    monkeypatch: pytest.MonkeyPatch,
    error: BaseException | None,
    failure_class: str,
) -> None:
    from pallas.product.llm import provider_client as mod

    events: list[dict[str, object]] = []
    monkeypatch.setattr(mod, "record_turn_event", _capture_events(events))
    monkeypatch.setattr("pallas.product.llm.provider_request_metrics.record_provider_request", lambda **_kwargs: None)

    async def fake_post(_messages: list[dict[str, Any]], **_kwargs: object) -> dict[str, Any]:
        if error is None:
            raise mod.LlmProviderError("private upstream detail", status=503)
        raise error

    monkeypatch.setattr(mod, "_post_chat_completions", fake_post)
    kwargs = _provider_call_kwargs()
    kwargs["provider_id"] = "cpa"

    with pytest.raises((TimeoutError, mod.LlmProviderError)):
        await mod._post_provider_chat(
            [{"role": "user", "content": "secret prompt"}],
            **kwargs,
        )

    assert len(events) == 1
    event = events[0]
    assert event["decision"] == "failed"
    assert event["failure_class"] == failure_class
    assert "no_output_shape" not in event
    assert "private timeout detail" not in json.dumps(event)
    assert "private upstream detail" not in json.dumps(event)


def test_provider_attempt_without_turn_id_is_not_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm import provider_client as mod

    events: list[dict[str, object]] = []
    monkeypatch.setattr(mod, "record_turn_event", lambda **fields: events.append(fields))

    mod._emit_provider_attempt(
        telemetry_context={"request_id": "private-request-id"},
        decision="failed",
        reason="provider_request",
        provider="cpa",
        model="model",
        request_method="chat_completions",
        attempt=1,
        latency_ms=3,
        failure_class="no_output",
        no_output_shape="json_empty_choices",
    )

    assert events == []

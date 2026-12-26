from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from pallas.product.llm import delivery as llm_delivery
from pallas.product.llm.config import LlmConfig
from pallas.product.llm.turn_telemetry import build_turn_event


@pytest.fixture(autouse=True)
def allow_enabled_llm_delivery(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = LlmConfig(llm_chat_enabled=True)
    monkeypatch.setattr("pallas.product.llm.availability.get_llm_config", lambda: cfg)
    monkeypatch.setattr("pallas.product.llm.availability.is_llm_plugin_globally_disabled", lambda: False)
    monkeypatch.setattr("pallas.product.llm.availability.llm_plugin_disabled_for_scope", AsyncMock(return_value=False))


def _capture_events(events: list[dict[str, object]]):
    def capture(**fields: object) -> None:
        events.append(build_turn_event(hash_key=b"delivery-test-key", **fields))

    return capture


def _task() -> dict[str, object]:
    return {
        "turn_id": "turn-delivery",
        "task_type": "llm_chat",
        "bot_id": 99,
        "group_id": 42,
        "user_id": 7,
    }


@pytest.mark.asyncio
async def test_delivery_emits_silent_output_and_delivery_events_without_reply_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[dict[str, object]] = []
    monkeypatch.setattr(llm_delivery, "record_turn_event", _capture_events(events))
    monkeypatch.setattr(llm_delivery, "should_append_llm_session", lambda _task: False)
    monkeypatch.setattr(llm_delivery, "get_llm_config", lambda: LlmConfig(llm_reply_postprocess_enabled=False))

    result = await llm_delivery.deliver_llm_callback_success(
        "request-delivery-silent",
        _task(),
        bot=SimpleNamespace(self_id="99"),
        group_id=42,
        bot_id=99,
        bot_id_str="99",
        text="",
        parsed_agent_trace=None,
        history_summary=None,
        history_keep_messages=None,
    )

    assert result.reply_text == ""
    assert result.text_delivered is False
    assert result.delivered is False
    assert result.status == "silent"
    output = next(event for event in events if event["stage"] == "output")
    delivery = next(event for event in events if event["stage"] == "delivery")
    assert output["output_filter_action"] == "silent"
    assert delivery["delivery_status"] == "silent"
    assert delivery["sent_bubble_count"] == 0
    assert delivery["total_bubble_count"] == 0
    assert "reply_text" not in output
    assert "text" not in output


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("delivered_flags", "expected_status", "expected_delivered"),
    [
        ([True, True, True], "sent", True),
        ([False], "failed", False),
        ([True, False], "partial", False),
    ],
)
async def test_delivery_emits_status_for_complete_and_partial_bubbles(
    monkeypatch: pytest.MonkeyPatch,
    delivered_flags: list[bool],
    expected_status: str,
    expected_delivered: bool,
) -> None:
    events: list[dict[str, object]] = []
    sent: list[str] = []
    monkeypatch.setattr(llm_delivery, "record_turn_event", _capture_events(events))
    monkeypatch.setattr(llm_delivery, "should_append_llm_session", lambda _task: False)
    monkeypatch.setattr(llm_delivery, "get_llm_config", lambda: LlmConfig(llm_reply_postprocess_enabled=False))

    async def fake_send(_bot, _group_id, text, **_kwargs):
        index = len(sent)
        sent.append(str(text))
        return SimpleNamespace(message_id=index + 1, delivered=delivered_flags[index])

    monkeypatch.setattr(
        "pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt",
        fake_send,
    )

    result = await llm_delivery.deliver_llm_callback_success(
        "request-delivery-status",
        _task(),
        bot=SimpleNamespace(self_id="99"),
        group_id=42,
        bot_id=99,
        bot_id_str="99",
        text='{"reply_segments":["第一条","第二条","第三条"]}',
        parsed_agent_trace={"tool_call_count": 2, "failed_tool_call_count": 1, "raw": "private"},
        history_summary=None,
        history_keep_messages=None,
        sleeper=lambda _delay: None,
    )

    delivery = next(event for event in events if event["stage"] == "delivery")
    assert result[2] is expected_delivered
    assert delivery["tool_call_count"] == 2 and delivery["failed_tool_call_count"] == 1
    assert "private" not in str(delivery)
    assert delivery["delivery_status"] == expected_status
    assert delivery["sent_bubble_count"] == sum(delivered_flags[: len(sent)])
    assert delivery["total_bubble_count"] == 3
    assert delivery["sent_message_id_hashes"]
    assert all("第一条" not in str(event) for event in events)


@pytest.mark.asyncio
async def test_ambient_expiry_silences_only_unaddressed_first_bubble(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.core.platform.ingress import send_queue

    events = []
    monkeypatch.setattr(llm_delivery, "record_turn_event", _capture_events(events))
    monkeypatch.setattr(llm_delivery, "should_append_llm_session", lambda _task: False)
    monkeypatch.setattr(llm_delivery, "claim_ordinary_reply", lambda *_: True)
    monkeypatch.setattr(llm_delivery, "get_llm_config", lambda: LlmConfig(llm_reply_postprocess_enabled=False))

    async def expired(*args, **kwargs):
        if send_queue._SEND_DEADLINE.get() is not None:
            raise send_queue.SendExpiredError()
        return SimpleNamespace(message_id=1, delivered=True)

    monkeypatch.setattr("pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt", expired)
    for direct, tools, status in [(False, 0, "silent"), (True, 0, "sent"), (False, 1, "sent")]:
        result = await llm_delivery.deliver_llm_callback_success(
            "expiry",
            {**_task(), "speak_trigger": "ambient", "is_to_me": direct},
            bot=SimpleNamespace(self_id="99"),
            group_id=42,
            bot_id=99,
            bot_id_str="99",
            text="一起试试",
            parsed_agent_trace={"tool_call_count": tools},
            history_summary=None,
            history_keep_messages=None,
        )
        assert result.status == status
    assert any(event["reason"] == "ambient_expired" for event in events)


@pytest.mark.asyncio
async def test_delivery_records_queue_wait_for_only_first_text_bubble(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.core.platform.ingress import send_queue

    events: list[dict[str, object]] = []
    sent: list[str] = []
    observer_count = 0
    monkeypatch.setattr(llm_delivery, "record_turn_event", _capture_events(events))
    monkeypatch.setattr(llm_delivery, "should_append_llm_session", lambda _task: False)
    monkeypatch.setattr(llm_delivery, "get_llm_config", lambda: LlmConfig(llm_reply_postprocess_enabled=False))

    @contextmanager
    def capture_wait(observer):
        nonlocal observer_count
        observer_count += 1
        observer(37)
        yield

    monkeypatch.setattr(send_queue, "capture_send_queue_wait", capture_wait, raising=False)

    async def fake_send(_bot, _group_id, text, **_kwargs):
        sent.append(str(text))
        return SimpleNamespace(message_id=len(sent), delivered=True)

    monkeypatch.setattr(
        "pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt",
        fake_send,
    )

    result = await llm_delivery.deliver_llm_callback_success(
        "request-first-bubble-wait",
        _task(),
        bot=SimpleNamespace(self_id="99"),
        group_id=42,
        bot_id=99,
        bot_id_str="99",
        text='{"reply_segments":["第一条","第二条","第三条"]}',
        parsed_agent_trace=None,
        history_summary=None,
        history_keep_messages=None,
        sleeper=lambda _delay: None,
    )

    delivery = next(event for event in events if event["stage"] == "delivery")
    assert result.status == "sent"
    assert sent == ["第一条", "第二条", "第三条"]
    assert observer_count == 1
    assert delivery["send_queue_wait_ms"] == 37
    assert all("request-first-bubble-wait" not in str(event) for event in events)
    assert all("第一条" not in str(event) for event in events)


@pytest.mark.asyncio
async def test_delivery_keeps_queue_wait_unknown_when_not_measured(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.core.platform.ingress import send_queue

    events: list[dict[str, object]] = []
    monkeypatch.setattr(llm_delivery, "record_turn_event", _capture_events(events))
    monkeypatch.setattr(llm_delivery, "should_append_llm_session", lambda _task: False)
    monkeypatch.setattr(llm_delivery, "get_llm_config", lambda: LlmConfig(llm_reply_postprocess_enabled=False))

    @contextmanager
    def capture_wait_without_observation(_observer):
        yield

    monkeypatch.setattr(
        send_queue,
        "capture_send_queue_wait",
        capture_wait_without_observation,
        raising=False,
    )

    async def failed_send(*_args, **_kwargs):
        return SimpleNamespace(message_id=None, delivered=False)

    monkeypatch.setattr(
        "pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt",
        failed_send,
    )

    result = await llm_delivery.deliver_llm_callback_success(
        "request-unmeasured-wait",
        _task(),
        bot=SimpleNamespace(self_id="99"),
        group_id=42,
        bot_id=99,
        bot_id_str="99",
        text="一条回复",
        parsed_agent_trace=None,
        history_summary=None,
        history_keep_messages=None,
    )

    delivery = next(event for event in events if event["stage"] == "delivery")
    assert result.status == "failed"
    assert "send_queue_wait_ms" not in delivery


@pytest.mark.asyncio
async def test_delivery_retains_queue_wait_when_first_send_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.core.platform.ingress import send_queue

    events: list[dict[str, object]] = []
    monkeypatch.setattr(llm_delivery, "record_turn_event", _capture_events(events))
    monkeypatch.setattr(llm_delivery, "should_append_llm_session", lambda _task: False)
    monkeypatch.setattr(llm_delivery, "get_llm_config", lambda: LlmConfig(llm_reply_postprocess_enabled=False))

    @contextmanager
    def capture_wait(observer):
        observer(19)
        yield

    monkeypatch.setattr(send_queue, "capture_send_queue_wait", capture_wait, raising=False)

    async def failed_send(*_args, **_kwargs):
        return SimpleNamespace(message_id=None, delivered=False)

    monkeypatch.setattr(
        "pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt",
        failed_send,
    )

    result = await llm_delivery.deliver_llm_callback_success(
        "request-failed-send-wait",
        _task(),
        bot=SimpleNamespace(self_id="99"),
        group_id=42,
        bot_id=99,
        bot_id_str="99",
        text="一条回复",
        parsed_agent_trace=None,
        history_summary=None,
        history_keep_messages=None,
    )

    delivery = next(event for event in events if event["stage"] == "delivery")
    assert result.status == "failed"
    assert delivery["delivery_status"] == "failed"
    assert delivery["send_queue_wait_ms"] == 19


@pytest.mark.asyncio
async def test_query_tool_empty_model_reply_stays_silent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[dict[str, object]] = []
    sent: list[str] = []
    monkeypatch.setattr(llm_delivery, "record_turn_event", _capture_events(events))
    monkeypatch.setattr(llm_delivery, "should_append_llm_session", lambda _task: False)
    monkeypatch.setattr(
        llm_delivery,
        "get_llm_config",
        lambda: LlmConfig(
            llm_reply_postprocess_enabled=False,
            llm_reply_trim_terminal_period_enabled=False,
        ),
    )

    async def fake_send(_bot, _group_id, text, **_kwargs):
        sent.append(str(text))
        return SimpleNamespace(message_id=1, delivered=True)

    monkeypatch.setattr(
        "pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt",
        fake_send,
    )
    task = {
        **_task(),
        "speak_trigger": "to_me",
        "agent_trace": {
            "successful_query_call_count": 1,
            "query_tool_hit_count": 1,
        },
    }

    result = await llm_delivery.deliver_llm_callback_success(
        "request-query-fallback",
        task,
        bot=SimpleNamespace(self_id="99"),
        group_id=42,
        bot_id=99,
        bot_id_str="99",
        text="PASS",
        parsed_agent_trace=task["agent_trace"],
        history_summary=None,
        history_keep_messages=None,
    )

    assert result.delivered is False
    assert result.status == "silent"
    assert sent == []


@pytest.mark.asyncio
async def test_direct_pass_reply_stays_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[str] = []
    monkeypatch.setattr(llm_delivery, "should_append_llm_session", lambda _task: False)
    monkeypatch.setattr(
        llm_delivery,
        "get_llm_config",
        lambda: LlmConfig(
            llm_reply_postprocess_enabled=False,
            llm_reply_trim_terminal_period_enabled=False,
        ),
    )

    async def fake_send(_bot, _group_id, text, **_kwargs):
        sent.append(str(text))
        return SimpleNamespace(message_id=1, delivered=True)

    monkeypatch.setattr(
        "pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt",
        fake_send,
    )

    result = await llm_delivery.deliver_llm_callback_success(
        "request-direct-pass-fallback",
        {**_task(), "speak_trigger": "to_me"},
        bot=SimpleNamespace(self_id="99"),
        group_id=42,
        bot_id=99,
        bot_id_str="99",
        text="PASS",
        parsed_agent_trace=None,
        history_summary=None,
        history_keep_messages=None,
    )

    assert result.delivered is False
    assert sent == []


@pytest.mark.asyncio
async def test_failed_callback_emits_fixed_output_failure_linkage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pallas.core.platform.ai_callback import runner

    events: list[dict[str, object]] = []
    monkeypatch.setattr(runner, "record_turn_event", _capture_events(events))
    monkeypatch.setattr(
        runner.TaskManager,
        "claim_task",
        lambda _task_id: None,
    )

    async def claim_task(_task_id: str):
        return {
            **_task(),
            "request_id": "request-callback-failed",
        }

    monkeypatch.setattr(runner.TaskManager, "claim_task", claim_task)
    monkeypatch.setattr(runner, "get_bot", lambda _bot_id: None)

    result = await runner.run_ai_callback(
        "request-callback-failed",
        status="failed",
        text="provider error: secret prompt",
    )

    assert result == {"message": "ok"}
    failure = next(event for event in events if event["stage"] == "output")
    assert failure["decision"] == "failed"
    assert failure["reason"] == "callback_failed"
    assert failure["request_id_hash"]
    assert "secret prompt" not in str(events)
    assert "text" not in failure

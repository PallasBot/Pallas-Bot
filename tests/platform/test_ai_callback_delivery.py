from __future__ import annotations

import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nonebot.adapters.onebot.v11 import Message

from pallas.core.platform.ai_callback import task_types
from pallas.core.platform.ai_callback.delivery import build_group_text_message
from pallas.product.llm import delivery as llm_delivery
from pallas.product.llm.config import LlmConfig


@pytest.fixture(autouse=True)
def allow_enabled_llm_delivery(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = LlmConfig(llm_chat_enabled=True)
    monkeypatch.setattr("pallas.product.llm.availability.get_llm_config", lambda: cfg)
    monkeypatch.setattr("pallas.product.llm.availability.is_llm_plugin_globally_disabled", lambda: False)
    monkeypatch.setattr("pallas.product.llm.availability.llm_plugin_disabled_for_scope", AsyncMock(return_value=False))


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ({"message_id": 12}, 12),
        (SimpleNamespace(message_id="13"), 13),
        ({"data": {"message_id": 14}}, 14),
        (SimpleNamespace(data=SimpleNamespace(message_id="15")), 15),
        ({"message_id": -12}, -12),
        (SimpleNamespace(message_id="-13"), -13),
        ({"data": {"message_id": "-14"}}, -14),
        ({"message_id": 0}, None),
        ({"message_id": "0"}, None),
        ({"message_id": True}, None),
        ({"message_id": 12.5}, None),
        ({"message_id": float("inf")}, None),
        ({"message_id": "bad"}, None),
        ({"message_id": None}, None),
        ("not-a-receipt", None),
    ],
)
def test_parse_delivery_message_id(value, expected) -> None:
    from pallas.core.platform.ai_callback.delivery import parse_delivery_message_id

    assert parse_delivery_message_id(value) == expected


def test_retired_repeater_callback_task_types_are_not_public() -> None:
    for name in (
        "REPEATER_FALLBACK_TASK_TYPE",
        "REPEATER_POLISH_TASK_TYPE",
        "REPEATER_POLISH_LITE_TASK_TYPE",
        "REPEATER_SELECT_TASK_TYPE",
        "REPEATER_LLM_TASK_TYPES",
    ):
        assert not hasattr(task_types, name)


def test_delivery_tracks_llm_chat_task_only() -> None:
    assert llm_delivery._TRACKED_LLM_TASKS == frozenset({"llm_chat"})


@pytest.mark.parametrize(
    ("segments", "message_id", "delivered", "expected"),
    [
        (["没救了"], 123, True, True),
        (["没救啦"], 123, True, False),
        (["没", "救了"], 123, True, False),
        (["没救了"], None, True, False),
        (["没救了"], 123, False, False),
    ],
)
def test_semantic_source_binding_uses_final_delivery_segments(segments, message_id, delivered, expected) -> None:
    task = {
        "semantic_style_direct_candidate": "没救了",
        "semantic_style_source_example_id": "direct",
        "semantic_source_ids": ["prompt"],
        "behavior_pattern_ids": ["unused"],
        "injection_snapshot": {"semantic_examples": [{"example_id": "prompt"}]},
    }
    assert not llm_delivery.semantic_source_matches_delivery(
        task, reply_segments=segments, bot_message_id=message_id, text_delivered=delivered
    )
    task["delivery_source"] = "semantic_direct"
    assert (
        llm_delivery.semantic_source_matches_delivery(
            task,
            reply_segments=segments,
            bot_message_id=message_id,
            text_delivered=delivered,
        )
        is expected
    )
    feedback = llm_delivery.delivery_feedback_task(task, semantic_source_bound=expected)
    assert feedback["semantic_source_ids"] == (["direct"] if expected else [])
    assert not feedback.get("behavior_pattern_ids") and not feedback.get("injection_snapshot")
    assert task["semantic_source_ids"] == ["prompt"]


def test_build_group_text_message_keeps_plain_text_plain() -> None:
    message = build_group_text_message("收到")

    assert message == "收到"


def test_build_group_text_message_can_quote_or_mention_a_member() -> None:
    quoted = build_group_text_message("收到", reply_to_message_id=123)
    mentioned = build_group_text_message("收到", at_user_id=456)

    assert isinstance(quoted, Message)
    assert quoted[0].type == "reply"
    assert quoted[0].data["id"] == "123"
    assert mentioned[0].type == "at"
    assert mentioned[0].data["qq"] == "456"


@pytest.mark.asyncio
@pytest.mark.parametrize("reply_message_id", [88, -88], ids=["positive", "negative"])
async def test_llm_callback_delivers_json_reply_segments_in_order_with_first_decoration(
    monkeypatch,
    reply_message_id: int,
) -> None:
    sent: list[tuple[str, dict]] = []
    delays: list[float] = []

    async def fake_send_with_receipt(_bot, _group_id, text, **_kwargs):
        sent.append((text, _kwargs))
        return SimpleNamespace(message_id=len(sent), delivered=True)

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)

    monkeypatch.setattr(llm_delivery, "send_group_message_with_receipt", fake_send_with_receipt, raising=False)
    monkeypatch.setattr(
        "pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt",
        fake_send_with_receipt,
    )
    monkeypatch.setattr(llm_delivery, "should_append_llm_session", lambda _task: False)
    monkeypatch.setattr(llm_delivery, "get_llm_config", lambda: LlmConfig(llm_reply_postprocess_enabled=False))

    reply_text, delivered, _ = await llm_delivery.deliver_llm_callback_success(
        "task-json-segments",
        {
            "task_type": "llm_chat",
            "bot_id": 99,
            "group_id": 42,
            "user_id": 7,
            "reply_delivery_style": "QUOTE",
            "reply_to_message_id": reply_message_id,
            "reply_candidate_ids": [reply_message_id - 1, reply_message_id],
        },
        bot=SimpleNamespace(self_id="99"),
        group_id=42,
        bot_id=99,
        bot_id_str="99",
        text='{"reply_segments":["先这样吧","回头再说"]}',
        parsed_agent_trace=None,
        history_summary=None,
        history_keep_messages=None,
        sleeper=fake_sleep,
    )

    assert reply_text == "先这样吧\n回头再说"
    assert delivered is True
    assert sent == [
        ("先这样吧", {"reply_to_message_id": reply_message_id, "at_user_id": None}),
        ("回头再说", {"reply_to_message_id": None, "at_user_id": None}),
    ]
    assert delays
    assert all(0.5 <= d <= 3.5 for d in delays)


@pytest.mark.asyncio
async def test_llm_callback_records_semantic_exposure_off_event_loop(monkeypatch) -> None:
    from pallas.product.llm import semantic_style_experiment as experiment

    loop_thread = threading.get_ident()
    record_threads: list[int] = []

    async def fake_send_with_receipt(_bot, _group_id, _text, **_kwargs):
        return SimpleNamespace(message_id=1, delivered=True)

    monkeypatch.setattr(
        "pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt",
        fake_send_with_receipt,
    )
    monkeypatch.setattr(
        experiment,
        "record_semantic_exposure",
        lambda **_kwargs: record_threads.append(threading.get_ident()),
    )
    monkeypatch.setattr(llm_delivery, "should_append_llm_session", lambda _task: False)
    monkeypatch.setattr(llm_delivery, "get_llm_config", lambda: LlmConfig(llm_reply_postprocess_enabled=False))

    await llm_delivery.deliver_llm_callback_success(
        "task-semantic-exposure",
        {
            "task_type": "llm_chat",
            "bot_id": 99,
            "group_id": 42,
            "user_id": 7,
            "semantic_bucket": 1,
        },
        bot=SimpleNamespace(self_id="99"),
        group_id=42,
        bot_id=99,
        bot_id_str="99",
        text="收到",
        parsed_agent_trace=None,
        history_summary=None,
        history_keep_messages=None,
        sleeper=lambda _delay: None,
    )

    assert record_threads
    assert record_threads[0] != loop_thread


@pytest.mark.asyncio
async def test_llm_callback_quote_target_absent_from_candidates_degrades_to_plain(monkeypatch) -> None:
    sent: list[tuple[str, dict]] = []

    async def fake_send_with_receipt(_bot, _group_id, text, **_kwargs):
        sent.append((text, _kwargs))
        return SimpleNamespace(message_id=len(sent), delivered=True)

    monkeypatch.setattr(
        "pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt",
        fake_send_with_receipt,
    )
    monkeypatch.setattr(llm_delivery, "should_append_llm_session", lambda _task: False)
    monkeypatch.setattr(llm_delivery, "get_llm_config", lambda: LlmConfig(llm_reply_postprocess_enabled=False))

    _reply_text, delivered, _ = await llm_delivery.deliver_llm_callback_success(
        "task-quote-missing",
        {
            "task_type": "llm_chat",
            "bot_id": 99,
            "group_id": 42,
            "user_id": 7,
            "reply_delivery_style": "QUOTE",
            "reply_to_message_id": 999,
            "reply_candidate_ids": [87, 88],
        },
        bot=SimpleNamespace(self_id="99"),
        group_id=42,
        bot_id=99,
        bot_id_str="99",
        text="先这样吧",
        parsed_agent_trace=None,
        history_summary=None,
        history_keep_messages=None,
        sleeper=lambda _delay: None,
    )

    assert delivered is True
    assert sent == [("先这样吧", {"reply_to_message_id": None, "at_user_id": None})]


@pytest.mark.asyncio
async def test_llm_callback_stops_after_a_failed_bubble(monkeypatch) -> None:
    sent: list[str] = []

    async def fake_send_with_receipt(_bot, _group_id, text, **_kwargs):
        sent.append(text)
        return SimpleNamespace(message_id=len(sent), delivered=len(sent) != 2)

    monkeypatch.setattr(
        "pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt",
        fake_send_with_receipt,
    )
    monkeypatch.setattr(llm_delivery, "should_append_llm_session", lambda _task: False)

    async def fake_sleep(_delay: float) -> None:
        return None

    _reply_text, delivered, _ = await llm_delivery.deliver_llm_callback_success(
        "task-bubble-failure",
        {"task_type": "llm_chat", "bot_id": 99, "group_id": 42, "user_id": 7},
        bot=SimpleNamespace(self_id="99"),
        group_id=42,
        bot_id=99,
        bot_id_str="99",
        text='{"reply_segments":["第一条","第二条","第三条"]}',
        parsed_agent_trace=None,
        history_summary=None,
        history_keep_messages=None,
        sleeper=fake_sleep,
    )

    assert delivered is False
    assert sent == ["第一条", "第二条"]


@pytest.mark.asyncio
async def test_non_chat_callback_keeps_json_text_literal(monkeypatch) -> None:
    sent: list[str] = []

    async def fake_send_with_receipt(_bot, _group_id, text, **_kwargs):
        sent.append(text)
        return SimpleNamespace(message_id=1, delivered=True)

    monkeypatch.setattr(
        "pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt",
        fake_send_with_receipt,
    )
    monkeypatch.setattr(llm_delivery, "should_append_llm_session", lambda _task: False)
    monkeypatch.setattr(llm_delivery, "get_llm_config", lambda: LlmConfig(llm_reply_postprocess_enabled=False))

    raw = '{"asset":"{keep this literal}"}'
    reply_text, delivered, _ = await llm_delivery.deliver_llm_callback_success(
        "task-draw-json",
        {"task_type": "draw_image", "bot_id": 99, "group_id": 42, "user_id": 7},
        bot=SimpleNamespace(self_id="99"),
        group_id=42,
        bot_id=99,
        bot_id_str="99",
        text=raw,
        parsed_agent_trace=None,
        history_summary=None,
        history_keep_messages=None,
    )

    assert reply_text == raw
    assert delivered is True
    assert sent == [raw]


@pytest.mark.asyncio
async def test_direct_candidate_bypasses_structured_parser(monkeypatch) -> None:
    sent: list[str] = []

    async def fake_send_with_receipt(_bot, _group_id, text, **_kwargs):
        sent.append(text)
        return SimpleNamespace(message_id=1, delivered=True)

    def parser_must_not_run(_raw: str):
        raise AssertionError("direct candidate must bypass structured parser")

    monkeypatch.setattr(
        "pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt",
        fake_send_with_receipt,
    )
    monkeypatch.setattr("pallas.product.llm.structured_reply.parse_structured_reply", parser_must_not_run)
    monkeypatch.setattr(llm_delivery, "should_append_llm_session", lambda _task: False)
    monkeypatch.setattr(llm_delivery, "get_llm_config", lambda: LlmConfig(llm_reply_postprocess_enabled=False))

    reply_text, delivered, _ = await llm_delivery.deliver_llm_callback_success(
        "task-direct",
        {
            "task_type": "llm_chat",
            "bot_id": 99,
            "group_id": 42,
            "user_id": 7,
            "semantic_style_direct_candidate": "第一句。\n第二句。",
        },
        bot=SimpleNamespace(self_id="99"),
        group_id=42,
        bot_id=99,
        bot_id_str="99",
        text="第一句。\n第二句。",
        parsed_agent_trace=None,
        history_summary=None,
        history_keep_messages=None,
    )

    assert reply_text == "第一句。\n第二句。"
    assert delivered is True
    assert sent == ["第一句。\n第二句。"]


def test_llm_quote_delivery_uses_validated_candidate_id() -> None:
    task = {
        "task_type": "llm_chat",
        "reply_delivery_style": "QUOTE",
        "reply_to_message_id": 88,
        "reply_candidate_ids": [87, 88],
    }

    assert llm_delivery.resolve_llm_reply_delivery(
        task,
        group_id=123,
        mention_cooldown_sec=900,
    ) == (88, None)
    assert llm_delivery.resolve_llm_reply_delivery(
        {**task, "reply_to_message_id": 999},
        group_id=123,
        mention_cooldown_sec=900,
    ) == (None, None)
    assert llm_delivery.resolve_llm_reply_delivery(
        {**task, "reply_candidate_ids": [87]},
        group_id=123,
        mention_cooldown_sec=900,
    ) == (None, None)
    assert llm_delivery.resolve_llm_reply_delivery(
        {**task, "reply_anchor_ids": [87]}, group_id=123, mention_cooldown_sec=900
    ) == (None, None)


def test_llm_quote_delivery_accepts_negative_candidate_id_but_not_zero_or_boolean() -> None:
    task = {
        "task_type": "llm_chat",
        "reply_delivery_style": "QUOTE",
        "reply_to_message_id": -88,
        "reply_candidate_ids": [-87, -88],
    }

    assert llm_delivery.resolve_llm_reply_delivery(
        task,
        group_id=123,
        mention_cooldown_sec=900,
    ) == (-88, None)
    assert llm_delivery.resolve_llm_reply_delivery(
        {**task, "reply_to_message_id": -999},
        group_id=123,
        mention_cooldown_sec=900,
    ) == (None, None)
    assert llm_delivery.resolve_llm_reply_delivery(
        {**task, "reply_to_message_id": 0, "reply_candidate_ids": [0]},
        group_id=123,
        mention_cooldown_sec=900,
    ) == (None, None)
    assert llm_delivery.resolve_llm_reply_delivery(
        {**task, "reply_to_message_id": True, "reply_candidate_ids": [True]},
        group_id=123,
        mention_cooldown_sec=900,
    ) == (None, None)


def test_llm_quote_delivery_degrades_oversized_message_id_strings() -> None:
    oversized_id = "9" * 5000

    assert llm_delivery.resolve_llm_reply_delivery(
        {
            "task_type": "llm_chat",
            "reply_delivery_style": "QUOTE",
            "reply_to_message_id": oversized_id,
            "reply_candidate_ids": [oversized_id],
        },
        group_id=123,
        mention_cooldown_sec=900,
    ) == (None, None)


def test_llm_mention_delivery_requires_multi_party_and_respects_group_cooldown(monkeypatch) -> None:
    monkeypatch.setattr(llm_delivery, "_MENTION_LAST_SENT_AT", {})
    task = {
        "task_type": "llm_chat",
        "reply_delivery_style": "MENTION",
        "has_multi_party_overlap": True,
        "user_id": 456,
    }

    assert llm_delivery.resolve_llm_reply_delivery(
        task,
        group_id=123,
        mention_cooldown_sec=900,
        now=1000,
    ) == (None, 456)
    llm_delivery.note_llm_reply_mention_sent(123, now=1000)
    assert llm_delivery.resolve_llm_reply_delivery(
        task,
        group_id=123,
        mention_cooldown_sec=900,
        now=1001,
    ) == (None, None)
    assert llm_delivery.resolve_llm_reply_delivery(
        {**task, "has_multi_party_overlap": False},
        group_id=123,
        mention_cooldown_sec=900,
        now=2000,
    ) == (None, None)


def test_extract_sticker_marker_and_intent_mapping() -> None:
    assert llm_delivery.extract_sticker_marker("哈哈\n[表情：得意]") == ("哈哈", "得意")
    assert llm_delivery.extract_sticker_marker("早呀[表情:开心]") == ("早呀", "开心")
    assert llm_delivery.extract_sticker_marker("没有标记") == ("没有标记", "")
    assert llm_delivery.extract_sticker_marker("[表情：无奈]") == ("", "无奈")

    assert "emotion:得意" in llm_delivery.marker_to_sticker_tokens("得意")
    assert "action:拥抱" in llm_delivery.marker_to_sticker_tokens("拥抱")
    assert llm_delivery.marker_to_sticker_tokens("随便发一个").startswith("usage:")
    assert llm_delivery.marker_to_sticker_tokens("") == "usage:"


@pytest.mark.asyncio
async def test_llm_callback_sticker_marker_is_stripped_and_triggers_followup(monkeypatch) -> None:
    import asyncio

    sent: list[tuple[str, dict]] = []

    async def fake_send_with_receipt(_bot, _group_id, text, **_kwargs):
        sent.append((text, _kwargs))
        return SimpleNamespace(message_id=len(sent), delivered=True)

    async def fake_sleep(delay: float) -> None:
        del delay

    followup = AsyncMock(return_value=True)
    monkeypatch.setattr(llm_delivery, "send_group_message_with_receipt", fake_send_with_receipt, raising=False)
    monkeypatch.setattr(
        "pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt", fake_send_with_receipt
    )
    monkeypatch.setattr(llm_delivery, "should_append_llm_session", lambda _task: False)
    monkeypatch.setattr("pallas.product.llm.sticker_followup.should_schedule_outgoing_sticker", lambda *_a, **_k: True)
    monkeypatch.setattr(llm_delivery, "send_repeater_emotion_image", followup)
    reply_text, delivered, _ = await llm_delivery.deliver_llm_callback_success(
        "task-sticker-marker",
        {"task_type": "llm_chat", "bot_id": 99, "group_id": 42, "user_id": 7},
        bot=SimpleNamespace(self_id="99"),
        group_id=42,
        bot_id=99,
        bot_id_str="99",
        text="早呀\n[表情：得意]",
        parsed_agent_trace=None,
        history_summary=None,
        history_keep_messages=None,
        sleeper=fake_sleep,
    )

    assert reply_text == "早呀"
    assert delivered is True
    assert sent == [("早呀", {"reply_to_message_id": None, "at_user_id": None})]
    await asyncio.sleep(0)
    followup.assert_awaited_once()
    assert "emotion:得意" in followup.await_args.args[4]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "deliveries", "expected_window"),
    [
        ("你选番茄锅还是麻辣锅？", (True,), True),
        ('{"reply_segments":["第一句","第二句"]}', (True, False), True),
        ("我是说一句", (False,), False),
        ("PASS", (True,), False),
    ],
)
async def test_llm_callback_confirms_followup_only_after_visible_delivery(
    monkeypatch,
    text: str,
    deliveries: tuple[bool, ...],
    expected_window: bool,
) -> None:
    from pallas.product.llm.followup_window import (
        clear_followup_window_state,
        in_followup_window,
        note_hard_speak_trigger,
    )
    from pallas.product.llm.group_activity import clear_group_activity_for_tests

    clear_followup_window_state()
    clear_group_activity_for_tests()
    token = note_hard_speak_trigger(99, 42, 7, window_seconds=45, max_total_seconds=180)
    asked = []
    monkeypatch.setattr(
        "pallas.product.llm.memory.followup_guard.mark_followup_memory_asked",
        lambda *_args: asked.append(True),
    )
    sent: list[str] = []

    async def fake_send_with_receipt(_bot, _group_id, reply, **_kwargs):
        index = len(sent)
        sent.append(str(reply))
        delivered = deliveries[min(index, len(deliveries) - 1)]
        return SimpleNamespace(message_id=index + 1 if delivered else None, delivered=delivered)

    cfg = LlmConfig(
        llm_chat_enabled=True,
        llm_reply_postprocess_enabled=False,
        llm_speak_followup_window_sec=45,
        llm_speak_followup_max_total_sec=180,
    )
    monkeypatch.setattr(llm_delivery, "get_llm_config", lambda: cfg)
    monkeypatch.setattr(
        "pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt",
        fake_send_with_receipt,
    )
    monkeypatch.setattr(llm_delivery, "should_append_llm_session", lambda _task: False)

    await llm_delivery.deliver_llm_callback_success(
        f"task-followup-{expected_window}",
        {
            "task_type": "llm_chat",
            "bot_id": 99,
            "group_id": 42,
            "user_id": 7,
            "message_id": 50,
            "is_to_me": True,
            "speak_trigger": "to_me",
            "followup_token": token,
            "followup_content": "我准备去吃番茄锅",
            "followup_memory_entry_ids": ["42"],
        },
        bot=SimpleNamespace(self_id="99"),
        group_id=42,
        bot_id=99,
        bot_id_str="99",
        text=text,
        parsed_agent_trace=None,
        history_summary=None,
        history_keep_messages=None,
        sleeper=lambda _delay: None,
    )

    assert bool(asked) == ("番茄锅" in text and expected_window)
    assert (
        in_followup_window(
            99,
            42,
            7,
            window_seconds=45,
            max_total_seconds=180,
        )
        is expected_window
    )
    if expected_window and '"第二句"' in text:
        from pallas.product.llm.followup_window import is_followup_continuation

        assert not is_followup_continuation(99, 42, 7, "第二句", window_seconds=45, max_total_seconds=180)
        assert is_followup_continuation(99, 42, 7, "第一句", window_seconds=45, max_total_seconds=180)


@pytest.mark.asyncio
async def test_llm_callback_abandons_ambient_reply_after_newer_stop_request(monkeypatch) -> None:
    from pallas.product.llm.group_activity import (
        clear_group_activity_for_tests,
        observe_human_message,
    )

    clear_group_activity_for_tests()
    observe_human_message(44, 10, message_id=80)
    observe_human_message(44, 11, message_id=81, stop_request=True)
    calls: list[str] = []

    async def fake_send_with_receipt(_bot, _group_id, reply, **_kwargs):
        calls.append(str(reply))
        return SimpleNamespace(message_id=1, delivered=True)

    cfg = LlmConfig(llm_chat_enabled=True, llm_reply_postprocess_enabled=False)
    monkeypatch.setattr(llm_delivery, "get_llm_config", lambda: cfg)
    monkeypatch.setattr(
        "pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt",
        fake_send_with_receipt,
    )
    monkeypatch.setattr(llm_delivery, "should_append_llm_session", lambda _task: False)

    result = await llm_delivery.deliver_llm_callback_success(
        "task-ambient-cancelled",
        {
            "task_type": "llm_chat",
            "bot_id": 99,
            "group_id": 44,
            "user_id": 10,
            "message_id": 80,
            "is_to_me": False,
            "speak_trigger": "ambient",
        },
        bot=SimpleNamespace(self_id="99"),
        group_id=44,
        bot_id=99,
        bot_id_str="99",
        text="我也觉得",
        parsed_agent_trace=None,
        history_summary=None,
        history_keep_messages=None,
        sleeper=lambda _delay: None,
    )

    assert not calls
    assert result.status == "silent"

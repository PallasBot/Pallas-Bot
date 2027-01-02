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


def test_build_group_text_message_keeps_plain_text_plain() -> None:
    message = build_group_text_message("收到")

    assert message == "收到"


def test_build_group_text_message_can_quote_or_mention_a_member() -> None:
    assert [segment.type for segment in build_group_text_message("[CQ:at,qq=all]")] == ["text"]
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
    from pallas.product.llm import reply_target_candidates

    monkeypatch.setattr(reply_target_candidates, "_LAST_QUOTE_AT", {})
    monkeypatch.setattr(reply_target_candidates.random, "random", lambda: 0.0)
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


def test_llm_quote_delivery_requires_valid_candidate_and_anchor() -> None:
    task = {"reply_candidate_ids": [87, 88, -88]}
    for target in (88, -88):
        assert llm_delivery.validated_quote_id(task, target) == target
        assert llm_delivery.validated_quote_id(task | {"reply_anchor_ids": [87]}, target) is None
    for target in (999, -999, 0, True, "9" * 5000):
        assert llm_delivery.validated_quote_id(task, target) is None
    for target in (0, True, "9" * 5000):
        assert llm_delivery.validated_quote_id({"reply_candidate_ids": [target]}, target) is None


@pytest.mark.asyncio
async def test_overlap_prefers_quote_and_limits_fallback_at(outbound):
    _, cfg, send = outbound
    task = dict(is_to_me=True, message_id=88, reply_candidate_ids=[88], has_multi_party_overlap=True)
    (first,) = await send("好呀", **task)
    assert [seg.type for seg in first] == ["reply", "text"]
    task["reply_candidate_ids"] = []
    (fallback,) = await send("好呀", **task)
    assert fallback[0].type == "at" and fallback[0].data["qq"] == "7"
    assert await send("好呀", **task) == ["好呀"]
    cfg.llm_reply_mention_cooldown_sec = 0
    assert await send("好呀", **(task | {"has_multi_party_overlap": False, "reply_delivery_style": "MENTION"})) == [
        "好呀"
    ]


@pytest.fixture
def outbound(monkeypatch):
    from pallas.product.llm import reply_target_candidates

    monkeypatch.setattr(llm_delivery, "_MENTION_LAST_SENT_AT", {})
    monkeypatch.setattr(reply_target_candidates, "_LAST_QUOTE_AT", {})
    monkeypatch.setattr(reply_target_candidates.random, "random", lambda: 0.0)
    monkeypatch.setattr(llm_delivery, "should_append_llm_session", lambda _: False)
    monkeypatch.setattr(llm_delivery, "bubble_delay_seconds", lambda _: 0)
    cfg = LlmConfig(llm_reply_postprocess_enabled=False)
    monkeypatch.setattr(llm_delivery, "get_llm_config", lambda: cfg)
    bot = SimpleNamespace(self_id="99", call_api=AsyncMock(return_value={"message_id": 11}))

    async def send(text, **fields):
        task = dict(task_type="llm_chat", bot_id=99, group_id=42, user_id=7) | fields
        bot.call_api.reset_mock()
        await llm_delivery.deliver_llm_callback_success(
            "turn",
            task,
            bot=bot,
            group_id=42,
            bot_id=99,
            bot_id_str="99",
            text=text,
            parsed_agent_trace=None,
            history_summary=None,
            history_keep_messages=None,
        )
        return [call.kwargs["message"] for call in bot.call_api.await_args_list]

    return bot, cfg, send


@pytest.mark.asyncio
async def test_scheduled_notifications_mention_owner_once_per_task(monkeypatch, outbound):
    from pallas.product.llm.orchestration import scheduler

    bot, cfg, _ = outbound
    monkeypatch.setattr(scheduler, "get_bot", lambda _: bot)
    monkeypatch.setattr(
        scheduler, "generate_wake_reply", AsyncMock(return_value='{"reply_segments":["该喝水了","别忘了"]}')
    )
    llm_delivery.note_llm_reply_mention_sent(42)
    for uid, name in enumerate(("task.wait", "task.schedule", "reminder", "background_result", "followup"), 7):
        task = SimpleNamespace(name=name, bot_id=99, group_id=42, user_id=uid, task_id=name)
        assert await scheduler.deliver_wake(task) is None
        first, second = [call.kwargs["message"] for call in bot.call_api.await_args_list]
        assert isinstance(first, Message) and first[0].type == "at" and first[0].data["qq"] == str(uid)
        assert second == "别忘了"
        bot.call_api.reset_mock()
    cfg.llm_reminder_mention_enabled = False
    task.name = "reminder"
    assert await scheduler.deliver_wake(task) is None
    assert bot.call_api.await_args_list[0].kwargs["message"] == "该喝水了"
    bot.call_api.reset_mock()
    task.group_id = 0
    cfg.llm_reminder_mention_enabled = True
    scheduler.generate_wake_reply.return_value = "该喝水了"
    monkeypatch.setattr(llm_delivery, "append_llm_message", AsyncMock())
    assert await scheduler.deliver_wake(task) is None
    bot.call_api.assert_awaited_once_with("send_private_msg", user_id=task.user_id, message="该喝水了")


@pytest.mark.asyncio
async def test_chat_quotes_current_message_after_interruption_and_only_cools_on_success(monkeypatch, outbound):
    from pallas.product.llm import group_activity, reply_target_candidates

    bot, cfg, send = outbound
    group_activity.clear_group_activity_for_tests()
    group_activity.observe_human_message(42, 7, message_id=-22)
    monkeypatch.setattr(reply_target_candidates.random, "random", lambda: 0.28)
    task = dict(message_id=-22, reply_candidate_ids=[-22], reply_anchor_ids=[-22], is_to_me=True)
    assert await send("好的", **task) == ["好的"]
    group_activity.observe_human_message(42, 8, message_id=24)
    from pallas.core.platform.ai_callback.delivery import NetworkError

    bot.call_api.side_effect = NetworkError("failed")
    await send("好的", **task)
    bot.call_api.side_effect = None
    (first,) = await send("好的", **task)
    assert isinstance(first, Message) and first[0].type == "reply" and first[0].data["id"] == "-22"
    assert await send("好的", **task) == ["好的"]
    cfg.llm_reply_quote_frequency = "never"
    cfg.llm_reply_quote_cooldown_sec = 0
    assert await send("好的", **task) == ["好的"]
    group_activity.clear_group_activity_for_tests()


@pytest.mark.asyncio
async def test_social_mentions_are_native_scoped_and_deduplicated(outbound):
    from pallas.product.llm.tools import social

    _, cfg, send = outbound
    social.clear_social_mention_state()
    key = social.grant_mention(99, 42, "turn", "member", 8)
    token = f"[[@{key}]]"
    first, second = await send(
        f'{{"reply_segments":["{token}你好","{token}再见"]}}',
        reply_delivery_style="QUOTE",
        reply_to_message_id=22,
        reply_candidate_ids=[22],
    )
    assert [seg.type for seg in first] == ["reply", "at", "text"]
    assert first[1].data["qq"] == "8" and second == "再见"
    assert await send(token + "你好") == ["你好"]
    social.clear_social_mention_state()
    assert await send(token + "你好") == ["你好"]
    cfg.llm_reply_mention_cooldown_sec = 0
    (mine,) = await send("收到", is_to_me=True, user_text="艾特我一下")
    assert mine[0].type == "at" and mine[0].data["qq"] == "7"
    quoted = dict(
        is_to_me=True,
        user_text="帮我艾特一下被引用的人",
        quoted_message_id=-21,
        quoted_sender_id=12,
        reply_candidate_ids=[-21],
        reply_anchor_ids=[-21],
    )
    (other,) = await send("收到", **quoted)
    assert other[0].type == "at" and other[0].data["qq"] == "12"
    assert await send("收到", **(quoted | {"reply_anchor_ids": [23]})) == ["收到"]
    cfg.llm_reply_mention_enabled = False
    assert await send("收到", is_to_me=True, user_text="艾特我一下") == ["收到"]


@pytest.mark.asyncio
async def test_mention_boundaries_and_delivery_signals(outbound, monkeypatch):
    from pallas.product.llm.tools import social

    _, cfg, send = outbound
    events = []
    monkeypatch.setattr(llm_delivery, "record_turn_event", lambda **event: events.append(event))
    social.clear_social_mention_state()
    key = social.grant_mention(99, 43, "turn", "member", 8)
    token = f"[[@{key}]]"
    assert await send(token + "你好") == ["你好"]
    assert "mention_invalid" in events[-1]["signals"]
    social.grant_mention(99, 42, "turn", "member", 8, ttl_sec=1)
    assert await send(token + "你好", request_id="other") == ["你好"]
    with monkeypatch.context() as clock:
        later = social.time.time() + 2
        clock.setattr(social.time, "time", lambda: later)
        assert await send(token + "你好") == ["你好"]
    for owner in (0, -7, True, "all", 99):
        assert await send(token + "你好", notification_kind="reminder", user_id=owner) == ["你好"]
    assert await send("收到", is_to_me=True, user_text="别艾特我") == ["收到"]
    cfg.llm_reply_mention_enabled = False
    (first,) = await send(token + "你好", notification_kind="reminder")
    assert first[0].data["qq"] == "7"
    assert events[-1]["signals"] == ("mention_reminder", "at", "first_sent")
    assert events[-1]["text"] == "你好"


@pytest.mark.asyncio
async def test_ambiguous_member_lookup_does_not_grant_mentions(monkeypatch):
    from pallas.product.llm.tools import social

    social.clear_social_mention_state()
    rows = [{"user_id": uid, "card": "小明"} for uid in (7, 8)]
    monkeypatch.setattr(social, "_bot_for", AsyncMock(return_value=object()))
    monkeypatch.setattr(social, "cached_group_member_rows", AsyncMock(return_value=rows))
    monkeypatch.setattr(social, "_member_display_name", AsyncMock(return_value="小明"))
    context = SimpleNamespace(bot_id=99, group_id=42, request_id="lookup")
    result = await social.handle_member_find({"query": "小明"}, context)
    assert result["result"]["matches"] == []
    assert social.resolve_mention_qq(99, 42, "lookup", "member_0") is None


@pytest.mark.asyncio
async def test_overlapping_replies_reserve_quote_and_mention_until_receipt(outbound):
    import asyncio

    bot, _, send = outbound
    entered, release = asyncio.Event(), asyncio.Event()
    sent = []

    async def capture(method, **kwargs):
        sent.append(kwargs["message"])
        if len(sent) == 1:
            entered.set()
            await release.wait()
        return {"message_id": 11}

    bot.call_api.side_effect = capture
    task = dict(message_id=22, reply_candidate_ids=[22], is_to_me=True, user_text="艾特我一下")
    first = asyncio.create_task(send("好的", **task))
    await asyncio.wait_for(entered.wait(), timeout=2)
    try:
        await send("收到", **task)
    finally:
        release.set()
        await first
    assert [seg.type for seg in sent[0]] == ["reply", "at", "text"]
    assert sent[1] == "收到"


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


@pytest.mark.asyncio
async def test_multi_social_mentions_validate_all_cap_three_and_preserve_reliability(outbound, monkeypatch) -> None:
    from nonebot.adapters.onebot.v11.exception import ActionFailed, NetworkError

    from pallas.product.llm.tools import social

    bot, cfg, send = outbound
    cfg.llm_reply_mention_cooldown_sec = 0
    cfg.llm_reply_quote_cooldown_sec = 0
    events: list[dict] = []
    monkeypatch.setattr(llm_delivery, "record_turn_event", lambda **event: events.append(event))
    social.clear_social_mention_state()

    k1 = social.grant_mention(99, 42, "turn", "member", 101)
    k2 = social.grant_mention(99, 42, "turn", "member", 102)
    k3 = social.grant_mention(99, 42, "turn", "master", 103)
    k_dup = social.grant_mention(99, 42, "turn", "member", 101)
    k4 = social.grant_mention(99, 42, "turn", "member", 104)

    # 3 位已授权 + 重复 QQ 去重 -> 仅首泡发送 3 个原生 at，顺序保留
    first, second = await send(
        f'{{"reply_segments":["[[@{k1}]] [[@{k2}]] [[@{k_dup}]] [[@{k3}]] 开饭了","第二泡"]}}',
        reply_delivery_style="QUOTE",
        reply_to_message_id=22,
        reply_candidate_ids=[22],
    )
    assert [seg.type for seg in first] == ["reply", "at", "at", "at", "text"]
    assert [seg.data["qq"] for seg in first if seg.type == "at"] == ["101", "102", "103"]
    assert second == "第二泡"

    # 超过 3 人 -> 整组 fail-closed，不擅自截断也不回退 overlap
    assert await send(
        f"[[@{k1}]] [[@{k2}]] [[@{k3}]] [[@{k4}]] 全员集合",
        has_multi_party_overlap=True,
        reply_delivery_style="MENTION",
    ) == ["全员集合"]
    assert "mention_invalid" in events[-1]["signals"]

    # 混入未授权 key -> 整组 fail-closed（即使非法 key 所在气泡被 output_filter 过滤掉）
    assert await send(f"[[@{k1}]] [[@member_99]] 集合") == ["集合"]
    assert "mention_invalid" in events[-1]["signals"]
    with monkeypatch.context() as scoped:
        from pallas.product.llm.models import StructuredChatReply

        scoped.setattr(
            "pallas.product.llm.output_filter.resolve_output_filtered_chat_reply",
            lambda _task, reply: StructuredChatReply(reply_segments=tuple(reply.reply_segments[:1])),
        )
        assert await send(f'{{"reply_segments":["[[@{k1}]] 集合","[[@member_99]] 被过滤气泡"]}}') == ["集合"]
    assert "mention_invalid" in events[-1]["signals"]

    # 单/多人 @ 路径全气泡拦截正文中的 QQ 标签与目标裸 QQ 泄露，原生 at 仍保留
    k_real = social.grant_mention(99, 42, "turn", "member", 55667788)
    first_clean, second_clean = await send(
        f'{{"reply_segments":["[[@{k_real}]] 联系QQ号123456789，开饭了","他的号是55667788，快点"]}}'
    )
    assert [seg.type for seg in first_clean] == ["at", "text"]
    assert "123456789" not in str(first_clean[-1])
    assert "55667788" not in str(second_clean)
    direct_blocked = await llm_delivery.send_multi_mention_group_message(
        bot, 42, "QQ号: 987654321", reply_to_message_id=None, at_user_ids=(101, 102)
    )
    assert direct_blocked.blocked is True and direct_blocked.delivered is False

    # 通知优先级高于多 key social
    (notified,) = await send(f"[[@{k1}]] [[@{k2}]] 提醒", notification_kind="reminder")
    assert [seg.type for seg in notified] == ["at", "text"]
    assert notified[0].data["qq"] == "7"

    # 多人路径：引用失效降级一次保留全部 at；网络异常不重试并释放并发锁
    bot.call_api.side_effect = [ActionFailed(wording="引用消息不存在"), {"message_id": 88}]
    fallback_msgs = await send(
        f"[[@{k1}]] [[@{k2}]] 晚点见",
        reply_delivery_style="QUOTE",
        reply_to_message_id=22,
        reply_candidate_ids=[22],
    )
    assert [seg.type for seg in fallback_msgs[-1]] == ["at", "at", "text"]
    assert "quote_fallback" in events[-1]["signals"]

    bot.call_api.side_effect = NetworkError("down")
    await send(f"[[@{k1}]] [[@{k2}]] 断网")
    assert 42 not in llm_delivery._MENTIONING
    bot.call_api.side_effect = None
    social.clear_social_mention_state()


@pytest.mark.asyncio
async def test_addressed_reply_pre_delivery_drift_cancels_conservatively_and_blocks_sticker(monkeypatch) -> None:
    from pallas.product.llm import sticker_library
    from pallas.product.llm.group_activity import clear_group_activity_for_tests, observe_human_message
    from pallas.product.llm.sticker_pending import queue_pending_sticker

    real_send_library_sticker = sticker_library.send_library_sticker_image

    clear_group_activity_for_tests()
    observe_human_message(45, 10, message_id=90, text="帮我查一下报错")
    observe_human_message(45, 10, message_id=91, text="我自己解决了，不用了")
    queue_pending_sticker("task-addressed-cancel", bot_id=99, group_id=45, user_id=10, content_hash="h1")

    sent: list[str] = []
    sticker_sent: list[str] = []

    async def fake_send(_bot, _group_id, reply, **_kwargs):
        sent.append(str(reply))
        return SimpleNamespace(message_id=1, delivered=True)

    async def fake_sticker(*_args, **_kwargs):
        sticker_sent.append("sent")
        return True

    cfg = LlmConfig(llm_chat_enabled=True, llm_reply_postprocess_enabled=False, llm_chat_sticker_enabled=True)
    monkeypatch.setattr(llm_delivery, "get_llm_config", lambda: cfg)
    monkeypatch.setattr("pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt", fake_send)
    monkeypatch.setattr("pallas.product.llm.sticker_library.send_library_sticker_image", fake_sticker)
    monkeypatch.setattr(llm_delivery, "should_append_llm_session", lambda _task: False)

    cancelled = await llm_delivery.deliver_llm_callback_success(
        "task-addressed-cancel",
        {
            "task_type": "llm_chat",
            "bot_id": 99,
            "group_id": 45,
            "user_id": 10,
            "message_id": 90,
            "is_to_me": True,
            "speak_trigger": "to_me",
        },
        bot=SimpleNamespace(self_id="99"),
        group_id=45,
        bot_id=99,
        bot_id_str="99",
        text="排查步骤如下",
        parsed_agent_trace=None,
        history_summary=None,
        history_keep_messages=None,
        sleeper=lambda _delay: None,
    )
    assert cancelled.status == "silent"
    assert not sent and not sticker_sent

    # 取消后用户又改口继续问 -> 不误杀；异人说“算了”或本人否定/提问 -> 均不误杀
    observe_human_message(45, 10, message_id=92, text="哦还是帮我查一下吧")
    observe_human_message(45, 11, message_id=93, text="算了")
    kept = await llm_delivery.deliver_llm_callback_success(
        "task-addressed-resumed",
        {
            "task_type": "llm_chat",
            "bot_id": 99,
            "group_id": 45,
            "user_id": 10,
            "message_id": 90,
            "is_to_me": True,
            "speak_trigger": "to_me",
        },
        bot=SimpleNamespace(self_id="99"),
        group_id=45,
        bot_id=99,
        bot_id_str="99",
        text="好我查到了",
        parsed_agent_trace=None,
        history_summary=None,
        history_keep_messages=None,
        sleeper=lambda _delay: None,
    )
    assert kept.status == "sent"
    assert sent == ["好我查到了"]

    # 异步 exit gate 期间到来的晚到取消 -> 首泡发送前拦下，且不误记 delivered/写历史
    sent.clear()
    history_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(llm_delivery, "should_append_llm_session", lambda _task: True)
    monkeypatch.setattr(llm_delivery, "append_llm_message", history_mock)
    observe_human_message(46, 10, message_id=100, text="查一下")

    async def gate_with_late_cancel(_bot_id, _group_id):
        observe_human_message(46, 10, message_id=101, text="算了吧")
        return ""

    monkeypatch.setattr("pallas.product.llm.availability.llm_chat_exit_gate_reason", gate_with_late_cancel)
    late = await llm_delivery.deliver_llm_callback_success(
        "task-late-cancel",
        {
            "task_type": "llm_chat",
            "bot_id": 99,
            "group_id": 46,
            "user_id": 10,
            "message_id": 100,
            "is_to_me": False,
            "speak_trigger": "mention",
        },
        bot=SimpleNamespace(self_id="99"),
        group_id=46,
        bot_id=99,
        bot_id_str="99",
        text="查好了",
        parsed_agent_trace=None,
        history_summary=None,
        history_keep_messages=None,
        sleeper=lambda _delay: None,
    )
    assert late.status == "silent"
    assert late.delivered is False and late.text_delivered is False
    assert not sent
    history_mock.assert_not_awaited()

    # 仅待发表情（空文本）路径同样受发前取消约束
    sticker_sent.clear()
    queue_pending_sticker("task-sticker-only-cancel", bot_id=99, group_id=46, user_id=10, content_hash="h2")
    sticker_only = await llm_delivery.deliver_llm_callback_success(
        "task-sticker-only-cancel",
        {
            "task_type": "llm_chat",
            "bot_id": 99,
            "group_id": 46,
            "user_id": 10,
            "message_id": 100,
            "is_to_me": True,
            "speak_trigger": "to_me",
        },
        bot=SimpleNamespace(self_id="99"),
        group_id=46,
        bot_id=99,
        bot_id_str="99",
        text="",
        parsed_agent_trace=None,
        history_summary=None,
        history_keep_messages=None,
        sleeper=lambda _delay: None,
    )
    assert sticker_only.status == "silent"
    assert not sticker_sent

    # 普通群聊首泡成功送达后，待发表情不得被本轮自身首泡误判为 already_answered 丢弃
    sent.clear()
    sticker_sent.clear()
    observe_human_message(47, 10, message_id=200, text="今天好开心")
    queue_pending_sticker("task-ambient-with-sticker", bot_id=99, group_id=47, user_id=10, content_hash="h3")
    monkeypatch.setattr("pallas.product.llm.availability.llm_chat_exit_gate_reason", AsyncMock(return_value=""))
    monkeypatch.setattr("pallas.product.llm.sticker_followup.llm_sticker_followup_gate_reason", AsyncMock(return_value=""))
    monkeypatch.setattr("pallas.product.llm.sticker_followup.should_schedule_outgoing_sticker", lambda *_a, **_k: True)
    ambient_ok = await llm_delivery.deliver_llm_callback_success(
        "task-ambient-with-sticker",
        {
            "task_type": "llm_chat",
            "bot_id": 99,
            "group_id": 47,
            "user_id": 10,
            "message_id": 200,
            "is_to_me": False,
            "speak_trigger": "ambient",
        },
        bot=SimpleNamespace(self_id="99"),
        group_id=47,
        bot_id=99,
        bot_id_str="99",
        text="真不错呀",
        parsed_agent_trace=None,
        history_summary=None,
        history_keep_messages=None,
        sleeper=lambda _delay: None,
    )
    assert ambient_ok.status == "sent"
    assert sent == ["真不错呀"]
    assert sticker_sent == ["sent"]

    # 普通接话同样感知同用户“算了”，且表情库读图期间到来的晚到取消会阻断协议发送
    observe_human_message(48, 10, message_id=300, text="这个怎么弄")
    observe_human_message(48, 10, message_id=301, text="算了")
    sent.clear()
    ambient_cancelled = await llm_delivery.deliver_llm_callback_success(
        "task-ambient-user-cancelled",
        {
            "task_type": "llm_chat",
            "bot_id": 99,
            "group_id": 48,
            "user_id": 10,
            "message_id": 300,
            "is_to_me": False,
            "speak_trigger": "ambient",
        },
        bot=SimpleNamespace(self_id="99"),
        group_id=48,
        bot_id=99,
        bot_id_str="99",
        text="可以这样",
        parsed_agent_trace=None,
        history_summary=None,
        history_keep_messages=None,
        sleeper=lambda _delay: None,
    )
    assert ambient_cancelled.status == "silent" and not sent

    # 真实 send_library_sticker_image 读图期间用户说“算了” -> _CancelGuardedBot 拦下 call_api
    observe_human_message(49, 10, message_id=400, text="发个图")
    queue_pending_sticker("task-sticker-read-race", bot_id=99, group_id=49, user_id=10, content_hash="h4")
    real_bot_calls: list[dict] = []

    async def fake_bot_call_api(api: str, **kwargs):
        real_bot_calls.append({"api": api, **kwargs})
        return {"message_id": 1}

    async def read_bytes_with_cancel(_hash: str) -> bytes:
        observe_human_message(49, 10, message_id=401, text="算了")
        return b"\x89PNG\r\n\x1a\n"

    with monkeypatch.context() as scoped:
        scoped.setattr(sticker_library, "send_library_sticker_image", real_send_library_sticker)
        scoped.setattr(llm_delivery, "get_llm_config", lambda: cfg)
        scoped.setattr("pallas.product.llm.config.get_llm_config", lambda: cfg)
        scoped.setattr("pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt", fake_send)
        scoped.setattr(llm_delivery, "should_append_llm_session", lambda _task: False)
        scoped.setattr("pallas.product.llm.availability.llm_chat_exit_gate_reason", AsyncMock(return_value=""))
        scoped.setattr(
            "pallas.product.llm.sticker_followup.llm_sticker_followup_gate_reason", AsyncMock(return_value="")
        )
        scoped.setattr("pallas.product.llm.sticker_followup.should_schedule_outgoing_sticker", lambda *_a, **_k: True)
        scoped.setattr("pallas.product.llm.sticker_followup.should_send_repeater_image", lambda *_a, **_k: True)
        scoped.setattr(sticker_library, "read_sticker_bytes", read_bytes_with_cancel)
        scoped.setattr(llm_delivery, "prepare_sticker_image", lambda data: data)
        await llm_delivery.deliver_llm_callback_success(
            "task-sticker-read-race",
            {
                "task_type": "llm_chat",
                "bot_id": 99,
                "group_id": 49,
                "user_id": 10,
                "message_id": 400,
                "is_to_me": True,
                "speak_trigger": "to_me",
            },
            bot=SimpleNamespace(self_id="99", call_api=fake_bot_call_api),
            group_id=49,
            bot_id=99,
            bot_id_str="99",
            text="好嘞",
            parsed_agent_trace=None,
            history_summary=None,
            history_keep_messages=None,
            sleeper=lambda _delay: None,
        )
    assert real_bot_calls == []
    clear_group_activity_for_tests()

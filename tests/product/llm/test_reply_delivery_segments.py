from __future__ import annotations

import math
import time
from unittest.mock import AsyncMock, Mock, call

import pytest

from pallas.product.llm import delivery as llm_delivery
from pallas.product.llm.config import LlmConfig
from pallas.product.llm.webui_config import LlmWebuiConfig


@pytest.fixture(autouse=True)
def allow_live_llm_delivery(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = LlmConfig(llm_chat_enabled=True)
    monkeypatch.setattr("pallas.product.llm.availability.get_llm_config", lambda: cfg)
    monkeypatch.setattr("pallas.product.llm.availability.is_llm_plugin_globally_disabled", lambda: False)

    async def scope_enabled(_bot_id, _group_id):
        return False

    monkeypatch.setattr("pallas.product.llm.availability.llm_plugin_disabled_for_scope", scope_enabled)


def test_bubble_delay_is_human_like_and_bounded() -> None:
    import random

    short = llm_delivery.bubble_delay_seconds("好", rng=random.Random(1))
    long = llm_delivery.bubble_delay_seconds("这是一段稍长一些的回复内容", rng=random.Random(1))
    very_long = llm_delivery.bubble_delay_seconds("很长" * 100, rng=random.Random(1))

    assert short < long
    assert short >= 0.5
    assert short <= 3.5
    assert long >= 0.5
    assert long <= 3.5
    assert very_long <= 3.5

    # 随机性：相同长度不同种子产生不同间隔
    seeds = [llm_delivery.bubble_delay_seconds("好", rng=random.Random(i)) for i in range(5)]
    assert len(set(seeds)) > 1


def test_bubble_delay_reads_llm_config(monkeypatch) -> None:
    import random

    class _FakeConfig:
        llm_bubble_delay_base_sec = 2.0
        llm_bubble_delay_per_char = 0.1
        llm_bubble_delay_jitter = 0.0

    monkeypatch.setattr(llm_delivery, "get_llm_config", lambda: _FakeConfig())

    # total = 2.0 + 10*0.1 = 3.0；jitter=0 无抖动
    delay = llm_delivery.bubble_delay_seconds("一二三四五六七八九十", rng=random.Random(1))
    assert delay == 3.0
    assert llm_delivery.bubble_delay_seconds("[CQ:image,file=abcdef,summary=很长的图片描述]") == 2.0


def test_split_preserves_quotes_and_faces():
    from pallas.product.llm.reply_postprocess import split_short_reply_segments

    for span in ('“这句话很长，不能切开”', '"这句话很长，不能切开"', '(つ，﹏，⊂)', '「等一下！再说吧」'):
        tail = f"他说的是{span}然后转身离开了"
        assert split_short_reply_segments("事情就是这样，" + tail) == ["事情就是这样", tail]


def test_casual_period_postprocess_boundaries() -> None:
    from pallas.product.llm.reply_postprocess import trim_terminal_period

    for text in ("刚打完3把。", "这波SSR不错。", "面包、牛奶，都要。", "哈" * 27 + "。"):
        assert trim_terminal_period(text, trim_rate=1) == text[:-1]
    for text in (
        "哈" * 28 + "。", "。", "PASS", "好。。", "好。行。", "好……", "好.", "版本 1.2。",
        "先看：这里。", "先看\n这里。", "1、看这里。", "一、看这里。", "看 https://a。", "用 `echo`。",
    ):
        assert trim_terminal_period(text, trim_rate=1) == text


def test_casual_period_respects_task_context() -> None:
    from pallas.product.llm.reply_postprocess import allows_casual_period_removal

    task = {"behavior_scene": "smalltalk", "reply_target": "short_tease"}
    assert allows_casual_period_removal(task)
    for context in (
        {"behavior_scene": "light_help"}, {"scene": "conflict"}, {"reply_target": "answer"},
        {"reply_target": "fact"}, {"seriousness": "serious"}, {"needs_grounding": True},
    ):
        assert not allows_casual_period_removal(task | context)


def test_reply_postprocess_schema_no_longer_advertises_sentence_splitting() -> None:
    description = str(LlmWebuiConfig.model_fields["llm_reply_postprocess_enabled"].description or "")

    assert "拆" not in description


@pytest.mark.asyncio
async def test_delivery_keeps_short_punctuated_reply_as_one_bubble(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sender = AsyncMock(
        return_value=type("Receipt", (), {"delivered": True, "message_id": 10})(),
    )
    monkeypatch.setattr(
        "pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt",
        sender,
    )
    monkeypatch.setattr(
        llm_delivery,
        "get_llm_config",
        lambda: LlmConfig(llm_reply_trim_terminal_period_enabled=False),
    )

    reply_text, _text_delivered, _delivered = await llm_delivery.deliver_llm_callback_success(
        "task-natural-bubbles",
        {
            "task_type": "llm_chat",
            "bot_id": 99,
            "group_id": 42,
            "user_id": 7,
            "reply_total_length_band": "short",
        },
        bot=object(),
        group_id=42,
        bot_id=99,
        bot_id_str="99",
        text="六点？你真狠。我努力一下。",
        parsed_agent_trace=None,
        history_summary=None,
        history_keep_messages=None,
        sleeper=lambda _delay: None,
    )

    assert [call.args[2] for call in sender.await_args_list] == ["六点？你真狠。我努力一下。"]
    assert reply_text == "六点？你真狠。我努力一下。"


@pytest.mark.asyncio
async def test_delivery_sends_all_overlength_bubbles_without_boundary_punctuation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sender = AsyncMock(
        side_effect=[
            type("Receipt", (), {"delivered": True, "message_id": 10})(),
            type("Receipt", (), {"delivered": True, "message_id": 11})(),
            type("Receipt", (), {"delivered": True, "message_id": 12})(),
        ]
    )
    monkeypatch.setattr(
        "pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt",
        sender,
    )
    monkeypatch.setattr(
        llm_delivery,
        "get_llm_config",
        lambda: LlmConfig(llm_reply_trim_terminal_period_enabled=False),
    )

    delay = Mock(return_value=0.1)
    monkeypatch.setattr(llm_delivery, "bubble_delay_seconds", delay)
    reply_text, _text_delivered, _delivered = await llm_delivery.deliver_llm_callback_success(
        "task-overlength-bubbles",
        {
            "task_type": "llm_chat",
            "bot_id": 99,
            "group_id": 42,
            "user_id": 7,
            "reply_max_length": 12,
        },
        bot=object(),
        group_id=42,
        bot_id=99,
        bot_id_str="99",
        text="今天先说第一件事。后面还有第二件事。最后还有第三件事。",
        parsed_agent_trace=None,
        history_summary=None,
        history_keep_messages=None,
        sleeper=lambda _delay: None,
    )

    assert delay.call_args_list == [call("后面还有第二件事"), call("最后还有第三件事")]
    assert [call.args[2] for call in sender.await_args_list] == [
        "今天先说第一件事",
        "后面还有第二件事",
        "最后还有第三件事",
    ]
    assert reply_text == "今天先说第一件事\n后面还有第二件事\n最后还有第三件事"


@pytest.mark.asyncio
async def test_drunk_reply_splits_into_bubbles_and_extracts_sticker(monkeypatch: pytest.MonkeyPatch) -> None:
    sender = AsyncMock(
        side_effect=[
            type("Receipt", (), {"delivered": True, "message_id": 10})(),
            type("Receipt", (), {"delivered": True, "message_id": 11})(),
        ]
    )
    monkeypatch.setattr(
        "pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt",
        sender,
    )
    monkeypatch.setattr(
        llm_delivery,
        "get_llm_config",
        lambda: LlmConfig(
            llm_reply_trim_terminal_period_enabled=False,
            llm_chat_sticker_enabled=False,
        ),
    )

    reply_text, _text_delivered, _delivered = await llm_delivery.deliver_llm_callback_success(
        "task-drunk-bubbles",
        {
            "task_type": "chat",
            "bot_id": 99,
            "group_id": 42,
            "user_id": 7,
            "reply_total_length_band": "short",
        },
        bot=object(),
        group_id=42,
        bot_id=99,
        bot_id_str="99",
        text="我真不行了\n再来一杯也行\n[表情：得意]",
        parsed_agent_trace=None,
        history_summary=None,
        history_keep_messages=None,
        sleeper=lambda _delay: None,
    )

    assert [call.args[2] for call in sender.await_args_list] == ["我真不行了", "再来一杯也行"]
    assert reply_text == "我真不行了\n再来一杯也行"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enabled", "band", "text", "expected"),
    [
        (True, "complete", "这个参数需要先填写地址，再保存并重启服务。", "这个参数需要先填写地址，再保存并重启服务。"),
        (False, "short", "刚打完3把。", "刚打完3把。"),
        (True, "short", "刚打完3把。", "刚打完3把"),
    ],
)
async def test_delivery_trims_only_enabled_casual_bubbles(monkeypatch, enabled, band, text, expected) -> None:
    sender = AsyncMock(return_value=type("Receipt", (), {"delivered": True, "message_id": 10})())
    monkeypatch.setattr(
        "pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt",
        sender,
    )
    monkeypatch.setattr(
        llm_delivery,
        "get_llm_config",
        lambda: LlmConfig(
            llm_reply_trim_terminal_period_enabled=enabled,
            llm_reply_trim_terminal_period_rate=1,
        ),
    )

    await llm_delivery.deliver_llm_callback_success(
        "task-complete-reply",
        {
            "task_type": "llm_chat",
            "bot_id": 99,
            "group_id": 42,
            "user_id": 7,
            "reply_total_length_band": band,
        },
        bot=object(),
        group_id=42,
        bot_id=99,
        bot_id_str="99",
        text=text,
        parsed_agent_trace=None,
        history_summary=None,
        history_keep_messages=None,
        sleeper=lambda _delay: None,
    )

    assert [call.args[2] for call in sender.await_args_list] == [expected]


@pytest.mark.asyncio
async def test_delivery_registers_each_successful_text_bubble_for_reply_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # noqa: E501
    sender = AsyncMock(
        return_value=type("Receipt", (), {"delivered": True, "message_id": 70001})(),
    )
    recorder = Mock()
    save_plan = AsyncMock()
    monkeypatch.setattr("pallas.product.llm.memory.auto_episode.maybe_auto_save_episode", save_plan)
    monkeypatch.setattr(
        "pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt",
        sender,
    )
    monkeypatch.setattr(
        "pallas.product.llm.bot_reply_context.record_bot_reply_context",
        recorder,
    )
    monkeypatch.setattr(
        llm_delivery,
        "get_llm_config",
        lambda: LlmConfig(llm_reply_trim_terminal_period_enabled=False),
    )

    await llm_delivery.deliver_llm_callback_success(
        "task-context-bubbles",
        {
            "personal_plan": True,
            "user_text": "我明天考科二",
            "task_type": "llm_chat",
            "bot_id": 10001,
            "group_id": 20002,
            "user_id": 7,
            "reply_total_length_band": "short",
        },
        bot=object(),
        group_id=20002,
        bot_id=10001,
        bot_id_str="10001",
        text="第一句。第二句。",
        parsed_agent_trace=None,
        history_summary=None,
        history_keep_messages=None,
        sleeper=lambda _delay: None,
    )

    save_plan.assert_awaited_once()
    assert save_plan.await_args.kwargs["delivered_reply"] == "第一句。第二句。"
    assert recorder.call_args_list == [
        call(group_id=20002, bot_id=10001, message_id=70001, text="第一句。第二句。"),
    ]


@pytest.mark.asyncio
async def test_delivery_splits_complete_multiline_reply_into_bubbles(monkeypatch: pytest.MonkeyPatch) -> None:
    sender = AsyncMock(
        side_effect=[
            type("Receipt", (), {"delivered": True, "message_id": 10})(),
            type("Receipt", (), {"delivered": True, "message_id": 11})(),
        ]
    )
    monkeypatch.setattr(
        "pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt",
        sender,
    )
    monkeypatch.setattr(
        llm_delivery,
        "get_llm_config",
        lambda: LlmConfig(
            llm_reply_trim_terminal_period_enabled=False,
        ),
    )

    reply_text, _text_delivered, _delivered = await llm_delivery.deliver_llm_callback_success(
        "task-complete-multiline",
        {
            "task_type": "llm_chat",
            "bot_id": 99,
            "group_id": 42,
            "user_id": 7,
            "reply_total_length_band": "complete",
        },
        bot=object(),
        group_id=42,
        bot_id=99,
        bot_id_str="99",
        text="什么新牛\n你当这是牛棚呢，还带批发的",
        parsed_agent_trace=None,
        history_summary=None,
        history_keep_messages=None,
        sleeper=lambda _delay: None,
    )

    assert [call.args[2] for call in sender.await_args_list] == ["什么新牛", "你当这是牛棚呢，还带批发的"]
    assert reply_text == "什么新牛\n你当这是牛棚呢，还带批发的"


@pytest.mark.asyncio
async def test_delivery_splits_short_cjk_space_reply_into_bubbles(monkeypatch: pytest.MonkeyPatch) -> None:
    sender = AsyncMock(
        side_effect=[
            type("Receipt", (), {"delivered": True, "message_id": 10})(),
            type("Receipt", (), {"delivered": True, "message_id": 11})(),
        ]
    )
    monkeypatch.setattr(
        "pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt",
        sender,
    )
    monkeypatch.setattr(
        llm_delivery,
        "get_llm_config",
        lambda: LlmConfig(llm_reply_trim_terminal_period_enabled=False),
    )

    reply_text, _text_delivered, _delivered = await llm_delivery.deliver_llm_callback_success(
        "task-cjk-space-bubbles",
        {
            "task_type": "llm_chat",
            "bot_id": 99,
            "group_id": 42,
            "user_id": 7,
            "reply_total_length_band": "short",
        },
        bot=object(),
        group_id=42,
        bot_id=99,
        bot_id_str="99",
        text="在摸鱼呀 被你抓到了嘛",
        parsed_agent_trace=None,
        history_summary=None,
        history_keep_messages=None,
        sleeper=lambda _delay: None,
    )

    assert [call.args[2] for call in sender.await_args_list] == ["在摸鱼呀", "被你抓到了嘛"]
    assert reply_text == "在摸鱼呀\n被你抓到了嘛"


@pytest.mark.asyncio
async def test_delivery_splits_complete_cjk_space_reply_into_bubbles(monkeypatch: pytest.MonkeyPatch) -> None:
    sender = AsyncMock(
        side_effect=[
            type("Receipt", (), {"delivered": True, "message_id": 10})(),
            type("Receipt", (), {"delivered": True, "message_id": 11})(),
        ]
    )
    monkeypatch.setattr(
        "pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt",
        sender,
    )
    monkeypatch.setattr(
        llm_delivery,
        "get_llm_config",
        lambda: LlmConfig(
            llm_reply_trim_terminal_period_enabled=False,
        ),
    )

    reply_text, _text_delivered, _delivered = await llm_delivery.deliver_llm_callback_success(
        "task-complete-cjk-space",
        {
            "task_type": "llm_chat",
            "bot_id": 99,
            "group_id": 42,
            "user_id": 7,
            "reply_total_length_band": "complete",
        },
        bot=object(),
        group_id=42,
        bot_id=99,
        bot_id_str="99",
        text="制空最稳呀 A-10A 和 F-4S 也能玩 就是定位不太一样",
        parsed_agent_trace=None,
        history_summary=None,
        history_keep_messages=None,
        sleeper=lambda _delay: None,
    )

    assert [call.args[2] for call in sender.await_args_list] == [
        "制空最稳呀 A-10A 和 F-4S 也能玩",
        "就是定位不太一样",
    ]


@pytest.mark.asyncio
async def test_delivery_splits_cjk_space_without_band(monkeypatch: pytest.MonkeyPatch) -> None:
    sender = AsyncMock(
        side_effect=[
            type("Receipt", (), {"delivered": True, "message_id": 10})(),
            type("Receipt", (), {"delivered": True, "message_id": 11})(),
        ]
    )
    monkeypatch.setattr(
        "pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt",
        sender,
    )
    monkeypatch.setattr(
        llm_delivery,
        "get_llm_config",
        lambda: LlmConfig(
            llm_reply_trim_terminal_period_enabled=False,
        ),
    )

    reply_text, _text_delivered, _delivered = await llm_delivery.deliver_llm_callback_success(
        "task-no-band-space",
        {
            "task_type": "llm_chat",
            "bot_id": 99,
            "group_id": 42,
            "user_id": 7,
        },
        bot=object(),
        group_id=42,
        bot_id=99,
        bot_id_str="99",
        text="没玩过诶 好玩吗",
        parsed_agent_trace=None,
        history_summary=None,
        history_keep_messages=None,
        sleeper=lambda _delay: None,
    )

    assert [call.args[2] for call in sender.await_args_list] == ["没玩过诶", "好玩吗"]
    assert reply_text == "没玩过诶\n好玩吗"


@pytest.mark.asyncio
async def test_multi_bubble_history_uses_one_logical_assistant_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    append = AsyncMock(return_value=True)
    sender = AsyncMock(
        side_effect=[
            type("Receipt", (), {"delivered": True, "message_id": 10})(),
            type("Receipt", (), {"delivered": True, "message_id": 11})(),
        ]
    )
    monkeypatch.setattr(
        "pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt",
        sender,
    )
    monkeypatch.setattr(llm_delivery, "append_llm_message", append)
    monkeypatch.setattr(llm_delivery, "should_append_llm_session", lambda _task: True)

    await llm_delivery.deliver_llm_callback_success(
        "task-session-bubbles",
        {
            "task_type": "llm_chat",
            "bot_id": 99,
            "group_id": 42,
            "user_id": 7,
            "user_text": "在吗",
        },
        bot=object(),
        group_id=42,
        bot_id=99,
        bot_id_str="99",
        text='{"reply_segments":["在","咋了"]}',
        parsed_agent_trace=None,
        history_summary=None,
        history_keep_messages=None,
        sleeper=lambda _delay: None,
    )

    assert append.await_args_list == [
        ((99, 42, 7, "user", "在吗"), {}),
        ((99, 42, 7, "assistant", "在\n咋了"), {}),
    ]


@pytest.mark.asyncio
async def test_multi_bubble_behavior_records_logical_text_and_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    from collections import OrderedDict

    from pallas.core.platform.ingress import reply_coordination
    from pallas.core.platform.ingress.reply_coordination import claim_reply, decision_trace

    monkeypatch.setattr(reply_coordination, "_claims", OrderedDict())
    monkeypatch.setattr(reply_coordination, "_traces", OrderedDict())

    sender = AsyncMock(
        side_effect=[
            type("Receipt", (), {"delivered": True, "message_id": 10})(),
            type("Receipt", (), {"delivered": True, "message_id": 11})(),
        ]
    )
    recorded: list[object] = []
    monkeypatch.setattr(
        "pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt",
        sender,
    )
    monkeypatch.setattr(llm_delivery, "should_append_llm_session", lambda _task: False)
    monkeypatch.setattr(llm_delivery, "append_behavior_run", recorded.append)

    from types import SimpleNamespace
    from packages.llm_chat.chat_message import register_chat_task
    from pallas.core.foundation.config import TaskManager

    monkeypatch.setattr(TaskManager, "_tasks", {})
    monkeypatch.setattr("pallas.core.platform.shard.coord.ai_task_registry.register_ai_task", lambda *_: "ok")
    await register_chat_task(
        "task-behavior-bubbles",
        {
            "task_type": "llm_chat",
            "speak_trigger": "ambient",
            "message_id": -702,
            "start_time": time.time(),
            "bot_id": 99,
            "group_id": 42,
            "user_id": 7,
            "behavior_scene": "banter",
        },
        SimpleNamespace(trace=SimpleNamespace(source="model")),
        SimpleNamespace(social_action="JOKE"),
    )
    await llm_delivery.deliver_llm_callback_success(
        "task-behavior-bubbles",
        await TaskManager.get_task("task-behavior-bubbles"),
        bot=object(),
        group_id=42,
        bot_id=99,
        bot_id_str="99",
        text='{"reply_segments":["行","就这样"]}',
        parsed_agent_trace=None,
        history_summary=None,
        history_keep_messages=None,
        sleeper=lambda _delay: None,
    )

    run = recorded[0]
    assert run.reply_text == "行\n就这样"
    assert run.auto_feedback_payload["voluntary_reply"]
    assert run.auto_feedback_payload["social_pick"]
    assert run.bubble_count == 2
    assert run.bubble_rhythm == "multi"
    assert not claim_reply(42, -702, 100, "repeater")
    assert claim_reply(42, -703, 100, "repeater")
    outcome = await llm_delivery.deliver_llm_callback_success(
        "task-already-claimed",
        {"task_type": "llm_chat", "speak_trigger": "followup", "message_id": -703, "bot_id": 99, "user_id": 7},
        bot=object(),
        group_id=42,
        bot_id=99,
        bot_id_str="99",
        text="重复回复",
        parsed_agent_trace=None,
        history_summary=None,
        history_keep_messages=None,
    )
    assert sender.await_count == 2
    assert outcome.status == "silent"
    assert not outcome.reply_text
    assert decision_trace(42, -703)[99]["claim"] == "yield_agent"
    assert decision_trace(42, -703)[99]["agent_delivery"] == "reply_already_claimed"


@pytest.mark.asyncio
async def test_behavior_record_marks_rejection_tone(monkeypatch: pytest.MonkeyPatch) -> None:
    sender = AsyncMock(return_value=type("Receipt", (), {"delivered": True, "message_id": 10})())
    recorded: list[object] = []
    monkeypatch.setattr(
        "pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt",
        sender,
    )
    monkeypatch.setattr(llm_delivery, "should_append_llm_session", lambda _task: False)
    monkeypatch.setattr(llm_delivery, "append_behavior_run", recorded.append)

    await llm_delivery.deliver_llm_callback_success(
        "task-rejection-tone",
        {
            "task_type": "llm_chat",
            "bot_id": 99,
            "group_id": 42,
            "user_id": 7,
            "behavior_scene": "banter",
        },
        bot=object(),
        group_id=42,
        bot_id=99,
        bot_id_str="99",
        text='{"reply_segments":["想得美","自己挣去"]}',
        parsed_agent_trace=None,
        history_summary=None,
        history_keep_messages=None,
        sleeper=lambda _delay: None,
    )

    run = recorded[0]
    assert run.auto_feedback_payload["rejection_tone"] is True


@pytest.mark.asyncio
async def test_failed_bubble_does_not_write_incomplete_logical_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm import turn_body

    body = Mock()
    monkeypatch.setattr(turn_body, "task_body_enabled", lambda: True)
    monkeypatch.setattr(turn_body, "record_task_body", body)
    sender = AsyncMock(
        side_effect=[
            type("Receipt", (), {"delivered": True, "message_id": 10})(),
            type("Receipt", (), {"delivered": False, "message_id": None})(),
        ]
    )
    append = AsyncMock(return_value=True)
    behavior = AsyncMock()
    snapshot = AsyncMock()
    telemetry: list[dict] = []
    monkeypatch.setattr(
        "pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt",
        sender,
    )
    monkeypatch.setattr(llm_delivery, "append_llm_message", append)
    monkeypatch.setattr(llm_delivery, "append_behavior_run", behavior)
    monkeypatch.setattr(llm_delivery, "should_append_llm_session", lambda _task: True)
    monkeypatch.setattr("pallas.product.llm.reply_snapshot.append_reply_snapshot", snapshot)
    monkeypatch.setattr(llm_delivery, "record_turn_event", lambda **fields: telemetry.append(fields))

    outcome = await llm_delivery.deliver_llm_callback_success(
        "task-failed-bubbles",
        {
            "task_type": "llm_chat",
            "bot_id": 99,
            "group_id": 42,
            "user_id": 7,
            "user_text": "在吗",
            "behavior_scene": "banter",
            "source_tags": ["recent_chat"],
            "turn_id": "a" * 32,
            "start_time": time.time() - 1,
        },
        bot=object(),
        group_id=42,
        bot_id=99,
        bot_id_str="99",
        text='{"reply_segments":["第一条","第二条","第三条"]}',
        parsed_agent_trace=None,
        history_summary=None,
        history_keep_messages=None,
        sleeper=lambda _delay: None,
    )

    assert outcome.status == "partial"
    assert outcome.sent_bubble_count == 1
    assert outcome.total_bubble_count == 3
    assert sender.await_count == 2
    body.assert_called_once_with("turn", "a" * 32, input_text=None, output_text="第一条", append_output=True)
    append.assert_not_awaited()
    behavior.assert_not_called()
    snapshot.assert_not_called()
    delivery_event = next(event for event in telemetry if event["stage"] == "delivery")
    assert delivery_event["delivery_status"] == "partial"
    assert delivery_event["sent_bubble_count"] == 1
    assert delivery_event["total_bubble_count"] == 3
    assert isinstance(delivery_event["first_reply_latency_ms"], int)
    assert isinstance(delivery_event["delivery_latency_ms"], int)


@pytest.mark.asyncio
async def test_llm_delivery_stops_after_gate_closes_between_bubbles(monkeypatch: pytest.MonkeyPatch) -> None:
    append_progress = AsyncMock()
    monkeypatch.setattr("pallas.product.llm.memory.store.append_personal_progress", append_progress)
    save_plan = AsyncMock()
    monkeypatch.setattr("pallas.product.llm.memory.auto_episode.maybe_auto_save_episode", save_plan)
    live_cfg = {"value": LlmConfig(llm_chat_enabled=True, llm_reply_postprocess_enabled=False)}
    sent: list[str] = []
    telemetry: list[dict] = []
    history = AsyncMock(return_value=True)

    async def sender(_bot, _group, text, **_kwargs):
        sent.append(text)
        return type("Receipt", (), {"delivered": True, "message_id": len(sent)})()

    async def close_gate(_delay):
        live_cfg["value"] = LlmConfig(llm_chat_enabled=False, llm_reply_postprocess_enabled=False)

    monkeypatch.setattr("pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt", sender)
    monkeypatch.setattr(llm_delivery, "append_llm_message", history)
    monkeypatch.setattr(llm_delivery, "should_append_llm_session", lambda _task: True)
    monkeypatch.setattr(llm_delivery, "get_llm_config", lambda: live_cfg["value"])
    monkeypatch.setattr("pallas.product.llm.availability.get_llm_config", lambda: live_cfg["value"])
    monkeypatch.setattr("pallas.product.llm.availability.is_llm_plugin_globally_disabled", lambda: False)

    async def scope_enabled(_bot_id, _group_id):
        return False

    monkeypatch.setattr("pallas.product.llm.availability.llm_plugin_disabled_for_scope", scope_enabled)
    monkeypatch.setattr(llm_delivery, "record_turn_event", lambda **fields: telemetry.append(fields))

    outcome = await llm_delivery.deliver_llm_callback_success(
        "gate-between-bubbles",
        {
            "progress_target": (501, "我准备做杯子"),
            "personal_plan": True,
            "task_type": "llm_chat",
            "bot_id": 99,
            "group_id": 42,
            "user_id": 7,
            "user_text": "继续",
            "turn_id": "gate-between-bubbles",
        },
        bot=object(),
        group_id=42,
        bot_id=99,
        bot_id_str="99",
        text='{"reply_segments":["第一泡","第二泡","第三泡"]}',
        parsed_agent_trace=None,
        history_summary=None,
        history_keep_messages=None,
        sleeper=close_gate,
    )

    assert sent == ["第一泡"]
    append_progress.assert_not_awaited()
    save_plan.assert_not_awaited()
    assert outcome.status == "partial"
    assert outcome.sent_bubble_count == 1
    history.assert_not_awaited()
    delivery_event = next(event for event in telemetry if event["stage"] == "delivery")
    assert delivery_event["delivery_status"] == "partial"
    assert delivery_event["reason"] == "global_disabled_after_submit"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("start_time", "now"),
    [
        (None, 100.0),
        (False, 100.0),
        ("not-a-time", 100.0),
        (101.0, 100.0),
        (100.0, math.nan),
        (100.0, math.inf),
    ],
)
async def test_invalid_or_reversed_task_clock_keeps_delivery_success_without_latency(
    monkeypatch: pytest.MonkeyPatch,
    start_time: object,
    now: float,
) -> None:
    telemetry: list[dict] = []

    async def sender(_bot, _group, _text, **_kwargs):
        return type("Receipt", (), {"delivered": True, "message_id": 10})()

    monkeypatch.setattr("pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt", sender)
    monkeypatch.setattr(llm_delivery, "get_llm_config", lambda: LlmConfig(llm_chat_enabled=True))
    monkeypatch.setattr(llm_delivery.time, "time", lambda: now)
    monkeypatch.setattr(llm_delivery, "record_turn_event", lambda **fields: telemetry.append(fields))

    outcome = await llm_delivery.deliver_llm_callback_success(
        "invalid-clock",
        {"task_type": "llm_chat", "bot_id": 99, "group_id": 42, "start_time": start_time},
        bot=object(),
        group_id=42,
        bot_id=99,
        bot_id_str="99",
        text="已送达",
        parsed_agent_trace=None,
        history_summary=None,
        history_keep_messages=None,
        sleeper=lambda _delay: None,
    )

    assert outcome.status == "sent"
    assert outcome.delivered is True
    delivery_event = next(event for event in telemetry if event["stage"] == "delivery")
    assert delivery_event["first_reply_latency_ms"] is None


@pytest.mark.asyncio
async def test_delivery_telemetry_failure_does_not_block_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[str] = []

    async def sender(_bot, _group, text, **_kwargs):
        sent.append(text)
        return type("Receipt", (), {"delivered": True, "message_id": 10})()

    def fail_telemetry(**_fields):
        raise OSError("telemetry unavailable")

    monkeypatch.setattr("pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt", sender)
    monkeypatch.setattr(llm_delivery, "record_turn_event", fail_telemetry)
    monkeypatch.setattr(llm_delivery, "get_llm_config", lambda: LlmConfig(llm_chat_enabled=True))

    outcome = await llm_delivery.deliver_llm_callback_success(
        "telemetry-failure",
        {"task_type": "llm_chat", "bot_id": 99, "group_id": 42, "turn_id": "telemetry-failure"},
        bot=object(),
        group_id=42,
        bot_id=99,
        bot_id_str="99",
        text="继续工作",
        parsed_agent_trace=None,
        history_summary=None,
        history_keep_messages=None,
        sleeper=lambda _delay: None,
    )

    assert sent == ["继续工作"]
    assert outcome.status == "sent"


@pytest.mark.asyncio
async def test_llm_master_switch_does_not_block_legacy_chat_or_media_tasks(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[str] = []

    async def sender(_bot, _group, text, **_kwargs):
        sent.append(text)
        return type("Receipt", (), {"delivered": True, "message_id": 10})()

    monkeypatch.setattr("pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt", sender)
    monkeypatch.setattr(llm_delivery, "get_llm_config", lambda: LlmConfig(llm_chat_enabled=False))

    outcome = await llm_delivery.deliver_llm_callback_success(
        "legacy-chat",
        {"task_type": "chat", "bot_id": 99, "group_id": 42},
        bot=object(),
        group_id=42,
        bot_id=99,
        bot_id_str="99",
        text="旧路径仍可回复",
        parsed_agent_trace=None,
        history_summary=None,
        history_keep_messages=None,
        sleeper=lambda _delay: None,
    )

    assert sent == ["旧路径仍可回复"]
    assert outcome.status == "sent"


@pytest.mark.asyncio
async def test_send_first_bubble_falls_back_when_quote_fails_but_not_when_blocked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nonebot.adapters.onebot.v11.exception import ActionFailed, NetworkError

    from pallas.core.platform.ai_callback.delivery import DeliveryReceipt

    monkeypatch.setattr(llm_delivery, "select_quote", lambda *_args, **_kwargs: 12345)
    monkeypatch.setattr(llm_delivery, "select_mention", lambda *_args, **_kwargs: 777)
    target = llm_delivery.ReplyTarget(group_id=42, bot_id=99, request_id="r1", keys=[])
    task = {"group_id": 42, "bot_id": 99}
    for failure in (NetworkError(), TimeoutError(), ActionFailed(wording="风控拒绝"), ActionFailed(retcode=100)):
        bot = Mock(call_api=AsyncMock(side_effect=failure))
        receipt = await llm_delivery.send_first_bubble(bot, "hello", task, target, LlmConfig(), [])
        assert not receipt.delivered
        bot.call_api.assert_awaited_once()

    bot = Mock(call_api=AsyncMock(side_effect=[ActionFailed(wording="引用消息不存在"), {"message_id": 99}]))
    signals = []
    receipt = await llm_delivery.send_first_bubble(bot, "hello", task, target, LlmConfig(), signals)
    assert receipt.message_id == 99
    assert "quote_fallback" in signals
    assert [[seg.type for seg in c.kwargs["message"]] for c in bot.call_api.await_args_list] == [
        ["reply", "at", "text"],
        ["at", "text"],
    ]
    sender = AsyncMock(return_value=DeliveryReceipt(delivered=False, blocked=True))
    monkeypatch.setattr("pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt", sender)
    await llm_delivery.send_first_bubble(bot, "secret", task, target, LlmConfig(), [])
    sender.assert_awaited_once()


def test_overlength_split_keeps_protected_spans_within_hard_caps():
    from pallas.product.llm.output_filter import _split_reply_to_fit

    for span in ('“稍等，马上好”', '"稍等，马上好"', '(つ，﹏，⊂)'):
        assert _split_reply_to_fit("他说，" + span + "呀", max_len=len(span) + 1) == ["他说", span + "呀"]
        assert _split_reply_to_fit("他说的是" + span, max_len=len(span)) == ["他说的是", span]
    long = "「一二三四五六七八九十」"
    assert _split_reply_to_fit(long, max_len=4) == [long[:4], long[4:8], long[8:]]
    assert _split_reply_to_fit(long, max_len=4, max_segments=2) is None

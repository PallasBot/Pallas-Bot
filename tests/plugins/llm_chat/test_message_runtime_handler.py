from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from pallas.core.platform.message_runtime.models import MessageContext


def _context(
    *,
    plain_text: str = "你好",
    command_traffic: bool = False,
    route_modules: frozenset[str] = frozenset(),
) -> MessageContext:
    return MessageContext(
        ingress_id="i-1",
        bot_id=1,
        group_id=2,
        message_id=3,
        plain_text=plain_text,
        raw_text=plain_text,
        is_to_me=True,
        command_traffic=command_traffic,
        route_modules=route_modules,
    )


@pytest.mark.asyncio
async def test_native_llm_handler_collects_direct_reply_without_matcher_send(monkeypatch) -> None:
    from packages.llm_chat import message_runtime_handler as module

    async def legacy_handler(_bot, _event, *, send_message) -> None:
        await send_message("reply")

    legacy_handler = AsyncMock(side_effect=legacy_handler)
    monkeypatch.setattr(module, "handle_llm_chat", legacy_handler)
    permission = AsyncMock(side_effect=[False, True])
    monkeypatch.setattr("pallas.core.perm.check.satisfies_command_permission", permission)

    denied = await module.LlmChatDirectHandler().handle(_context(), bot="bot", event="event")
    permission.assert_awaited_once_with("bot", "event", "llm_chat.chat")
    legacy_handler.assert_not_awaited()
    assert denied.handled and not denied.actions and not denied.fallback_to_matcher

    outcome = await module.LlmChatDirectHandler().handle(_context(), bot="bot", event="event")

    legacy_handler.assert_awaited_once()
    assert [action.message for action in outcome.actions] == ["reply"]


@pytest.mark.asyncio
async def test_native_llm_handler_falls_back_for_empty_direct_mention(monkeypatch) -> None:
    from packages.llm_chat import message_runtime_handler as module

    legacy_handler = AsyncMock()
    monkeypatch.setattr(module, "handle_llm_chat", legacy_handler)

    event = MagicMock(reply=None)
    event.get_message.return_value = ""
    outcome = await module.LlmChatDirectHandler().handle(_context(plain_text=""), bot="bot", event=event)

    assert outcome.fallback_to_matcher is True
    legacy_handler.assert_not_awaited()


@pytest.mark.asyncio
async def test_native_llm_handler_falls_back_for_command_traffic(monkeypatch) -> None:
    from packages.llm_chat import message_runtime_handler as module

    legacy_handler = AsyncMock()
    monkeypatch.setattr(module, "handle_llm_chat", legacy_handler)

    outcome = await module.LlmChatDirectHandler().handle(
        _context(plain_text="clear", command_traffic=True, route_modules=frozenset({"llm_chat"})),
        bot="bot",
        event="event",
    )

    assert outcome.fallback_to_matcher is True
    assert outcome.fallback_reason == "command_traffic"
    legacy_handler.assert_not_awaited()


@pytest.fixture
def burst_chat(monkeypatch):
    from types import SimpleNamespace

    from packages.llm_chat import chat_message as chat
    from pallas.product.llm import chat_queue, silence

    cfg = chat.get_llm_config().model_copy(
        update={
            "llm_chat_debounce_sec": 0.025,
            "llm_chat_image_wait_sec": 1.0,
            "llm_speak_mention_enabled": True,
            "llm_reply_gate_enabled": True,
            "llm_shut_up_silence_enabled": True,
            "llm_speak_perception_enabled": True,
            "llm_speak_followup_enabled": False,
        }
    )
    calls = []
    monkeypatch.setattr(chat, "get_llm_config", lambda: cfg)
    monkeypatch.setattr(chat, "is_llm_chat_service_enabled", lambda: True)
    monkeypatch.setattr(chat, "_resolve_speak_aliases", AsyncMock(return_value=[]))
    monkeypatch.setattr(chat, "enqueue_chat", lambda bot, event, **kw: calls.append(kw))
    monkeypatch.setattr(chat, "schedule_persist_relationship_from_utterance", lambda *a, **kw: None)

    monkeypatch.setattr(chat_queue, "_QUEUE", {})
    monkeypatch.setattr(silence, "_SILENCES", {})

    async def say(mid, body, direct=False):
        event = SimpleNamespace(
            group_id=777,
            user_id=88,
            message_id=mid,
            to_me=direct,
            get_message=lambda: body,
            get_plaintext=lambda: "" if body.startswith("[CQ:") else body,
        )
        await chat.handle_llm_chat(SimpleNamespace(self_id=9), event)

    yield chat, cfg, calls, say
    chat_queue.clear_chat_queue_for_tests()
    chat.clear_followup_window(9, 777, 88)


@pytest.mark.asyncio
async def test_direct_burst_waits_for_caption_and_honors_stop(burst_chat):
    from nonebot.adapters.onebot.v11 import GroupMessageEvent, Message
    from pallas.product.llm import chat_queue

    chat, cfg, calls, say = burst_chat
    await say(1, "", True)
    await say(10, "/help")
    await say(2, "帮我看看报错")
    await asyncio.sleep(0.04)
    assert [(c["plain"], c["is_to_me"]) for c in calls] == [("帮我看看报错", True)]
    await say(3, "[CQ:image,file=a]")
    await asyncio.sleep(0.04)
    assert len(calls) == 1
    await say(4, "这是谁")
    await asyncio.sleep(0.05)
    assert calls[-1]["msg"] == "[CQ:image,file=a]\n这是谁"
    assert calls[-1]["plain"] == "这是谁"
    await say(5, "你好", True)
    await say(6, "别说了", True)
    await asyncio.sleep(0.04)
    assert len(calls) == 2
    cfg.llm_speak_perception_enabled = False
    event = GroupMessageEvent.model_construct(
        self_id=9, group_id=777, user_id=88, message_id=8, message=Message("补充"), raw_message="补充", to_me=False
    )
    chat_queue.stash_pending_chat(9, 777, 88, "你好", msg="你好", speak_trigger="to_me")
    assert chat.llm_chat_rule(event)
    cfg.llm_chat_debounce_sec = 0
    assert not chat.llm_chat_rule(event)
    await say(7, "立即发送", True)
    assert calls[-1]["plain"] == "立即发送"


@pytest.mark.asyncio
async def test_mention_and_confirmed_followup_collect_supplements(burst_chat, monkeypatch):
    chat, cfg, calls, say = burst_chat
    from pallas.product.llm.followup_window import confirm_hard_speak_delivery

    cfg.llm_speak_followup_enabled = True
    cfg.llm_speak_mention_enabled = True
    monkeypatch.setattr(chat, "_resolve_speak_aliases", AsyncMock(return_value=["小花牛"]))
    await say(13, "小花牛今晚吃什么")
    await say(14, "想吃火锅")
    await asyncio.sleep(0.04)
    assert calls[-1]["speak_trigger"] == "mention"
    assert calls[-1]["plain"] == "小花牛今晚吃什么\n想吃火锅"
    assert confirm_hard_speak_delivery(
        9,
        777,
        88,
        calls[-1]["followup_token"],
        window_seconds=45,
        max_total_seconds=180,
        reply_text="你选番茄锅还是麻辣锅？",
    )
    await say(15, "番茄锅")
    await say(16, "多放点肉")
    await asyncio.sleep(0.04)
    assert calls[-1]["speak_trigger"] == "followup"
    assert calls[-1]["plain"] == "番茄锅\n多放点肉"


@pytest.mark.asyncio
async def test_stop_during_ingress_cancels_same_sender_only(burst_chat, monkeypatch):
    from pallas.product.llm import chat_queue

    chat, _, calls, say = burst_chat
    for uid in (88, 89):
        chat_queue.stash_pending_chat(9, 777, uid, "再看看", msg="再看看", speak_trigger="followup")

    async def observe(*args, input_text):
        if input_text == "继续":
            await asyncio.sleep(0.01)

    monkeypatch.setattr(chat, "observe_turn_body", observe)

    await asyncio.gather(say(11, "继续", True), say(12, "别说了", True))
    await asyncio.sleep(0.05)
    assert not calls
    assert not chat_queue.has_pending_chat(9, 777, 88)
    assert chat_queue.has_pending_chat(9, 777, 89)


@pytest.mark.asyncio
async def test_direct_stop_preserves_silence_and_caption_survives_slow_alias_lookup(burst_chat, monkeypatch):
    from pallas.product.llm import chat_queue, silence

    chat, _, calls, say = burst_chat

    async def aliases(bot_id):
        await asyncio.sleep(0.04)
        return ["小花牛"]

    monkeypatch.setattr(chat, "_resolve_speak_aliases", aliases)

    await say(1, "", True)
    await say(2, "帮我看看", False)
    await asyncio.sleep(0.04)
    assert [(c["plain"], c["is_to_me"]) for c in calls] == [("帮我看看", True)]
    await say(3, "@小花牛 今晚吃什么", False)
    assert len(calls) == 1
    await say(4, "想吃火锅", False)
    await asyncio.sleep(0.04)
    assert calls[-1]["speak_trigger"] == "mention"
    assert calls[-1]["plain"] == "@小花牛 今晚吃什么\n想吃火锅"
    await say(5, "他让我安静点怎么办", True)
    await asyncio.sleep(0.04)
    assert calls[-1]["plain"] == "他让我安静点怎么办"
    await say(6, "闭嘴", True)
    assert silence.is_group_silenced(9, 777)
    assert len(calls) == 3
    await say(7, "待清理", True)
    chat_queue.clear_chat_queue_for_tests()
    await asyncio.sleep(0.04)
    assert len(calls) == 3

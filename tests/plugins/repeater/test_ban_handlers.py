from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


@pytest.mark.asyncio
@pytest.mark.parametrize("ban_fails", [False, True])
async def test_message_ban_applies_llm_negative_feedback_before_chat_ban(monkeypatch, ban_fails) -> None:
    from packages.repeater.handlers import ban

    events: list[str] = []

    async def record_feedback(**_kwargs) -> None:
        events.append("feedback")

    async def record_ban(*_args) -> bool:
        events.append("ban")
        if ban_fails:
            raise RuntimeError("database unavailable")
        return True

    feedback = AsyncMock(side_effect=record_feedback)
    chat_ban = AsyncMock(side_effect=record_ban)
    finish_ack = AsyncMock()
    monkeypatch.setattr(ban, "apply_llm_negative_feedback_for_bot_message", feedback)
    monkeypatch.setattr(ban.Chat, "ban", chat_ban)
    monkeypatch.setattr(ban, "finish_ban_ack", finish_ack)
    bot = SimpleNamespace(
        delete_msg=AsyncMock(),
        get_msg=AsyncMock(return_value={"group_id": 20001, "sender": {"user_id": 10001}, "message": "target"}),
    )
    event = SimpleNamespace(
        self_id=10001,
        group_id=20001,
        user_id=30001,
        reply=SimpleNamespace(message_id=40001),
    )

    await ban.handle_ban_reply(bot, event, {})

    feedback.assert_awaited_once_with(
        bot_id="10001",
        group_id="20001",
        bot_message_id="40001",
        actor_id="30001",
        reason="not_allowed_reply",
    )
    chat_ban.assert_awaited_once()
    bot.delete_msg.assert_awaited_once_with(message_id=40001)
    finish_ack.assert_awaited_once()
    assert events == ["feedback", "ban"]


@pytest.mark.asyncio
@pytest.mark.parametrize("ban_fails", [False, True])
async def test_recalled_ban_handler_applies_llm_negative_feedback_before_chat_ban(monkeypatch, ban_fails) -> None:
    from packages.repeater.handlers import ban

    events: list[str] = []

    async def record_feedback(**_kwargs):
        events.append("feedback")
        return SimpleNamespace(applied=True)

    async def record_ban(*_args) -> bool:
        events.append("ban")
        if ban_fails:
            raise RuntimeError("database unavailable")
        return True

    feedback = AsyncMock(side_effect=record_feedback)
    chat_ban = AsyncMock(side_effect=record_ban)
    finish_ack = AsyncMock()
    monkeypatch.setattr(ban, "apply_llm_negative_feedback_for_bot_message", feedback)
    monkeypatch.setattr(ban.Chat, "ban", chat_ban)
    monkeypatch.setattr(ban, "finish_ban_ack", finish_ack)
    bot = SimpleNamespace(get_msg=AsyncMock(return_value={"message": "target"}))
    event = SimpleNamespace(self_id=10001, group_id=20001, message_id=40001, operator_id=30001)

    await ban.handle_ban_recalled(bot, event, {})

    feedback.assert_awaited_once_with(
        bot_id="10001",
        group_id="20001",
        bot_message_id="40001",
        actor_id="30001",
        reason="admin_recall",
    )
    chat_ban.assert_awaited_once()
    finish_ack.assert_awaited_once()
    assert events == ["feedback", "ban"]


@pytest.mark.asyncio
async def test_reply_feedback_failure_does_not_block_ban(monkeypatch) -> None:
    from packages.repeater.handlers import ban

    feedback = AsyncMock(side_effect=RuntimeError("ledger unavailable"))
    chat_ban = AsyncMock(return_value=False)
    monkeypatch.setattr(ban, "apply_llm_negative_feedback_for_bot_message", feedback)
    monkeypatch.setattr(ban.Chat, "ban", chat_ban)
    finish_ack = AsyncMock()
    monkeypatch.setattr(ban, "finish_ban_ack", finish_ack)
    bot = SimpleNamespace(
        delete_msg=AsyncMock(),
        get_msg=AsyncMock(return_value={"group_id": 20001, "sender": {"user_id": 10001}, "message": "target"}),
    )
    event = SimpleNamespace(
        self_id=10001,
        group_id=20001,
        user_id=30001,
        reply=SimpleNamespace(message_id=40001),
    )

    await ban.handle_ban_reply(bot, event, {})

    finish_ack.assert_awaited_once()
    chat_ban.assert_awaited_once()
    bot.delete_msg.assert_awaited_once_with(message_id=40001)


@pytest.mark.asyncio
async def test_recalled_feedback_failure_does_not_block_ban(monkeypatch) -> None:
    from packages.repeater.handlers import ban

    feedback = AsyncMock(side_effect=RuntimeError("ledger unavailable"))
    chat_ban = AsyncMock(return_value=False)
    finish_ack = AsyncMock()
    monkeypatch.setattr(ban, "apply_llm_negative_feedback_for_bot_message", feedback)
    monkeypatch.setattr(ban.Chat, "ban", chat_ban)
    monkeypatch.setattr(ban, "finish_ban_ack", finish_ack)
    bot = SimpleNamespace(get_msg=AsyncMock(return_value={"message": "target"}))
    event = SimpleNamespace(self_id=10001, group_id=20001, message_id=40001, operator_id=30001)

    await ban.handle_ban_recalled(bot, event, {})

    chat_ban.assert_awaited_once()
    finish_ack.assert_not_awaited()


@pytest.mark.asyncio
async def test_ban_latest_without_reply_does_not_raise(monkeypatch) -> None:
    from packages.repeater.handlers import ban

    chat_ban = AsyncMock(return_value=True)
    finish_ack = AsyncMock()
    monkeypatch.setattr(ban.Chat, "ban", chat_ban)
    monkeypatch.setattr(ban, "finish_ban_ack", finish_ack)
    bot = SimpleNamespace(delete_msg=AsyncMock())
    event = SimpleNamespace(self_id=10001, group_id=20001, user_id=30001, reply=None)

    await ban.handle_ban_latest(bot, event, {})

    bot.delete_msg.assert_not_awaited()
    chat_ban.assert_awaited_once()
    finish_ack.assert_awaited_once()


@pytest.mark.asyncio
async def test_quoted_latest_only_targets_the_quoted_bot() -> None:
    from packages.repeater.handlers import ban

    event = SimpleNamespace(
        self_id=1,
        is_tome=lambda: True,
        get_plaintext=lambda: "不可以发这个",
        reply=SimpleNamespace(sender=SimpleNamespace(user_id=1)),
    )
    assert await ban.is_ban_reply_trigger(event)
    assert not await ban.is_ban_latest_trigger(None, event, {})
    event.reply.sender.user_id = 2
    assert not await ban.is_ban_reply_trigger(event)


@pytest.mark.asyncio
async def test_positive_raw_reply_bypasses_llm():
    from packages.llm_chat.message_runtime_handler import LlmChatDirectHandler

    context = SimpleNamespace(is_to_me=True, command_traffic=False, plain_text="不可以")
    event = SimpleNamespace(raw_message="[CQ:reply,id=42]不可以", reply=None)
    outcome = await LlmChatDirectHandler().handle(context, bot=None, event=event)
    assert outcome.fallback_to_matcher
    assert not outcome.handled


@pytest.mark.asyncio
@pytest.mark.parametrize("applied", [True, False])
async def test_raw_reply_ack_after_recall_failure(monkeypatch, applied):
    from nonebot.adapters.onebot.v11.exception import ActionFailed

    from packages.repeater.handlers import ban

    feedback = AsyncMock(return_value=SimpleNamespace(applied=applied))
    ack = AsyncMock()
    monkeypatch.setattr(ban, "apply_llm_negative_feedback_for_bot_message", feedback)
    monkeypatch.setattr(ban.Chat, "ban", AsyncMock(return_value=False))
    monkeypatch.setattr(ban, "finish_ban_ack", ack)
    bot = SimpleNamespace(
        get_msg=AsyncMock(return_value={"message": "target", "group_id": 2, "sender": {"user_id": 1}}),
        delete_msg=AsyncMock(side_effect=ActionFailed(retcode=100)),
    )
    event = SimpleNamespace(self_id=1, group_id=2, user_id=3, reply=None, raw_message="[CQ:reply,id=-4]不可以")
    await ban.handle_ban_reply(bot, event, {})
    bot.delete_msg.assert_awaited_once_with(message_id=-4)
    assert feedback.await_args.kwargs["bot_message_id"] == "-4"
    assert ack.await_count == int(applied)


@pytest.mark.asyncio
async def test_admin_recall_rule_returns_false_when_operator_lookup_fails() -> None:
    from nonebot.adapters.onebot.v11.exception import ActionFailed

    from packages.repeater.handlers import ban

    lookup_failed = ActionFailed(retcode=100, message="lookup failed")
    bot = SimpleNamespace(get_group_member_info=AsyncMock(side_effect=lookup_failed))
    event = SimpleNamespace(self_id=10001, group_id=20001, user_id=10001, operator_id=30001)

    assert await ban.is_admin_recall_self_msg(bot, event) is False


@pytest.mark.asyncio
async def test_admin_recall_rule_accepts_owner_and_admin_roles() -> None:
    from packages.repeater.handlers import ban

    for role, expected in (("owner", True), ("admin", True), ("member", False)):
        bot = SimpleNamespace(get_group_member_info=AsyncMock(return_value={"role": role}))
        event = SimpleNamespace(self_id=10001, group_id=20001, user_id=10001, operator_id=30001)
        assert await ban.is_admin_recall_self_msg(bot, event) is expected


@pytest.mark.asyncio
async def test_handle_ban_reply_proceeds_when_verified_reply_has_empty_text(monkeypatch) -> None:
    from packages.repeater.handlers import ban

    feedback = AsyncMock(return_value=True)
    chat_ban = AsyncMock(return_value=False)
    finish_ack = AsyncMock()
    monkeypatch.setattr(ban, "apply_llm_negative_feedback_safely", feedback)
    monkeypatch.setattr(ban.Chat, "ban", chat_ban)
    monkeypatch.setattr(ban, "finish_ban_ack", finish_ack)
    bot = SimpleNamespace(
        delete_msg=AsyncMock(),
        get_msg=AsyncMock(return_value={"group_id": 20001, "sender": {"user_id": 10001}, "message": ""}),
    )
    event = SimpleNamespace(
        self_id=10001,
        group_id=20001,
        user_id=30001,
        reply=SimpleNamespace(message_id=40001),
    )

    await ban.handle_ban_reply(bot, event, {})
    bot.delete_msg.assert_awaited_once_with(message_id=40001)
    feedback.assert_awaited_once()
    chat_ban.assert_awaited_once_with(20001, 10001, "", "30001", 40001)
    finish_ack.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(("group", "sender"), [(99, 1), (2, 99), (None, 1), (None, None)])
async def test_resolved_reply_requires_verified_group_and_sender(monkeypatch, group, sender):
    from nonebot.adapters.onebot.v11.exception import NetworkError

    from packages.repeater.handlers import ban

    feedback, chat_ban = AsyncMock(return_value=False), AsyncMock(return_value=False)
    monkeypatch.setattr(ban, "apply_llm_negative_feedback_safely", feedback)
    monkeypatch.setattr(ban.Chat, "ban", chat_ban)
    reply = SimpleNamespace(message_id=4, message="target", sender=SimpleNamespace(user_id=1))
    event = SimpleNamespace(self_id=1, group_id=2, user_id=3, reply=reply)
    payload = {"group_id": group, "sender": {"user_id": sender}, "message": "target"}
    bot = SimpleNamespace(
        get_msg=AsyncMock(side_effect=[payload if sender else NetworkError()]), delete_msg=AsyncMock()
    )
    await ban.handle_ban_reply(bot, event, {})
    bot.delete_msg.assert_not_awaited()
    feedback.assert_not_awaited()
    chat_ban.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (
            [
                {"type": "image", "data": {"file": "photo"}},
                {"type": "text", "data": {"text": "说明"}},
                {"type": "face", "data": {"id": 14}},
            ],
            "[CQ:image,file=photo]说明[CQ:face,id=14]",
        ),
        ("[CQ:image,file=photo]说明", "[CQ:image,file=photo]说明"),
    ],
)
async def test_resolve_ban_reply_raw_accepts_onebot_segments_and_cq_text(message, expected):
    from packages.repeater.handlers import ban

    bot = SimpleNamespace(
        get_msg=AsyncMock(
            return_value={
                "message_id": 40001,
                "group_id": 20001,
                "sender": {"user_id": 10001},
                "message": message,
            }
        )
    )
    event = SimpleNamespace(
        self_id=10001,
        group_id=20001,
        reply=SimpleNamespace(message_id=40001),
        raw_message="",
    )

    target = await ban.resolve_ban_reply_raw(bot, event)

    assert target == ban.BanTarget("verified", 40001, expected)

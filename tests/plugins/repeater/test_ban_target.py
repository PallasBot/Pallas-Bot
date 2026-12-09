from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from nonebot.adapters.onebot.v11 import GroupMessageEvent, Message


@pytest.mark.asyncio
async def test_resolve_ban_reply_raw_uses_reply_payload_when_present():
    from packages.repeater import resolve_ban_reply_raw

    message = MagicMock()
    message.__iter__.return_value = [MagicMock(__str__=lambda _: "目标消息")]
    reply = MagicMock()
    reply.message = message
    event = MagicMock()
    event.reply = reply
    event.raw_message = "[reply:id=1][at:qq=2] 不可以"

    bot = MagicMock()

    assert await resolve_ban_reply_raw(bot, event) == "目标消息"


@pytest.mark.asyncio
@pytest.mark.parametrize("reply_id", [123456, -123456], ids=["positive", "negative"])
async def test_resolve_ban_reply_raw_falls_back_to_get_msg_when_reply_missing(reply_id: int) -> None:
    from packages.repeater import resolve_ban_reply_raw

    event = MagicMock()
    event.reply = None
    event.raw_message = f"[reply:id={reply_id}][at:qq=2] 不可以"

    bot = MagicMock()
    bot.get_msg = AsyncMock(return_value={"message": "退群播报内容"})

    assert await resolve_ban_reply_raw(bot, event) == "退群播报内容"
    bot.get_msg.assert_awaited_once_with(message_id=reply_id)


def _make_group_event(
    *,
    self_id: int = 2927116873,
    body: str = "[reply:id=101092384][at:qq=2927116873] 不可以",
    raw_message: str | None = None,
    to_me: bool = False,
) -> GroupMessageEvent:
    return GroupMessageEvent.model_construct(
        time=1,
        self_id=self_id,
        post_type="message",
        message_type="group",
        sub_type="normal",
        user_id=3023094357,
        group_id=733291779,
        message_id=793696852,
        message=Message(body),
        raw_message=raw_message or body,
        reply=None,
        to_me=to_me,
    )


@pytest.mark.asyncio
async def test_is_ban_reply_trigger_matches_raw_at_self_when_to_me_false():
    from packages.repeater import is_ban_reply_trigger

    event = _make_group_event()

    assert await is_ban_reply_trigger(event) is True


@pytest.mark.asyncio
async def test_is_ban_reply_trigger_accepts_raw_only_negative_reply_but_requires_self_mention():
    from packages.repeater import is_ban_reply_trigger

    event = _make_group_event(
        self_id=10001,
        body="不可以",
        raw_message="[CQ:reply,id=-101][CQ:at,qq=10001] 不可以",
    )
    assert await is_ban_reply_trigger(event) is True

    event.raw_message = "[CQ:reply,id=-101][CQ:at,qq=999] 不可以"
    assert await is_ban_reply_trigger(event) is False


@pytest.mark.asyncio
async def test_raw_negative_ban_command_keeps_group_moderator_cmd_perm_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from packages.repeater.handlers import ban
    from pallas.core.perm import check

    monkeypatch.setattr(
        check,
        "evaluate_acl",
        AsyncMock(return_value=SimpleNamespace(source="none", allow=False)),
    )
    monkeypatch.setattr(
        check,
        "get_cmd_perm_config",
        lambda: SimpleNamespace(command_permission_overrides={"repeater.ban": "group_moderator"}),
    )
    monkeypatch.setattr(check, "SUPERUSER", AsyncMock(return_value=False))
    bot = SimpleNamespace()

    def event(role: str) -> GroupMessageEvent:
        return GroupMessageEvent(
            time=1,
            self_id=10001,
            post_type="message",
            message_type="group",
            sub_type="normal",
            message_id=793696852,
            user_id=30003,
            message=Message("不可以"),
            raw_message="[CQ:reply,id=-101][CQ:at,qq=10001] 不可以",
            font=0,
            sender={
                "user_id": 30003,
                "nickname": "member",
                "card": "",
                "role": role,
            },
            group_id=20002,
        )

    member_event = event("member")
    admin_event = event("admin")
    assert await check.satisfies_command_permission(bot, member_event, "repeater.ban") is False
    assert await check.satisfies_command_permission(bot, admin_event, "repeater.ban") is True
    assert ban.ban_msg.permission is not None

    monkeypatch.setattr(
        check,
        "evaluate_acl",
        AsyncMock(return_value=SimpleNamespace(source="rule", allow=False)),
    )
    assert await ban.ban_msg.permission(bot, admin_event) is False


@pytest.mark.asyncio
async def test_is_ban_latest_trigger_matches_raw_at_self_when_to_me_false():
    from packages.repeater import is_ban_latest_trigger

    event = _make_group_event(
        body="不可以发这个",
        raw_message="[at:qq=2927116873] 不可以发这个",
    )

    assert await is_ban_latest_trigger(MagicMock(), event, {}) is True

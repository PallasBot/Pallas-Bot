from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from nonebot.adapters.onebot.v11 import Message, PrivateMessageEvent
from nonebot.adapters.onebot.v11.event import Reply

from packages.request_handler import commands, runtime
from packages.request_handler.texts import APPROVAL_NOTICE_ACTION_HINT, REQUEST_HANDLER_HELP_HINT


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("00123", "123"),
        ("12345", "12345"),
        ("123456789012345", "123456789012345"),
        ("1234", None),
        ("1234567890123456", None),
        ("00000", None),
        ("12a45", None),
        ("１２３４５", None),
    ],
)
def test_normalize_request_id(raw: str, expected: str | None) -> None:
    assert runtime.normalize_request_id(raw) == expected


@pytest.mark.parametrize(
    ("handler_name", "matcher_name", "action_name"),
    [
        ("handle_approve_friend", "approve_friend_cmd", "approve_friend_by_uid"),
        ("handle_reject_friend", "reject_friend_cmd", "reject_friend_by_uid"),
        ("handle_approve_group", "approve_group_cmd", "approve_group_invite_by_gid"),
        ("handle_reject_group", "reject_group_cmd", "reject_group_invite_by_gid"),
    ],
)
@pytest.mark.asyncio
async def test_number_commands_normalize_leading_zeroes(
    monkeypatch: pytest.MonkeyPatch, handler_name: str, matcher_name: str, action_name: str
) -> None:
    action = AsyncMock(return_value=(True, "ok"))
    monkeypatch.setattr(commands, "satisfies_command_permission", AsyncMock(return_value=True))
    monkeypatch.setattr(commands, action_name, action)
    monkeypatch.setattr(getattr(commands, matcher_name), "finish", AsyncMock())

    await getattr(commands, handler_name)(SimpleNamespace(self_id=1), SimpleNamespace(), Message("00123"))

    action.assert_awaited_once_with(SimpleNamespace(self_id=1), "1", "123")


@pytest.mark.parametrize(
    ("handler_name", "matcher_name", "action_name", "command", "kind"),
    [
        ("handle_approve_friend", "approve_friend_cmd", "approve_friend_by_uid", "同意好友", "QQ号"),
        ("handle_reject_friend", "reject_friend_cmd", "reject_friend_by_uid", "拒绝好友", "QQ号"),
        ("handle_approve_group", "approve_group_cmd", "approve_group_invite_by_gid", "同意入群", "群号"),
        ("handle_reject_group", "reject_group_cmd", "reject_group_invite_by_gid", "拒绝入群", "群号"),
    ],
)
@pytest.mark.asyncio
async def test_number_commands_show_example_for_invalid_ids(
    monkeypatch: pytest.MonkeyPatch,
    handler_name: str,
    matcher_name: str,
    action_name: str,
    command: str,
    kind: str,
) -> None:
    class FinishedError(Exception):
        pass

    finish = AsyncMock(side_effect=FinishedError)
    action = AsyncMock()
    monkeypatch.setattr(commands, "satisfies_command_permission", AsyncMock(return_value=True))
    monkeypatch.setattr(commands, action_name, action)
    monkeypatch.setattr(getattr(commands, matcher_name), "finish", finish)

    with pytest.raises(FinishedError):
        await getattr(commands, handler_name)(SimpleNamespace(self_id=1), SimpleNamespace(), Message("1234"))

    assert f"格式：{command} <{kind}>，例如 {command} 123456" in str(finish.call_args.args[0])
    action.assert_not_awaited()


@pytest.mark.parametrize(
    ("handler_name", "pending_name", "api_method", "approve"),
    [
        ("approve_friend_by_uid", "pending_friend", "set_friend_add_request", True),
        ("reject_friend_by_uid", "pending_friend", "set_friend_add_request", False),
        ("approve_group_invite_by_gid", "pending_group", "set_group_add_request", True),
        ("reject_group_invite_by_gid", "pending_group", "set_group_add_request", False),
    ],
)
@pytest.mark.asyncio
async def test_single_request_api_errors_do_not_leak_details(
    monkeypatch: pytest.MonkeyPatch,
    handler_name: str,
    pending_name: str,
    api_method: str,
    approve: bool,
) -> None:
    requests = (
        {"bot": {"12345": "flag"}}
        if pending_name == "pending_friend"
        else {"bot": {"12345": {"flag": "flag", "user_id": 67890}}}
    )
    monkeypatch.setattr(runtime, pending_name, requests)
    monkeypatch.setattr(runtime, "failure_cleanup_friend", Mock())
    monkeypatch.setattr(runtime, "failure_cleanup_group", Mock())
    monkeypatch.setattr(runtime, "persist_pending_friend", Mock())
    monkeypatch.setattr(runtime, "persist_pending_group", Mock())
    warning = Mock()
    monkeypatch.setattr(runtime, "logger", SimpleNamespace(warning=warning))
    api_call = AsyncMock(side_effect=RuntimeError("internal token details"))
    bot = SimpleNamespace(self_id=1, **{api_method: api_call})

    ok, message = await getattr(runtime, handler_name)(bot, "bot", "12345")

    assert ok is False
    assert message == "操作未成功，请稍后重试。"
    assert "internal token details" not in message
    assert api_call.await_args.kwargs["approve"] is approve
    warning.assert_called_once()
    assert "internal token details" in str(warning.call_args)


@pytest.mark.parametrize(
    ("retcode", "detail", "expected"),
    [
        (120, "private protocol detail", "处理失败：该申请可能已失效或已处理，已从待处理列表移除。"),
        (100, "private protocol detail", "处理失败，已从待处理列表移除，请稍后重试。"),
        (100, "该申请已处理", "处理失败：该申请可能已失效或已处理，已从待处理列表移除。"),
    ],
)
def test_api_failure_message_hides_protocol_details(
    monkeypatch: pytest.MonkeyPatch, retcode: int, detail: str, expected: str
) -> None:
    from nonebot.adapters.onebot.v11 import ActionFailed

    warning = Mock()
    monkeypatch.setattr(runtime, "logger", SimpleNamespace(warning=warning))
    exc = ActionFailed(retcode=retcode, message=detail)
    assert runtime.api_failure_user_message(exc) == expected
    assert detail not in expected
    warning.assert_called_once()
    assert detail in str(warning.call_args)


@pytest.mark.parametrize(
    ("handler_name", "matcher_name", "approve"),
    [
        ("handle_approve_all_friends", "approve_all_friends_cmd", True),
        ("handle_reject_all_friends", "reject_all_friends_cmd", False),
    ],
)
@pytest.mark.asyncio
async def test_bulk_friend_actions_dedupe_pending_and_doubt_requests(
    monkeypatch: pytest.MonkeyPatch, handler_name: str, matcher_name: str, approve: bool
) -> None:
    pending = {"12345": "normal-flag"}
    doubt = {"12345": "doubt-flag"}
    monkeypatch.setattr(commands, "satisfies_command_permission", AsyncMock(return_value=True))
    monkeypatch.setattr(commands, "pending_friend", {"1": pending})
    monkeypatch.setattr(commands, "fetch_doubt_friends", AsyncMock(return_value=doubt))
    monkeypatch.setattr(commands, "cached_doubt_friend", {})
    monkeypatch.setattr(commands, "persist_pending_friend", Mock())
    monkeypatch.setattr(commands, "clear_quick_approve_state", Mock())
    finish = AsyncMock()
    monkeypatch.setattr(getattr(commands, matcher_name), "finish", finish)
    normal_call = AsyncMock()
    doubt_call = AsyncMock()
    bot = SimpleNamespace(
        self_id=1,
        set_friend_add_request=normal_call,
        call_api=doubt_call,
    )

    await getattr(commands, handler_name)(bot, SimpleNamespace())

    normal_call.assert_awaited_once_with(flag="normal-flag", approve=approve)
    doubt_call.assert_not_awaited()
    assert commands.cached_doubt_friend["1"] == doubt
    assert f"已{'同意' if approve else '拒绝'} 1 条好友申请" in str(finish.call_args.args[0])


@pytest.mark.asyncio
async def test_friend_request_notice_includes_action_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    notified = AsyncMock(return_value=True)
    monkeypatch.setattr(commands, "pending_friend", {})
    monkeypatch.setattr(commands, "persist_pending_friend", Mock())
    monkeypatch.setattr(
        commands, "BotConfig", lambda _bot_id: SimpleNamespace(auto_accept_friend=AsyncMock(return_value=False))
    )
    monkeypatch.setattr(commands, "get_nickname", AsyncMock(return_value="申请人"))
    monkeypatch.setattr(commands, "request_handler_plugin_disabled", AsyncMock(return_value=False))
    monkeypatch.setattr(commands, "notify_admins", notified)
    monkeypatch.setattr(commands, "set_last_notified", Mock())

    await commands.handle_friend_request(
        SimpleNamespace(self_id=1),
        SimpleNamespace(user_id=123456, flag="flag", comment=""),
    )

    notice = notified.await_args.args[1]
    assert APPROVAL_NOTICE_ACTION_HINT in notice
    assert notice.index(APPROVAL_NOTICE_ACTION_HINT) < notice.index(REQUEST_HANDLER_HELP_HINT)


@pytest.mark.asyncio
async def test_group_request_notice_includes_action_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    notified = AsyncMock(return_value=True)
    monkeypatch.setattr(commands, "joined_groups", {})
    monkeypatch.setattr(commands, "pending_group", {})
    monkeypatch.setattr(commands, "persist_pending_group", Mock())
    monkeypatch.setattr(
        commands, "GroupConfig", lambda _group_id: SimpleNamespace(is_banned=AsyncMock(return_value=False))
    )
    monkeypatch.setattr(
        commands, "UserConfig", lambda _user_id: SimpleNamespace(is_banned=AsyncMock(return_value=False))
    )
    monkeypatch.setattr(
        commands, "BotConfig", lambda _bot_id: SimpleNamespace(auto_accept_group=AsyncMock(return_value=False))
    )
    monkeypatch.setattr(commands, "user_is_bot_admin", AsyncMock(return_value=False))
    monkeypatch.setattr(commands, "get_nickname", AsyncMock(return_value="邀请人"))
    monkeypatch.setattr(commands, "get_group_name", AsyncMock(return_value="示例群"))
    monkeypatch.setattr(commands, "request_handler_plugin_disabled", AsyncMock(return_value=False))
    monkeypatch.setattr(commands, "notify_admins", notified)
    monkeypatch.setattr(commands, "set_last_notified", Mock())

    await commands.handle_group_request(
        SimpleNamespace(self_id=1),
        SimpleNamespace(
            sub_type="invite",
            group_id=234567,
            user_id=123456,
            flag="flag",
            comment="",
        ),
    )

    notice = notified.await_args.args[1]
    assert APPROVAL_NOTICE_ACTION_HINT in notice
    assert notice.index(APPROVAL_NOTICE_ACTION_HINT) < notice.index(REQUEST_HANDLER_HELP_HINT)


@pytest.mark.asyncio
async def test_expired_approval_reply_is_marked_for_user_feedback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        commands,
        "approval_notice_map",
        {"1": {"42": {"kind": "friend", "target_id": "12345", "ts": 1}}},
    )
    monkeypatch.setattr(commands, "notify_ts_expired", lambda _ts: True)
    monkeypatch.setattr(commands, "persist_approval_notice_map", Mock())
    monkeypatch.setattr(commands, "satisfies_command_permission", AsyncMock(return_value=True))
    reply = Reply(
        time=1,
        message_type="private",
        message_id=42,
        real_id=42,
        sender={"user_id": 7},
        message=Message("[好友申请]\n申请人：申请人（12345）"),
    )
    event = PrivateMessageEvent(
        time=1,
        self_id=1,
        post_type="message",
        sub_type="friend",
        user_id=7,
        message_type="private",
        message_id=43,
        message=Message("同意"),
        original_message=Message("同意"),
        raw_message="同意",
        font=0,
        sender={"user_id": 7},
        reply=reply,
    )
    state: dict = {}

    result = await commands.approval_reply_rule(SimpleNamespace(self_id=1), event, state)

    assert result is True
    assert state["approval_notice_expired"] is True

    finish = AsyncMock()
    monkeypatch.setattr(commands.approval_reply_cmd, "finish", finish)
    await commands.handle_approval_reply(SimpleNamespace(self_id=1), event, state)
    finish.assert_awaited_once_with("这条审批提醒已过期，请重新发送「查看好友申请」或「查看入群申请」查看当前列表。")

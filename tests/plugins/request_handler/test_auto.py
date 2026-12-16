from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from packages.request_handler import auto, commands
from packages.request_handler.runtime import get_group_name


@pytest.mark.asyncio
async def test_limit_command(tmp_path, monkeypatch):
    monkeypatch.setattr(auto, "DATA_DIR", tmp_path)
    monkeypatch.setattr(auto, "plugin_config", lambda: SimpleNamespace(request_handler_friend_daily_limit=5))
    permission = AsyncMock(return_value=True)
    monkeypatch.setattr(commands, "satisfies_command_permission", permission)
    monkeypatch.setattr(commands.set_auto_limit_cmd, "finish", AsyncMock())
    for text, expected in [("好友 0", 0), ("好友 -1", 0), ("好友 8", 8), ("好友 默认", 5)]:
        await commands.handle_set_auto_limit(SimpleNamespace(self_id="1"), None, commands.Message(text))
        assert auto.limit(auto.state_for("1"), "friend") == expected
        assert auto.limit(auto.state_for("2"), "friend") == 5
    permission.return_value = False
    await commands.handle_set_auto_limit(SimpleNamespace(self_id="1"), None, commands.Message("好友 9"))
    assert auto.limit(auto.state_for("1"), "friend") == 5


@pytest.mark.asyncio
@pytest.mark.parametrize("info", [{}, {"group_name": " "}, {"group_name": "123"}])
async def test_group_name_from_invitation_before_join(info):
    bot = SimpleNamespace(
        call_api=AsyncMock(side_effect=[info, {"invited_requests": [{"group_id": "123", "group_name": "测试群"}]}])
    )
    assert await get_group_name(bot, 123) == "测试群"


@pytest.mark.asyncio
async def test_shared_delay_and_separate_daily_limits(tmp_path, monkeypatch):
    bot = SimpleNamespace(self_id="1")
    monkeypatch.setattr(auto, "DATA_DIR", tmp_path)
    monkeypatch.setattr(
        auto,
        "plugin_config",
        lambda: SimpleNamespace(request_handler_friend_daily_limit=1, request_handler_group_daily_limit=1),
    )
    monkeypatch.setattr(auto, "enabled", AsyncMock(return_value=True))
    monkeypatch.setattr(auto, "pending_friend", {"1": {"2": "a", "4": "c"}, "5": {"4": "c"}})
    monkeypatch.setattr(auto, "pending_group", {"1": {"3": {"flag": "b", "user_id": 4}}})
    friend = AsyncMock(return_value=(True, ""))
    group = AsyncMock(return_value=(True, ""))
    monkeypatch.setattr(auto, "approve_friend_by_uid", friend)
    monkeypatch.setattr(auto, "approve_group_invite_by_gid", group)
    now = 1000
    monkeypatch.setattr(auto, "time", lambda: now)
    assert auto.enqueue("1", "friend", "2", "a")
    assert not auto.enqueue("1", "friend", "4", "c")
    assert auto.enqueue("1", "group", "3", "b")
    await auto.process(bot)
    friend.assert_not_awaited()
    now += 601
    await auto.process(bot)
    await auto.process(bot)
    friend.assert_awaited_once()
    group.assert_not_awaited()
    assert not auto.enqueue("1", "friend", "4", "c")
    now += 601
    await auto.process(bot)
    group.assert_awaited_once()
    assert auto.enqueue("5", "friend", "4", "c")
    auto.pending_friend["5"].clear()
    now += 86400
    await auto.process(SimpleNamespace(self_id="5"))
    friend.assert_awaited_once()
    assert auto.enqueue("1", "friend", "4", "c")

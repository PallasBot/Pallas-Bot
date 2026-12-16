from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from packages.request_handler import auto, digest
from packages.request_handler.config import Config


@pytest.mark.asyncio
@pytest.mark.parametrize(("owners", "expected"), [([12, 12], [12]), ([], [34, 56])])
async def test_daily_delivery(tmp_path, monkeypatch, owners, expected):
    bot = SimpleNamespace(self_id="1", send_private_msg=AsyncMock())
    now = datetime(2026, 12, 17, 22, 59)
    monkeypatch.setattr(auto, "DATA_DIR", tmp_path)
    monkeypatch.setattr(auto, "time", lambda: now.timestamp())
    monkeypatch.setattr(auto, "plugin_config", Config)
    monkeypatch.setattr(digest, "get_bot_admins", AsyncMock(return_value=owners))
    monkeypatch.setattr(digest, "superusers", lambda: {34, 56})
    monkeypatch.setattr(digest, "request_handler_plugin_disabled", AsyncMock(return_value=False))
    cfg = Config(request_handler_notify_superusers=False)
    await digest.deliver(bot, cfg, now.replace(hour=23))
    bot.send_private_msg.assert_not_awaited()
    auto.record("1", "friend", True, "小明（123）")
    await digest.deliver(bot, cfg, now)
    bot.send_private_msg.assert_not_awaited()
    now = now.replace(hour=23, minute=0)
    await digest.deliver(bot, cfg, now)
    await digest.deliver(bot, cfg, now)
    assert [call.kwargs["user_id"] for call in bot.send_private_msg.await_args_list] == expected
    assert "小明（123）" in bot.send_private_msg.await_args.kwargs["message"]
    now = now.replace(minute=1)
    auto.record("1", "group", False, "群 789")
    await digest.deliver(bot, cfg, now)
    assert bot.send_private_msg.await_count == len(expected)
    now = now.replace(day=18)
    await digest.deliver(bot, cfg, now)
    text = bot.send_private_msg.await_args.kwargs["message"]
    assert "789" in text and "小明" not in text


@pytest.mark.asyncio
async def test_digest_partial_failure_and_disabled(tmp_path, monkeypatch):
    now = datetime(2026, 12, 17, 23, 0)
    bot = SimpleNamespace(self_id="1", send_private_msg=AsyncMock(side_effect=[None, RuntimeError(), None]))
    monkeypatch.setattr(auto, "DATA_DIR", tmp_path)
    monkeypatch.setattr(auto, "time", lambda: now.timestamp() - 60)
    monkeypatch.setattr(auto, "plugin_config", Config)
    monkeypatch.setattr(digest, "get_bot_admins", AsyncMock(return_value=[]))
    monkeypatch.setattr(digest, "superusers", lambda: {34, 56})
    monkeypatch.setattr(digest, "request_handler_plugin_disabled", AsyncMock(return_value=False))
    auto.record("1", "friend", True, "示例")
    await digest.deliver(bot, Config(request_handler_digest_enabled=False), now)
    bot.send_private_msg.assert_not_awaited()
    await digest.deliver(bot, Config(), now)
    await digest.deliver(bot, Config(), now.replace(minute=1))
    assert bot.send_private_msg.await_count == 2
    await digest.deliver(bot, Config(), now.replace(minute=16))
    assert [call.kwargs["user_id"] for call in bot.send_private_msg.await_args_list] == [34, 56, 56]

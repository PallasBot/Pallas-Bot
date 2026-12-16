from __future__ import annotations

from collections import defaultdict
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nonebot.adapters.onebot.v11 import Message, MessageSegment

from packages.roulette import game
from packages.roulette.player import PlayerList


@pytest.fixture(autouse=True)
def clear_roulette_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(game, "roulette_status", defaultdict(int))
    monkeypatch.setattr(game, "roulette_count", defaultdict(int))
    monkeypatch.setattr(game, "roulette_time", defaultdict(int))
    monkeypatch.setattr(game, "roulette_player", PlayerList())
    monkeypatch.setattr(game, "ban_players", PlayerList())
    monkeypatch.setattr(game, "role_cache", defaultdict(lambda: defaultdict(str)))


def command_event(command: str, target_user_id: int) -> SimpleNamespace:
    return SimpleNamespace(
        self_id=1,
        group_id=100,
        user_id=3,
        message=Message([MessageSegment.text(command), MessageSegment.at(target_user_id)]),
        get_plaintext=lambda: command,
    )


@pytest.mark.asyncio
async def test_rescue_removes_target_from_banned_players(monkeypatch: pytest.MonkeyPatch) -> None:
    bot = SimpleNamespace(call_api=AsyncMock(return_value={"role": "member"}), send=AsyncMock())
    game.ban_players.append(2, 100)
    monkeypatch.setattr(game.random, "random", lambda: 1.0)
    monkeypatch.setattr(game.BotConfig, "drunkenness", AsyncMock(return_value=0))

    await game.rescue_or_judgment_handler(bot, command_event("牛牛救一下", 2))

    assert game.ban_players.get_user_ids(100) == []
    bot.call_api.assert_any_await("set_group_ban", user_id=2, group_id=100, duration=0)


@pytest.mark.asyncio
async def test_judgment_with_unbanned_target_stays_silent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot = SimpleNamespace(call_api=AsyncMock(return_value={"role": "member"}), send=AsyncMock())
    monkeypatch.setattr(game.random, "random", lambda: 1.0)
    monkeypatch.setattr(game.BotConfig, "drunkenness", AsyncMock(return_value=0))
    event = command_event("牛牛补一枪", 2)

    await game.rescue_or_judgment_handler(bot, event)

    bot.call_api.assert_not_awaited()
    bot.send.assert_not_awaited()

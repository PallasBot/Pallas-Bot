from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from packages.roulette import game, service


class Event(SimpleNamespace):
    def get_plaintext(self) -> str:
        return self.plain_text


@pytest.fixture(autouse=True)
def reset_game() -> None:
    game.roulette_status.clear()
    game.roulette_count.clear()
    game.roulette_time.clear()
    game.roulette_player.clear(100)
    game.ban_players.clear(100)


@pytest.mark.asyncio
async def test_start_roulette_preserves_dedup_and_state(monkeypatch: pytest.MonkeyPatch) -> None:
    event = Event(self_id=1, group_id=100, user_id=2, time=123, plain_text="牛牛轮盘")
    send = AsyncMock()
    monkeypatch.setattr(service, "try_claim_group_message_once", AsyncMock(return_value=True))
    monkeypatch.setattr(service.random, "randint", lambda _start, _end: 4)
    monkeypatch.setattr(service, "participate_in_roulette_mode", AsyncMock(return_value=False))
    monkeypatch.setattr(service.GroupConfig, "roulette_mode", AsyncMock(return_value=1))

    await service.start_roulette(event, send)

    assert game.roulette_status[100] == 4
    assert game.roulette_count[100] == 0
    assert game.roulette_player.get_user_ids(100) == [2]
    send.assert_awaited_once()


@pytest.mark.asyncio
async def test_start_roulette_logs_opened_mode_after_sending_invitation(monkeypatch: pytest.MonkeyPatch) -> None:
    event = Event(self_id=1, group_id=100, user_id=2, time=123, plain_text="牛牛轮盘")
    send = AsyncMock()
    log_info = MagicMock()
    monkeypatch.setattr(service, "try_claim_group_message_once", AsyncMock(return_value=True))
    monkeypatch.setattr(service.random, "randint", lambda _start, _end: 4)
    monkeypatch.setattr(service, "participate_in_roulette_mode", AsyncMock(return_value=False))
    monkeypatch.setattr(service.GroupConfig, "roulette_mode", AsyncMock(return_value=1))
    monkeypatch.setattr(service.logger, "info", log_info)

    await service.start_roulette(event, send)

    send.assert_awaited_once()
    assert log_info.call_args.args == (
        "[StartRoulette] Bot [1] opened a mute roulette in group [100] with chamber [4]",
    )


@pytest.mark.asyncio
async def test_start_roulette_does_nothing_when_dedup_claim_is_lost(monkeypatch: pytest.MonkeyPatch) -> None:
    event = Event(self_id=1, group_id=100, user_id=2, time=123, plain_text="牛牛轮盘")
    send = AsyncMock()
    monkeypatch.setattr(service, "try_claim_group_message_once", AsyncMock(return_value=False))

    await service.start_roulette(event, send)

    assert game.roulette_status[100] == 0
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_join_active_roulette_records_player() -> None:
    event = Event(self_id=1, group_id=100, user_id=2, time=123, plain_text="牛牛喝酒")
    game.roulette_status[100] = 3

    await service.join_active_roulette(event)

    assert game.roulette_player.get_user_ids(100) == [2]


@pytest.mark.asyncio
async def test_fire_roulette_schedules_penalty_after_announcing_hit(monkeypatch: pytest.MonkeyPatch) -> None:
    event = Event(self_id=1, group_id=100, user_id=2, time=123, plain_text="牛牛开枪")
    send = AsyncMock()
    penalty = AsyncMock()
    game.roulette_status[100] = 1
    game.roulette_count[100] = 0
    monkeypatch.setattr(service.BotConfig, "drunkenness", AsyncMock(return_value=0))
    monkeypatch.setattr(service.game, "shot", AsyncMock(return_value=penalty))
    penalty_task = await service.prepare_fire_roulette(event, send)

    send.assert_awaited_once()
    assert penalty_task is not None
    penalty.assert_not_awaited()
    penalty_task().close()


@pytest.mark.asyncio
async def test_drunk_fire_announces_peace_when_every_candidate_is_protected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    event = Event(self_id=1, group_id=100, user_id=2, time=123, plain_text="牛牛开枪")
    send = AsyncMock()
    game.roulette_status[100] = 1
    game.roulette_count[100] = 5
    game.roulette_player.append(2, 100)
    monkeypatch.setattr(service.random, "random", lambda: 1.0)
    monkeypatch.setattr(service.random, "randint", lambda _start, _end: 1)
    monkeypatch.setattr(service.BotConfig, "drunkenness", AsyncMock(return_value=1))
    monkeypatch.setattr(service.game, "shot", AsyncMock(return_value=None))

    penalty = await service.prepare_fire_roulette(event, send)

    assert penalty is None
    send.assert_awaited_once_with("听啊，悲鸣停止了。这是幸福的和平到来前的宁静。")

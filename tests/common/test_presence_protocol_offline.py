from __future__ import annotations

import pytest

from pallas.core.platform.shard import presence as mod


@pytest.mark.asyncio
async def test_protocol_offline_only_sets_local_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.core.platform.federate import peer_bots
    from pallas.core.platform.multi_bot import connected_roster

    qq = 111
    shard_calls: list[str] = []
    roster_calls: list[int] = []
    federation_calls: list[int] = []

    def note_disconnected(bot_id: int) -> None:
        roster_calls.append(bot_id)

    async def sync_roster() -> None:
        federation_calls.append(qq)

    monkeypatch.setattr(connected_roster, "_connected_bots", {qq})
    monkeypatch.setattr(connected_roster, "note_disconnected_bot", note_disconnected)
    monkeypatch.setattr(mod, "note_worker_bot_disconnected_sync", lambda **_: shard_calls.append("presence"))
    monkeypatch.setattr(mod, "_mutate_file", lambda *_args, **_kwargs: shard_calls.append("file"))
    monkeypatch.setattr(peer_bots, "sync_federate_peer_bot_roster", sync_roster)
    monkeypatch.setattr("nonebot.get_bots", lambda: pytest.fail("reads Bot connections"))
    mod.clear_protocol_bot_offline_sync(qq=qq)

    try:
        await mod.mark_protocol_bot_offline(qq)

        assert qq in mod._PROTOCOL_OFFLINE_QQS
        assert connected_roster.connected_bot_ids() == {qq}
        assert roster_calls == []
        assert shard_calls == []
        assert federation_calls == []
    finally:
        mod.clear_protocol_bot_offline_sync(qq=qq)

from __future__ import annotations

import pytest

from pallas.core.platform.shard.coord import duel_group as mod


def test_duel_group_lock_is_local_and_exclusive() -> None:
    assert mod.try_begin_duel_group(10086) is True
    assert mod.try_begin_duel_group(10086) is False
    mod.end_duel_group(10086)
    assert mod.try_begin_duel_group(10086) is True


def test_duel_group_lock_releases_local_state():
    mod._local_busy.clear()
    assert mod.try_begin_duel_group(1) is True
    assert mod.try_begin_duel_group(1) is False
    mod.end_duel_group(1)
    assert mod.try_begin_duel_group(1) is True
    mod.end_duel_group(1)


@pytest.mark.asyncio
async def test_reclaim_orphan_duel_group_without_live_duel(monkeypatch) -> None:
    monkeypatch.setattr(mod._LOCK, "orphan_min_age_sec", 0.0)
    monkeypatch.setattr("pallas.core.plugin_coord.duel.get_duel_pair", lambda _group_id: None)

    assert mod.try_begin_duel_group(42) is True
    assert await mod.try_reclaim_orphan_duel_group(42) is True
    assert mod.try_begin_duel_group(42) is True
    mod.end_duel_group(42)


@pytest.mark.asyncio
async def test_reclaim_skips_live_duel(monkeypatch) -> None:
    monkeypatch.setattr(mod._LOCK, "orphan_min_age_sec", 0.0)
    monkeypatch.setattr("pallas.core.plugin_coord.duel.get_duel_pair", lambda _group_id: (100, 200))

    assert mod.try_begin_duel_group(7) is True
    assert await mod.try_reclaim_orphan_duel_group(7) is False
    mod.end_duel_group(7)

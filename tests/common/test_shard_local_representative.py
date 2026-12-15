from __future__ import annotations

from pallas.core.platform.shard.local_representative import (
    is_local_worker_representative,
    local_worker_representative_bot_id,
)


def test_local_worker_representative_bot_id(monkeypatch):
    monkeypatch.setattr(
        "nonebot.get_bots",
        lambda: {"300": object(), "100": object(), "200": object()},
    )
    assert local_worker_representative_bot_id() == 100


def test_is_local_worker_representative(monkeypatch):
    monkeypatch.setattr(
        "nonebot.get_bots",
        lambda: {"300": object(), "100": object()},
    )
    assert is_local_worker_representative(100)
    assert not is_local_worker_representative(300)

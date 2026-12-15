from __future__ import annotations

import pytest


@pytest.mark.asyncio
async def test_sqlite_cleanup_scheduler_is_enabled(monkeypatch) -> None:
    from pallas.product.llm import corpus_cleanup_scheduler as scheduler

    monkeypatch.setattr(scheduler, "corpus_cleanup_scheduled_enabled", lambda: True)
    monkeypatch.setattr(
        "pallas.core.foundation.db.get_db_backend",
        lambda: "sqlite",
    )

    assert scheduler.should_run_corpus_cleanup_scheduler() is True


@pytest.mark.asyncio
async def test_cleanup_scheduler_skips_when_disabled(monkeypatch) -> None:
    from pallas.product.llm import corpus_cleanup_scheduler as scheduler

    monkeypatch.setattr(scheduler, "corpus_cleanup_scheduled_enabled", lambda: False)
    monkeypatch.setattr(
        "pallas.core.foundation.db.get_db_backend",
        lambda: "sqlite",
    )

    assert scheduler.should_run_corpus_cleanup_scheduler() is False

from __future__ import annotations

import pytest


@pytest.mark.asyncio
async def test_sqlite_cleanup_scheduler_reports_that_periodic_cleanup_is_unsupported(monkeypatch) -> None:
    from pallas.product.llm import corpus_cleanup_scheduler as scheduler

    skipped: list[tuple[str, str]] = []
    monkeypatch.setattr(scheduler, "is_sharded_worker", lambda: False)
    monkeypatch.setattr(scheduler, "corpus_cleanup_scheduled_enabled", lambda: True)
    monkeypatch.setattr(
        "pallas.core.foundation.db.get_db_backend",
        lambda: "sqlite",
    )
    monkeypatch.setattr(
        "pallas.core.foundation.db.is_postgresql_backend",
        lambda: False,
    )
    monkeypatch.setattr(
        "pallas.core.foundation.db.is_mongodb_backend",
        lambda: False,
    )
    monkeypatch.setattr(
        scheduler,
        "register_startup_skipped",
        lambda name, reason: skipped.append((name, reason)),
    )

    await scheduler.start_corpus_cleanup_job()

    assert len(skipped) == 1
    assert "SQLite" in skipped[0][1]

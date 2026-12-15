from __future__ import annotations

import pytest


@pytest.mark.asyncio
async def test_database_lifecycle_scheduler_runs_for_sqlite(monkeypatch) -> None:
    from packages.pb_webui import db_lifecycle_scheduler
    from pallas.core.foundation.db import runtime

    called = False

    class Service:
        async def run_enabled_policies(self, *, exclude):
            nonlocal called
            called = True
            assert exclude == frozenset({"image_cache"})
            return []

    monkeypatch.setattr(runtime, "get_db_backend", lambda: "sqlite")
    monkeypatch.setattr(db_lifecycle_scheduler, "get_lifecycle_service", lambda: Service())

    await db_lifecycle_scheduler.run_database_lifecycle_maintenance()

    assert called is True

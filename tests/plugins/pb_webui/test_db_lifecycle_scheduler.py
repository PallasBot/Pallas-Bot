from __future__ import annotations

import pytest


@pytest.mark.asyncio
async def test_database_lifecycle_scheduler_skips_unsupported_sqlite(monkeypatch) -> None:
    from packages.pb_webui import db_lifecycle_scheduler
    from pallas.core.foundation.db import runtime

    called = False

    class Service:
        async def run_enabled_policies(self, *, exclude):
            nonlocal called
            called = True
            return []

    monkeypatch.setattr(runtime, "get_db_backend", lambda: "sqlite")
    monkeypatch.setattr(db_lifecycle_scheduler, "get_lifecycle_service", lambda: Service())

    await db_lifecycle_scheduler.run_database_lifecycle_maintenance()

    assert called is False


def test_sqlite_lifecycle_scheduler_warning_is_rate_limited(monkeypatch) -> None:
    from pallas.core.foundation.db import lifecycle_service, runtime
    from pallas.core.foundation.logging import throttle

    warnings = []
    monkeypatch.setitem(throttle._LAST_EMIT_AT, "db.lifecycle.sqlite_unsupported", 0.0)
    monkeypatch.setattr(runtime, "get_db_backend", lambda: "sqlite")
    monkeypatch.setattr(lifecycle_service.logger, "warning", lambda *args: warnings.append(args))

    assert lifecycle_service.skip_sqlite_lifecycle_maintenance("database cleanup") is True
    assert lifecycle_service.skip_sqlite_lifecycle_maintenance("image cache pruning") is True
    assert len(warnings) == 1


@pytest.mark.asyncio
async def test_both_schedulers_skip_sqlite_without_raising(monkeypatch) -> None:
    from packages.pb_webui import db_lifecycle_scheduler
    from packages.repeater.handlers import scheduler as repeater_scheduler
    from pallas.core.foundation.db import runtime

    calls = []

    async def fail_if_called(*args, **kwargs):
        calls.append((args, kwargs))

    monkeypatch.setattr(runtime, "get_db_backend", lambda: "sqlite")
    monkeypatch.setattr(repeater_scheduler, "repeater_maintenance_runs_on_worker", lambda: True)
    monkeypatch.setattr(repeater_scheduler, "run_lifecycle_dataset_maintenance", fail_if_called)
    monkeypatch.setattr(db_lifecycle_scheduler, "get_lifecycle_service", lambda: None)

    await repeater_scheduler.run_image_cache_prune()
    await db_lifecycle_scheduler.run_database_lifecycle_maintenance()

    assert calls == []

from __future__ import annotations

import pytest


def test_work_job_store_selects_the_configured_database_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.core.platform.work_jobs.mongo_store import MongoWorkJobStore
    from pallas.core.platform.work_jobs.pg_store import PostgresWorkJobStore
    from pallas.core.platform.work_jobs.runtime import build_work_job_store

    monkeypatch.setattr("pallas.core.foundation.db.get_db_backend", lambda: "postgresql")
    assert isinstance(build_work_job_store(), PostgresWorkJobStore)

    monkeypatch.setattr("pallas.core.foundation.db.get_db_backend", lambda: "mongodb")
    assert isinstance(build_work_job_store(), MongoWorkJobStore)


def test_work_job_store_rejects_an_unknown_database_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.core.platform.work_jobs.runtime import build_work_job_store

    monkeypatch.setattr("pallas.core.foundation.db.get_db_backend", lambda: "unknown")
    with pytest.raises(RuntimeError, match="unknown"):
        build_work_job_store()


def test_sqlite_work_job_store_is_available_only_through_internal_backend_injection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pallas.core.platform.work_jobs.runtime import build_work_job_store
    from pallas.core.platform.work_jobs.sqlite_store import SqliteWorkJobStore

    monkeypatch.setattr("pallas.core.foundation.db.get_db_backend", lambda: "sqlite")

    assert isinstance(build_work_job_store(), SqliteWorkJobStore)


def test_sqlite_work_job_store_drops_cross_process_notification_with_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pallas.core.platform.work_jobs.runtime import build_work_job_store

    async def notify() -> None: ...

    monkeypatch.setattr("pallas.core.foundation.db.get_db_backend", lambda: "sqlite")

    with pytest.warns(RuntimeWarning, match="use polling"):
        store = build_work_job_store(notify_completed=notify)

    assert store._notify_completed is None


def test_build_work_job_store_passes_completion_retention_to_pg(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.core.platform.work_jobs.runtime import build_work_job_store

    captured: dict = {}

    class FakeStore:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    async def _notify() -> None: ...

    monkeypatch.setattr("pallas.core.foundation.db.get_db_backend", lambda: "postgresql")
    monkeypatch.setattr("pallas.core.platform.work_jobs.pg_store.PostgresWorkJobStore", FakeStore)

    build_work_job_store(
        completion_retention={"sticker_vision.select": "done"},
        notify_completed=_notify,
    )
    assert captured.get("completion_retention") == {"sticker_vision.select": "done"}
    assert captured.get("notify_completed") is _notify


def test_build_work_job_store_passes_completion_retention_to_mongo(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.core.platform.work_jobs.runtime import build_work_job_store

    captured: dict = {}

    class FakeStore:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr("pallas.core.foundation.db.get_db_backend", lambda: "mongodb")
    monkeypatch.setattr("pallas.core.platform.work_jobs.mongo_store.MongoWorkJobStore", FakeStore)

    build_work_job_store(completion_retention={"sticker_vision.select": "done"})
    assert captured.get("completion_retention") == {"sticker_vision.select": "done"}

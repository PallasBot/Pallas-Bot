from __future__ import annotations

import asyncio
import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from pallas.core.foundation.db.sqlite_storage import dispose_sqlite_storage, init_sqlite_storage
from pallas.core.platform.work_jobs.models import WorkJob
from pallas.core.platform.work_jobs.sqlite_store import SqliteWorkJobStore


@pytest.mark.asyncio
async def test_pending_includes_unregistered_kinds(tmp_path) -> None:
    await init_sqlite_storage(tmp_path / "queue.sqlite3")
    try:
        store = SqliteWorkJobStore()
        await store.enqueue_many([
            WorkJob.create(kind=kind, payload={}, idempotency_key=str(i))
            for i, kind in enumerate(("unknown", "unknown", "live"))
        ])
        await store.claim(owner="worker", lease_sec=60, kinds=frozenset({"live"}))
        stats = await store.stats()
        assert stats["pending"] == 2 and stats["leased"] == 1
        assert stats["queue_by_kind"]["unknown"]["pending"] == 2
        assert stats["queue_by_kind"]["unknown"]["oldest_pending_age_sec"] >= 0
        assert stats["queue_by_kind"]["live"]["oldest_pending_age_sec"] is None
    finally:
        await dispose_sqlite_storage()


@pytest.mark.asyncio
async def test_sqlite_enqueue_many_preserves_duplicate_inputs_and_order(tmp_path) -> None:
    database = tmp_path / "enqueue-many.sqlite3"
    first = WorkJob.create(kind="test", payload={"value": 1}, idempotency_key="duplicate")
    duplicate = WorkJob.create(kind="test", payload={"value": 2}, idempotency_key="duplicate")
    second = WorkJob.create(kind="test", payload={"value": 3}, idempotency_key="second")
    await init_sqlite_storage(database)
    try:
        result = await SqliteWorkJobStore().enqueue_many([first, duplicate, second])
        assert [job.id for job in result] == [first.id, first.id, second.id]
    finally:
        await dispose_sqlite_storage()


@pytest.mark.asyncio
async def test_sqlite_owner_filter_does_not_truncate_fractional_bot_ids(tmp_path) -> None:
    database = tmp_path / "owner-filter.sqlite3"
    fractional = WorkJob.create(
        kind="bot_action.send",
        payload={"bot_qq": 1001.9},
        idempotency_key="fractional-owner",
    )
    exact = WorkJob.create(
        kind="bot_action.send",
        payload={"bot_qq": 1001},
        idempotency_key="exact-owner",
    )
    await init_sqlite_storage(database)
    try:
        store = SqliteWorkJobStore()
        await store.enqueue_many([fractional, exact])

        claimed = await store.claim_many(
            owner="worker",
            lease_sec=30,
            limit=2,
            bot_owner_ids=frozenset({1001}),
        )

        assert [job.id for job in claimed] == [exact.id]
    finally:
        await dispose_sqlite_storage()


@pytest.mark.asyncio
async def test_sqlite_owner_filter_matches_only_canonical_decimal_strings(tmp_path) -> None:
    database = tmp_path / "owner-filter-strings.sqlite3"
    leading_zero = WorkJob.create(
        kind="bot_action.send",
        payload={"bot_qq": "01001"},
        idempotency_key="leading-zero-owner",
    )
    canonical = WorkJob.create(
        kind="bot_action.send",
        payload={"bot_qq": "1001"},
        idempotency_key="canonical-string-owner",
    )
    await init_sqlite_storage(database)
    try:
        store = SqliteWorkJobStore()
        await store.enqueue_many([leading_zero, canonical])

        claimed = await store.claim_many(
            owner="worker",
            lease_sec=30,
            limit=2,
            bot_owner_ids=frozenset({1001}),
        )

        assert [job.id for job in claimed] == [canonical.id]
    finally:
        await dispose_sqlite_storage()


@pytest.mark.asyncio
async def test_sqlite_work_service_uses_polling_without_postgres_notify(tmp_path, monkeypatch) -> None:
    from pallas.core.platform.work_jobs import pg_notify, service

    database = tmp_path / "work-service.sqlite3"
    initialized = asyncio.Event()
    handled = asyncio.Event()
    notify = AsyncMock()

    async def init_injected_sqlite_file() -> None:
        await init_sqlite_storage(database)
        initialized.set()

    async def handle(_job) -> None:
        handled.set()

    monkeypatch.setattr("pallas.core.foundation.db.get_db_backend", lambda: "sqlite")
    monkeypatch.setattr("pallas.core.foundation.db.init_db", init_injected_sqlite_file)
    monkeypatch.setattr(service, "work_aux_concurrency", lambda: 1)
    monkeypatch.setattr(service, "work_handler_timeout_sec", lambda _explicit: None)
    monkeypatch.setattr(pg_notify, "notify_delivery_ready", notify)

    task = asyncio.create_task(service.run_work_service({"sticker_vision.select": handle}))
    try:
        await asyncio.wait_for(initialized.wait(), timeout=5)
        job = WorkJob.create(
            kind="sticker_vision.select",
            payload={"test": True},
            idempotency_key="service-sqlite-runtime",
        )
        await SqliteWorkJobStore().enqueue(job)
        await asyncio.wait_for(handled.wait(), timeout=10)

        deadline = time.monotonic() + 5
        status = None
        while time.monotonic() < deadline:
            with sqlite3.connect(database) as connection:
                row = connection.execute("SELECT status FROM background_job WHERE id = ?", (job.id,)).fetchone()
            status = row[0] if row else None
            if status == "done":
                break
            await asyncio.sleep(0.01)

        assert status == "done"
        notify.assert_not_awaited()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await dispose_sqlite_storage()


@pytest.mark.asyncio
async def test_work_service_initializes_configured_sqlite_backend(tmp_path, monkeypatch) -> None:
    from pallas.core.foundation.db import runtime_storage_ready, sqlite_storage
    from pallas.core.platform.work_jobs.service import run_work_service

    monkeypatch.setattr("pallas.core.foundation.db.get_db_backend", lambda: "sqlite")
    monkeypatch.setattr("pallas.core.foundation.db.runtime.get_db_backend", lambda: "sqlite")
    monkeypatch.setattr(sqlite_storage, "PROJECT_ROOT", tmp_path)

    service = asyncio.create_task(run_work_service({}))
    try:
        for _ in range(100):
            if service.done():
                await service
            if runtime_storage_ready("sqlite"):
                break
            await asyncio.sleep(0.01)
        assert runtime_storage_ready("sqlite")
    finally:
        service.cancel()
        await asyncio.gather(service, return_exceptions=True)
        await dispose_sqlite_storage()


def test_sqlite_bot_and_work_job_claims_are_exclusive_across_processes(tmp_path) -> None:
    database = tmp_path / "multiprocess.sqlite3"
    control = tmp_path / "control"
    control.mkdir()
    repository_root = Path(__file__).resolve().parents[3]

    async def seed() -> None:
        await init_sqlite_storage(database)
        try:
            await SqliteWorkJobStore().enqueue_many([
                WorkJob.create(kind="multiprocess", payload={"index": index}, idempotency_key=f"job-{index}")
                for index in range(4)
            ])
        finally:
            await dispose_sqlite_storage()

    asyncio.run(seed())

    worker = """
import asyncio
import json
import os
import sys
from pathlib import Path

from pallas.core.foundation.db.sqlite_storage import dispose_sqlite_storage, init_sqlite_storage
from pallas.core.platform.work_jobs.sqlite_store import SqliteWorkJobStore

database, control, role = sys.argv[1:]
control = Path(control)
os.environ["PALLAS_BOT_ROLE"] = "unified" if role == "worker-a" else "work"

async def main():
    await init_sqlite_storage(database)
    (control / f"{role}.ready").touch()
    while not (control / "go").exists():
        await asyncio.sleep(0.01)
    jobs = await SqliteWorkJobStore().claim_many(owner=role, lease_sec=20, limit=2)
    (control / f"{role}.json").write_text(json.dumps([job.id for job in jobs]))
    await dispose_sqlite_storage()

asyncio.run(main())
"""

    workers = [
        subprocess.Popen(
            [sys.executable, "-c", worker, str(database), str(control), role],
            cwd=repository_root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for role in ("worker-a", "worker-b")
    ]

    def wait_until(predicate, timeout: float = 20) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.01)
        return predicate()

    try:
        assert wait_until(lambda: all((control / f"{role}.ready").exists() for role in ("worker-a", "worker-b")))
        (control / "go").touch()
        outputs = [process.communicate(timeout=20) for process in workers]
        assert [process.returncode for process in workers] == [0, 0], outputs
    finally:
        (control / "go").touch()
        for process in workers:
            if process.poll() is None:
                process.kill()
                process.communicate()

    claims = [
        job_id for role in ("worker-a", "worker-b") for job_id in json.loads((control / f"{role}.json").read_text())
    ]
    assert len(claims) == len(set(claims)) == 4

    async def check_claims() -> None:
        await init_sqlite_storage(database)
        try:
            stats = await SqliteWorkJobStore().stats()
            assert stats["leased"] == 4
            with sqlite3.connect(database) as connection:
                attempts = connection.execute("SELECT attempts FROM background_job").fetchall()
            assert attempts == [(1,), (1,), (1,), (1,)]
        finally:
            await dispose_sqlite_storage()

    asyncio.run(check_claims())


def test_sqlite_crashed_worker_lease_is_reclaimed_with_a_new_fencing_token(tmp_path) -> None:
    database = tmp_path / "crashed-worker.sqlite3"
    claim_path = tmp_path / "crashed-claim.json"
    repository_root = Path(__file__).resolve().parents[3]
    job = WorkJob.create(kind="crash-recovery", payload={}, idempotency_key="crash-recovery-job")

    async def seed() -> None:
        await init_sqlite_storage(database)
        try:
            await SqliteWorkJobStore().enqueue(job)
        finally:
            await dispose_sqlite_storage()

    asyncio.run(seed())

    crashed_worker = """
import asyncio
import json
import os
import sys
from pathlib import Path

from pallas.core.foundation.db.sqlite_storage import init_sqlite_storage
from pallas.core.platform.work_jobs.sqlite_store import SqliteWorkJobStore

database, claim_path = sys.argv[1:]

async def main():
    await init_sqlite_storage(database)
    job = await SqliteWorkJobStore().claim(owner="crashed-worker", lease_sec=2)
    Path(claim_path).write_text(json.dumps({
        "id": job.id,
        "lease_id": job.lease_id,
        "attempts": job.attempts,
    }))
    os._exit(0)

asyncio.run(main())
"""
    result = subprocess.run(
        [sys.executable, "-c", crashed_worker, str(database), str(claim_path)],
        cwd=repository_root,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    crashed_claim = json.loads(claim_path.read_text())
    assert crashed_claim["id"] == job.id
    assert crashed_claim["attempts"] == 1

    async def before_expiry() -> None:
        await init_sqlite_storage(database)
        try:
            assert await SqliteWorkJobStore().claim(owner="premature", lease_sec=5) is None
        finally:
            await dispose_sqlite_storage()

    asyncio.run(before_expiry())

    with sqlite3.connect(database) as connection:
        status, owner, lease_id, leased_until = connection.execute(
            "SELECT status, lease_owner, lease_id, leased_until FROM background_job WHERE id = ?",
            (job.id,),
        ).fetchone()
    assert (status, owner, lease_id) == ("leased", "crashed-worker", crashed_claim["lease_id"])
    assert leased_until > time.time()
    time.sleep(max(0.0, leased_until - time.time() + 0.05))

    async def recover() -> None:
        await init_sqlite_storage(database)
        try:
            store = SqliteWorkJobStore()
            reclaimed = await store.claim(owner="recovery", lease_sec=5)
            assert reclaimed is not None
            assert reclaimed.id == job.id
            assert reclaimed.attempts == 2
            assert reclaimed.lease_id != crashed_claim["lease_id"]
            assert not await store.complete(
                job_id=job.id,
                owner="crashed-worker",
                lease_id=crashed_claim["lease_id"],
            )
            assert await store.complete(job_id=job.id, owner="recovery", lease_id=reclaimed.lease_id or "")
        finally:
            await dispose_sqlite_storage()

    asyncio.run(recover())

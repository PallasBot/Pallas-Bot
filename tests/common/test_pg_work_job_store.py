from __future__ import annotations

import asyncio
import time

import pytest


@pytest.mark.asyncio
async def test_requeue_terminal_is_single_flight_for_concurrent_postgres_producers(pg_engine) -> None:
    from pallas.core.platform.work_jobs.models import WorkJob
    from pallas.core.platform.work_jobs.pg_store import PostgresWorkJobStore

    store = PostgresWorkJobStore()

    def new_job() -> WorkJob:
        return WorkJob.create(kind="sticker.label.visual", payload={}, idempotency_key="label:concurrent:1")

    first, second = await asyncio.gather(store.requeue_terminal(new_job()), store.requeue_terminal(new_job()))

    assert first[0].id == second[0].id
    assert sorted((first[1], second[1])) == [False, True]
    claimed = await store.claim(owner="worker", lease_sec=30)
    assert claimed is not None
    assert await store.claim(owner="other", lease_sec=30) is None
    assert await store.complete(job_id=claimed.id, owner="worker", lease_id=claimed.lease_id or "")

    reactivated, competing = await asyncio.gather(store.requeue_terminal(new_job()), store.requeue_terminal(new_job()))

    assert reactivated[0].id == competing[0].id == first[0].id
    assert sorted((reactivated[1], competing[1])) == [False, True]


@pytest.mark.asyncio
async def test_work_lane_rechecks_kind_after_initially_unexpired_lease(pg_engine, monkeypatch) -> None:
    from sqlalchemy import update

    from pallas.core.foundation.db.repository_pg import BackgroundJobRow, get_session
    from pallas.core.platform.work_jobs import pg_store, service
    from pallas.core.platform.work_jobs.models import WorkJob
    from pallas.core.platform.work_jobs.pg_store import PostgresWorkJobStore
    from pallas.core.platform.work_jobs.worker import WorkJobWorker

    kind = "lane.expiring"
    store = PostgresWorkJobStore()
    job = WorkJob.create(kind=kind, payload={}, idempotency_key="lane:expiring-lease")
    await store.enqueue(job)
    async with get_session() as session:
        await session.execute(
            update(BackgroundJobRow)
            .where(BackgroundJobRow.id == job.id)
            .values(
                status="leased",
                lease_owner="previous-owner",
                lease_id="previous-lease",
                leased_until=time.time() + 30,
            )
        )
        await session.commit()

    empty_claim = asyncio.Event()
    completed = asyncio.Event()
    original_load = pg_store.load_claim_rows

    async def observe_empty_claim(session, row_model, **kwargs):
        rows = await original_load(session, row_model, **kwargs)
        if kwargs.get("kinds") == frozenset({kind}) and not rows:
            empty_claim.set()
        return rows

    monkeypatch.setattr(pg_store, "load_claim_rows", observe_empty_claim)
    monkeypatch.setattr(service, "_IDLE_BACKOFF_BASE_SEC", 0.01)
    monkeypatch.setattr(service, "_IDLE_BACKOFF_MAX_SEC", 0.02)
    lease_expires_at = 0.0
    handler_started_at = 0.0

    async def handler(_payload):
        nonlocal handler_started_at
        handler_started_at = time.time()

    worker = WorkJobWorker(store=store, owner="lane-worker", handlers={kind: handler}, kinds=frozenset({kind}))
    run_once = worker.run_once_for_kind

    async def observe_completion(selected_kind: str) -> bool:
        result = await run_once(selected_kind)
        if result:
            completed.set()
        return result

    worker.run_once_for_kind = observe_completion
    task = asyncio.create_task(service.run_work_lane_consumer(worker, kinds=frozenset({kind})))
    try:
        await asyncio.wait_for(empty_claim.wait(), timeout=2)
        lease_expires_at = time.time() + 0.05
        async with get_session() as session:
            await session.execute(
                update(BackgroundJobRow).where(BackgroundJobRow.id == job.id).values(leased_until=lease_expires_at)
            )
            await session.commit()
        await asyncio.wait_for(completed.wait(), timeout=1)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert handler_started_at >= lease_expires_at


@pytest.mark.asyncio
async def test_work_lane_cools_down_timed_out_kind_and_continues_other_kind(pg_engine, monkeypatch) -> None:
    from sqlalchemy import select, text

    from pallas.core.foundation.db.repository_pg import BackgroundJobRow, get_session
    from pallas.core.platform.work_jobs import pg_store, service
    from pallas.core.platform.work_jobs.models import WorkJob
    from pallas.core.platform.work_jobs.pg_store import PostgresWorkJobStore
    from pallas.core.platform.work_jobs.worker import WorkJobWorker

    slow_kind = "a.slow"
    ready_kind = "z.ready"
    store = PostgresWorkJobStore()
    await store.enqueue(WorkJob.create(kind=slow_kind, payload={"kind": slow_kind}, idempotency_key="lane:slow"))
    await store.enqueue(WorkJob.create(kind=ready_kind, payload={"kind": ready_kind}, idempotency_key="lane:ready"))
    monkeypatch.setattr(pg_store, "claim_statement_timeout_ms", lambda: 500)
    monkeypatch.setattr(service, "_CLAIM_TIMEOUT_COOLDOWN_SEC", 1.0)
    original_load = pg_store.load_claim_rows
    slow_attempts = []
    ready_completed = asyncio.Event()

    async def delay_slow_kind(session, row_model, **kwargs):
        if kwargs.get("kinds") == frozenset({slow_kind}):
            slow_attempts.append(time.monotonic())
            await session.execute(text("SELECT pg_sleep(2)"))
        return await original_load(session, row_model, **kwargs)

    monkeypatch.setattr(pg_store, "load_claim_rows", delay_slow_kind)

    async def handler(payload):
        if payload.get("kind") == ready_kind:
            ready_completed.set()

    worker = WorkJobWorker(
        store=store,
        owner="lane-worker",
        handlers={slow_kind: handler, ready_kind: handler},
        kinds=frozenset({slow_kind, ready_kind}),
    )
    task = asyncio.create_task(service.run_work_lane_consumer(worker, kinds=frozenset({slow_kind, ready_kind})))
    try:
        await asyncio.wait_for(ready_completed.wait(), timeout=3)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async with get_session() as session:
        pending = (await session.execute(select(BackgroundJobRow.id).where(BackgroundJobRow.kind == slow_kind))).all()

    assert len(slow_attempts) == 1
    assert len(pending) == 1


@pytest.mark.asyncio
async def test_claim_statement_uses_partial_index_for_asyncpg_generic_and_custom_plans(pg_engine) -> None:
    import json
    import time

    import asyncpg
    from sqlalchemy import text

    from pallas.core.foundation.db.repository_pg import BackgroundJobRow
    from pallas.core.platform.work_jobs.pg_store import build_claim_statement

    kind = "plan.claim"
    now = time.time()
    async with pg_engine.begin() as conn:
        await conn.execute(
            text(
                """
                INSERT INTO background_job
                    (id, kind, payload, idempotency_key, status, attempts,
                     available_at, created_at, finished_at)
                SELECT 'plan-done-' || n, 'history', '{}'::jsonb, 'plan-done:' || n,
                       'done', 0, 0, n, :finished_at
                FROM generate_series(1, 20000) AS n
                """
            ),
            {"finished_at": now},
        )
        await conn.execute(
            text(
                """
                INSERT INTO background_job
                    (id, kind, payload, idempotency_key, status, attempts,
                     available_at, created_at)
                SELECT 'plan-pending-' || n, :kind, '{}'::jsonb, 'plan-pending:' || n,
                       'pending', 0, :available_at, :created_at + n
                FROM generate_series(1, 1000) AS n
                """
            ),
            {"kind": kind, "available_at": now - 1, "created_at": now},
        )
        await conn.execute(text("ANALYZE background_job"))

    statement = build_claim_statement(
        BackgroundJobRow,
        now=now,
        limit=1,
        kinds=frozenset({kind}),
    )
    compiled = statement.compile(dialect=pg_engine.sync_engine.dialect, compile_kwargs={"render_postcompile": True})
    parameters = [compiled.params[name] for name in compiled.positiontup]
    connection = await asyncpg.connect(pg_engine.url.set(drivername="postgresql").render_as_string(hide_password=False))
    try:
        await connection.execute(f"PREPARE work_job_claim AS {compiled.string}")
        sql_parameters = []
        for value in parameters:
            if isinstance(value, str):
                sql_parameters.append("'" + value.replace("'", "''") + "'")
            elif value is None:
                sql_parameters.append("NULL")
            else:
                sql_parameters.append(str(value))
        execute_args = ", ".join(sql_parameters)

        async def plan_for_mode(mode: str) -> tuple[set[str], str]:
            await connection.execute(f"SET plan_cache_mode = '{mode}'")
            raw_plan = await connection.fetchval(
                f"EXPLAIN (FORMAT JSON, VERBOSE) EXECUTE work_job_claim({execute_args})"
            )
            plan = json.loads(raw_plan)
            plan_text = json.dumps(plan)
            nodes = [plan[0]["Plan"]]
            index_names = set()
            while nodes:
                node = nodes.pop()
                if index_name := node.get("Index Name"):
                    index_names.add(index_name)
                nodes.extend(node.get("Plans", ()))
            return index_names, plan_text

        generic_indexes, generic_plan = await plan_for_mode("force_generic_plan")
        custom_indexes, custom_plan = await plan_for_mode("force_custom_plan")
    finally:
        await connection.close()

    partial_indexes = {"ix_background_job_pending_claim", "ix_background_job_active_kind_created"}
    assert generic_indexes & partial_indexes, f"asyncpg generic plan used {generic_indexes}"
    assert custom_indexes & partial_indexes, f"asyncpg custom plan used {custom_indexes}"
    assert "$1" in generic_plan
    assert "$1" not in custom_plan
    assert "status = 'pending'" in compiled.string
    assert "status = 'leased'" in compiled.string

from __future__ import annotations

import asyncio
import time

import pytest


@pytest.mark.asyncio
async def test_queue_stats_include_all_pending_kinds(pg_engine) -> None:
    from pallas.core.platform.work_jobs.models import WorkJob
    from pallas.core.platform.work_jobs.pg_store import PostgresWorkJobStore

    store = PostgresWorkJobStore()
    await store.enqueue_many([WorkJob.create(kind=k, payload={}, idempotency_key=k) for k in ("a", "b")])
    stats = await store.stats()
    assert stats["pending"] == 2
    assert set(stats["queue_by_kind"]) == {"a", "b"}


@pytest.mark.asyncio
async def test_retained_complete_many_rejects_stale_lease_id_for_same_owner(pg_engine) -> None:
    import uuid

    from sqlalchemy import select, update

    from pallas.core.foundation.db.repository_pg import BackgroundJobRow, get_session
    from pallas.core.platform.work_jobs.models import WorkJob
    from pallas.core.platform.work_jobs.pg_store import PostgresWorkJobStore

    kind = "sticker_vision.select"
    owner = "same-owner"
    store = PostgresWorkJobStore(completion_retention={kind: "done"})
    job = WorkJob.create(kind=kind, payload={}, idempotency_key=f"retained-stale-lease:{uuid.uuid4().hex}")
    await store.enqueue(job)

    old_lease = (await store.claim_many(owner=owner, lease_sec=30, limit=1, kinds=frozenset({kind})))[0]
    async with get_session() as session:
        await session.execute(
            update(BackgroundJobRow).where(BackgroundJobRow.id == job.id).values(leased_until=time.time() - 1)
        )
        await session.commit()
    new_lease = (await store.claim_many(owner=owner, lease_sec=30, limit=1, kinds=frozenset({kind})))[0]
    assert old_lease.lease_id != new_lease.lease_id

    assert not await store.renew(
        job_id=job.id,
        owner=owner,
        lease_id=old_lease.lease_id or "",
        lease_sec=30,
    )
    stale_ack_count = await store.complete_many(jobs=[old_lease], owner=owner)
    assert stale_ack_count == 0
    assert not await store.complete(job_id=job.id, owner=owner, lease_id=old_lease.lease_id or "")
    async with get_session() as session:
        current = (
            await session.execute(
                select(
                    BackgroundJobRow.status,
                    BackgroundJobRow.lease_owner,
                    BackgroundJobRow.lease_id,
                    BackgroundJobRow.finished_at,
                ).where(BackgroundJobRow.id == job.id)
            )
        ).one()
    assert current.status == "leased"
    assert current.lease_owner == owner
    assert current.lease_id == new_lease.lease_id
    assert current.finished_at is None

    assert await store.complete_many(jobs=[new_lease], owner=owner) == 1
    async with get_session() as session:
        completed = (
            await session.execute(
                select(
                    BackgroundJobRow.status,
                    BackgroundJobRow.lease_id,
                    BackgroundJobRow.finished_at,
                ).where(BackgroundJobRow.id == job.id)
            )
        ).one()
    assert completed.status == "done"
    assert completed.lease_id is None
    assert completed.finished_at is not None


@pytest.mark.asyncio
async def test_retained_complete_rechecks_lease_token_after_select(pg_engine, monkeypatch) -> None:
    from sqlalchemy import select, update
    from sqlalchemy.ext.asyncio import AsyncSession

    from pallas.core.foundation.db.repository_pg import BackgroundJobRow, get_session
    from pallas.core.platform.work_jobs.models import WorkJob
    from pallas.core.platform.work_jobs.pg_store import PostgresWorkJobStore

    kind = "sticker_vision.select"
    owner = "same-owner"
    notification_count = 0

    async def notify_completed() -> None:
        nonlocal notification_count
        notification_count += 1

    store = PostgresWorkJobStore(
        completion_retention={kind: "done"},
        notify_completed=notify_completed,
    )
    job = WorkJob.create(kind=kind, payload={}, idempotency_key="retained-single-complete-race")
    await store.enqueue(job)
    old_lease = (await store.claim_many(owner=owner, lease_sec=30, limit=1, kinds=frozenset({kind})))[0]

    select_executed = asyncio.Event()
    allow_update = asyncio.Event()
    complete_task: asyncio.Task[bool] | None = None
    original_execute = AsyncSession.execute

    async def gate_after_select(self, statement, *args, **kwargs):
        result = await original_execute(self, statement, *args, **kwargs)
        if asyncio.current_task() is complete_task and getattr(statement, "is_select", False):
            select_executed.set()
            await allow_update.wait()
        return result

    monkeypatch.setattr(AsyncSession, "execute", gate_after_select)
    complete_task = asyncio.create_task(store.complete(job_id=job.id, owner=owner, lease_id=old_lease.lease_id or ""))
    try:
        await asyncio.wait_for(select_executed.wait(), timeout=2)
        async with get_session() as session:
            await session.execute(
                update(BackgroundJobRow).where(BackgroundJobRow.id == job.id).values(leased_until=time.time() - 1)
            )
            await session.commit()
        new_lease = (await store.claim_many(owner=owner, lease_sec=30, limit=1, kinds=frozenset({kind})))[0]
        assert new_lease.lease_id != old_lease.lease_id
        allow_update.set()

        assert await asyncio.wait_for(complete_task, timeout=2) is False
        assert notification_count == 0
        async with get_session() as session:
            current = (
                await session.execute(
                    select(
                        BackgroundJobRow.status,
                        BackgroundJobRow.lease_owner,
                        BackgroundJobRow.lease_id,
                        BackgroundJobRow.finished_at,
                    ).where(BackgroundJobRow.id == job.id)
                )
            ).one()
        assert current.status == "leased"
        assert current.lease_owner == owner
        assert current.lease_id == new_lease.lease_id
        assert current.finished_at is None

        assert await store.complete(job_id=job.id, owner=owner, lease_id=new_lease.lease_id or "")
        assert notification_count == 1
    finally:
        allow_update.set()
        if complete_task is not None and not complete_task.done():
            complete_task.cancel()
        if complete_task is not None:
            await asyncio.gather(complete_task, return_exceptions=True)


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

    assert reactivated[0].id == competing[0].id
    assert reactivated[0].id != first[0].id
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

    async def observe_completion(selected_kind: str, *, max_jobs: int | None = None) -> bool:
        result = await run_once(selected_kind, max_jobs=max_jobs)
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
async def test_work_service_ack_failure_does_not_pause_sibling_slots_or_ack_job(pg_engine, monkeypatch) -> None:
    import time
    import uuid

    from sqlalchemy import select, text

    from pallas.core.foundation.db.repository_pg import BackgroundJobRow, get_session
    from pallas.core.platform.work_jobs import service
    from pallas.core.platform.work_jobs.models import WorkJob
    from pallas.core.platform.work_jobs.pg_store import PostgresWorkJobStore

    ack_kind = "a.ack_failure"
    ready_kind = "b.frontline"
    slow_kind = "z.slow_tail"
    ack_job = WorkJob.create(kind=ack_kind, payload={}, idempotency_key=f"ack:{uuid.uuid4().hex}")
    store = PostgresWorkJobStore()
    await store.enqueue(ack_job)
    await store.enqueue(WorkJob.create(kind=slow_kind, payload={}, idempotency_key=f"slow:{uuid.uuid4().hex}"))

    schema = f"work_ack_failure_{uuid.uuid4().hex}"
    sequence = "ack_failure_once"
    function = "fail_first_ack_delete"
    trigger = f"work_ack_failure_{uuid.uuid4().hex}"
    async with pg_engine.begin() as connection:
        await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        await connection.execute(text(f'CREATE SEQUENCE "{schema}"."{sequence}"'))
        await connection.execute(
            text(
                f"""
                CREATE FUNCTION "{schema}"."{function}"() RETURNS trigger
                LANGUAGE plpgsql AS $$
                BEGIN
                    IF OLD.id = '{ack_job.id}'
                       AND nextval('"{schema}"."{sequence}"'::regclass) = 1 THEN
                        RAISE EXCEPTION 'injected transient ACK failure' USING ERRCODE = '40001';
                    END IF;
                    RETURN OLD;
                END;
                $$
                """
            )
        )
        await connection.execute(
            text(
                f'CREATE TRIGGER "{trigger}" BEFORE DELETE ON background_job '
                f'FOR EACH ROW EXECUTE FUNCTION "{schema}"."{function}"()'
            )
        )

    ack_handler_calls = 0
    ack_io_failed = asyncio.Event()
    processing_error_logged = asyncio.Event()
    slow_started = asyncio.Event()
    release_slow = asyncio.Event()
    slow_cancelled = asyncio.Event()
    ready_started = asyncio.Event()
    ready_completed = asyncio.Event()
    publisher_started = asyncio.Event()
    publisher_cancelled = asyncio.Event()
    complete_many = store.complete_many

    async def fail_observer(*, jobs, owner):
        try:
            result = await complete_many(jobs=jobs, owner=owner)
        except Exception:
            ack_io_failed.set()
            raise
        if any(job.kind == ready_kind for job in jobs):
            ready_completed.set()
        return result

    store.complete_many = fail_observer

    async def ack_handler(_payload):
        nonlocal ack_handler_calls
        ack_handler_calls += 1

    async def slow_handler(_payload):
        slow_started.set()
        try:
            await release_slow.wait()
        except asyncio.CancelledError:
            slow_cancelled.set()
            raise

    async def ready_handler(_payload):
        ready_started.set()

    async def init_db():
        return None

    async def status_publisher(_store, **_kwargs):
        publisher_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            publisher_cancelled.set()
            raise

    def record_processing_error(kind, error):
        assert kind == ack_kind
        assert "injected transient ACK failure" in str(error)
        processing_error_logged.set()

    monkeypatch.setattr("pallas.core.foundation.db.init_db", init_db)
    monkeypatch.setattr("pallas.core.foundation.db.is_postgresql_backend", lambda: True)
    monkeypatch.setattr(service, "build_work_job_store", lambda **_kwargs: store)
    monkeypatch.setattr(service, "work_aux_concurrency", lambda: 3)
    monkeypatch.setattr(service, "work_handler_timeout_sec", lambda value: value)
    monkeypatch.setattr(service, "run_work_status_publisher", status_publisher)
    monkeypatch.setattr(service, "log_work_lane_processing_error", record_processing_error)
    monkeypatch.setattr(service, "_IDLE_BACKOFF_BASE_SEC", 0.01)
    monkeypatch.setattr(service, "_IDLE_BACKOFF_MAX_SEC", 0.02)

    task = asyncio.create_task(
        service.run_work_service(
            {ack_kind: ack_handler, ready_kind: ready_handler, slow_kind: slow_handler},
            handler_timeout_sec=60,
        )
    )
    try:
        await asyncio.wait_for(
            asyncio.gather(ack_io_failed.wait(), slow_started.wait(), publisher_started.wait()),
            timeout=2,
        )
        await asyncio.wait_for(processing_error_logged.wait(), timeout=0.5)
        assert not slow_cancelled.is_set()

        async with get_session() as session:
            failed_ack = (
                await session.execute(
                    select(
                        BackgroundJobRow.status,
                        BackgroundJobRow.finished_at,
                        BackgroundJobRow.leased_until,
                    ).where(BackgroundJobRow.id == ack_job.id)
                )
            ).one()
        assert failed_ack.status == "leased"
        assert failed_ack.finished_at is None
        assert failed_ack.leased_until > time.time()
        assert await store.claim_many(owner="probe", lease_sec=60, limit=1, kinds=frozenset({ack_kind})) == []

        await store.enqueue(WorkJob.create(kind=ready_kind, payload={}, idempotency_key=f"ready:{uuid.uuid4().hex}"))
        await asyncio.wait_for(ready_started.wait(), timeout=1)
        await asyncio.wait_for(ready_completed.wait(), timeout=1)
        assert not task.done()
        assert not slow_cancelled.is_set()
        assert not publisher_cancelled.is_set()
        assert ack_handler_calls == 1
    finally:
        release_slow.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        async with pg_engine.begin() as connection:
            await connection.execute(text(f'DROP TRIGGER IF EXISTS "{trigger}" ON background_job'))
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))


@pytest.mark.asyncio
async def test_work_lane_late_success_preserves_newer_empty_backoff(pg_engine, monkeypatch) -> None:
    import contextvars

    from pallas.core.platform.work_jobs import pg_store, service
    from pallas.core.platform.work_jobs.models import WorkJob
    from pallas.core.platform.work_jobs.pg_store import PostgresWorkJobStore
    from pallas.core.platform.work_jobs.worker import WorkJobWorker

    kind = "lane.empty_race"
    store = PostgresWorkJobStore()
    await store.enqueue(WorkJob.create(kind=kind, payload={}, idempotency_key="lane:empty-race"))
    backoff_sec = 1.0
    monkeypatch.setattr(service, "_IDLE_BACKOFF_BASE_SEC", backoff_sec)
    monkeypatch.setattr(service, "_IDLE_BACKOFF_MAX_SEC", backoff_sec)

    slow_started = asyncio.Event()
    release_slow = asyncio.Event()
    ack_completed = asyncio.Event()
    empty_backoff_applied = asyncio.Event()
    next_claim_started = asyncio.Event()
    empty_claim_times: list[float] = []
    claim_times: list[float] = []
    ack_completed_times: list[float] = []
    second_query_after_first_claim: list[bool] = []
    loop = asyncio.get_running_loop()
    poll_generation = contextvars.ContextVar("test_work_lane_poll_generation", default=0)
    created_polls = 0
    original_create_task = asyncio.create_task
    original_load = pg_store.load_claim_rows
    original_complete_many = store.complete_many
    original_idle_backoff = service.idle_backoff_seconds

    def tag_lane_poll(coro, *, name=None, context=None):
        nonlocal created_polls
        if name and name.startswith("work_aux_lane_poll:"):
            created_polls += 1
            poll_context = contextvars.copy_context() if context is None else context.copy()
            poll_context.run(poll_generation.set, created_polls)
            context = poll_context
        return original_create_task(coro, name=name, context=context)

    async def observe_claim(session, row_model, **kwargs):
        claim_index = len(claim_times) + 1
        claim_times.append(loop.time())
        if claim_index == 3:
            next_claim_started.set()
        if poll_generation.get() == 2:
            second_query_after_first_claim.append(slow_started.is_set())
        rows = await original_load(session, row_model, **kwargs)
        if not rows:
            empty_claim_times.append(loop.time())
        return rows

    async def observe_complete_many(*, jobs, owner):
        result = await original_complete_many(jobs=jobs, owner=owner)
        ack_completed_times.append(loop.time())
        ack_completed.set()
        return result

    def observe_idle_backoff(idle_rounds):
        empty_backoff_applied.set()
        return original_idle_backoff(idle_rounds)

    monkeypatch.setattr(pg_store, "load_claim_rows", observe_claim)
    monkeypatch.setattr(service, "idle_backoff_seconds", observe_idle_backoff)
    monkeypatch.setattr(service.asyncio, "create_task", tag_lane_poll)
    store.complete_many = observe_complete_many

    async def slow_handler(_payload):
        slow_started.set()
        await release_slow.wait()

    worker = WorkJobWorker(store=store, owner="empty-race", handlers={kind: slow_handler}, batch_size=2)
    original_run_once_for_kind = worker.run_once_for_kind

    async def gate_second_poll(selected_kind: str, *, max_jobs: int | None = None) -> bool:
        if poll_generation.get() == 2:
            await slow_started.wait()
        return await original_run_once_for_kind(selected_kind, max_jobs=max_jobs)

    worker.run_once_for_kind = gate_second_poll
    task = asyncio.create_task(service.run_work_lane_consumer(worker, kinds=frozenset({kind})))
    try:
        await asyncio.wait_for(slow_started.wait(), timeout=2)
        await asyncio.wait_for(empty_backoff_applied.wait(), timeout=2)
        assert len(empty_claim_times) == 1
        assert second_query_after_first_claim == [True]
        release_slow.set()
        await asyncio.wait_for(ack_completed.wait(), timeout=2)
        assert ack_completed_times[0] > empty_claim_times[0]
        assert ack_completed_times[0] < empty_claim_times[0] + backoff_sec
        await asyncio.wait_for(next_claim_started.wait(), timeout=backoff_sec + 1)
        assert claim_times[2] - empty_claim_times[0] >= backoff_sec - 0.05
    finally:
        release_slow.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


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

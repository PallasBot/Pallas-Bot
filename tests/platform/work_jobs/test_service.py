from __future__ import annotations

import pytest


async def capture_work_service_workers(monkeypatch, *, concurrency, handlers, **kwargs):
    import asyncio

    from pallas.core.platform.work_jobs import service

    workers = []
    started = []
    shutdown = asyncio.Event()

    class Worker:
        def __init__(self, **options):
            workers.append(options)

        async def run_once(self):
            started.append(self)
            await shutdown.wait()
            return False

    async def wait_for_shutdown(_store, **_kwargs):
        await asyncio.Event().wait()

    async def init_db():
        return None

    monkeypatch.setattr("pallas.core.foundation.db.init_db", init_db)
    monkeypatch.setattr("pallas.core.foundation.db.is_postgresql_backend", lambda: False)
    monkeypatch.setattr(service, "build_work_job_store", lambda **_kwargs: object())
    monkeypatch.setattr(service, "WorkJobWorker", Worker)
    monkeypatch.setattr(service, "work_aux_concurrency", lambda: concurrency)
    monkeypatch.setattr(service, "run_work_status_publisher", wait_for_shutdown)
    task = asyncio.create_task(service.run_work_service(handlers, **kwargs))
    try:
        for _ in range(50):
            if workers and len(started) == len(workers):
                break
            await asyncio.sleep(0)
    finally:
        shutdown.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    return workers


def test_work_aux_concurrency_uses_configured_value_with_pg_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.core.platform.work_jobs import service

    monkeypatch.setattr(
        "pallas.core.foundation.config.repo_settings.repo_env_raw_value",
        lambda key: "12" if key == "PALLAS_WORK_AUX_CONCURRENCY" else None,
    )
    monkeypatch.setattr(
        "pallas.core.foundation.db.pool_budget.cap_by_pg_pool",
        lambda requested, workload_fraction: min(requested, 3),
    )

    assert service.work_aux_concurrency() == 3


def test_work_aux_batch_sizes_preserve_total_concurrency() -> None:
    from pallas.core.platform.work_jobs import service

    assert service.work_aux_batch_sizes(3) == [3]
    assert service.work_aux_batch_sizes(4) == [4]
    assert service.work_aux_batch_sizes(5) == [3, 2]


@pytest.mark.parametrize("concurrency", [2, 3, 4])
def test_work_aux_reserves_one_interactive_slot(concurrency: int) -> None:
    from pallas.core.platform.work_jobs.service import work_aux_worker_specs

    media = frozenset({"sing.request_song", "sing.submit", "tts.submit"})
    short = frozenset({"repeater.message", "image_cache.capture"})
    excluded = frozenset({"bot_action.send"})
    priorities = (media | excluded, frozenset({"repeater.message"}))
    specs = work_aux_worker_specs(concurrency, media | short | excluded | {"group.insight"}, excluded, priorities)

    assert sum(size for size, _, _, _ in specs) == concurrency
    assert specs[0] == (1, media, excluded, None)
    if concurrency == 2:
        assert specs[1:] == [(1, short | {"group.insight"}, excluded | media, (short,))]
    else:
        assert specs[1:] == [
            (concurrency - 2, short, excluded | media, None),
            (1, frozenset({"group.insight"}), excluded | media | short, priorities),
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("concurrency", [1, 2, 3, 4, 5, 32])
async def test_work_service_partitions_short_jobs_without_increasing_capacity(
    monkeypatch: pytest.MonkeyPatch, concurrency: int
) -> None:
    async def handler(_payload):
        return None

    excluded = frozenset({"bot_action.send"})
    priorities = (frozenset({"repeater.message"}), frozenset({"repeater.learn"}))
    workers = await capture_work_service_workers(
        monkeypatch,
        concurrency=concurrency,
        handlers={
            "repeater.message": handler,
            "repeater.learn": handler,
            "image_cache.capture": handler,
            "group.insight": handler,
            "external.kind": handler,
        },
        exclude_kinds=excluded,
        priority_tiers=priorities,
    )

    assert sum(worker["batch_size"] for worker in workers) == concurrency
    short_kinds = {"repeater.message", "repeater.learn", "image_cache.capture"}
    short_workers = [worker for worker in workers if worker["kinds"] == short_kinds]
    other_workers = [worker for worker in workers if worker["kinds"] == {"group.insight", "external.kind"}]
    if concurrency == 1:
        assert len(workers) == 1
        assert workers[0]["kinds"] == short_kinds | {"group.insight", "external.kind"}
        assert workers[0]["priority_tiers"] is None
        return

    assert short_workers
    assert other_workers
    assert all(worker["kinds"] == short_kinds for worker in short_workers)
    assert all(worker["priority_tiers"] is None for worker in short_workers)
    assert all(worker["exclude_kinds"] == excluded for worker in short_workers)
    assert all(
        worker["exclude_kinds"] == excluded | {"repeater.message", "repeater.learn", "image_cache.capture"}
        for worker in other_workers
    )
    assert all(worker["priority_tiers"] == priorities for worker in other_workers)
    assert all(worker["kinds"] == {"group.insight", "external.kind"} for worker in other_workers)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("handlers", "excluded", "expect_unpartitioned_priority"),
    [
        ({"group.insight": None}, frozenset(), True),
        ({"repeater.message": None}, frozenset(), False),
        ({"repeater.message": None, "image_cache.capture": None}, frozenset(), False),
        ({}, frozenset(), True),
        ({"repeater.message": None, "group.insight": None}, frozenset({"repeater.message"}), True),
        ({"repeater.message": None, "group.insight": None}, frozenset({"group.insight"}), False),
    ],
)
async def test_work_service_does_not_reserve_an_empty_lane(
    monkeypatch: pytest.MonkeyPatch, handlers: dict, excluded: frozenset[str], expect_unpartitioned_priority: bool
) -> None:
    async def handler(_payload):
        return None

    workers = await capture_work_service_workers(
        monkeypatch,
        concurrency=4,
        handlers=dict.fromkeys(handlers, handler),
        exclude_kinds=excluded,
        priority_tiers=(frozenset({"repeater.message"}),),
    )

    assert all(worker.get("kinds") is not None for worker in workers)
    assert all(worker["exclude_kinds"] == excluded for worker in workers)
    assert {kind for worker in workers for kind in worker["kinds"]} == set(handlers) - excluded
    if expect_unpartitioned_priority:
        assert all(worker["priority_tiers"] == (frozenset({"repeater.message"}),) for worker in workers)
    else:
        assert all(worker["priority_tiers"] is None for worker in workers)


@pytest.mark.asyncio
async def test_work_service_claims_media_while_group_insight_is_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from pallas.core.platform.work_jobs import service
    from pallas.core.platform.work_jobs.models import WorkJob
    from pallas.core.platform.work_jobs.store import MemoryWorkJobStore

    store = MemoryWorkJobStore()
    insight_started = asyncio.Event()
    media_started = asyncio.Event()
    shutdown = asyncio.Event()

    async def insight_handler(_payload):
        insight_started.set()
        await shutdown.wait()

    async def media_handler(_payload):
        media_started.set()

    async def init_db():
        return None

    async def status_publisher(_store, **_kwargs):
        await shutdown.wait()

    await store.enqueue(WorkJob.create(kind="group.insight", payload={}, idempotency_key="insight:blocked"))
    monkeypatch.setattr("pallas.core.foundation.db.init_db", init_db)
    monkeypatch.setattr(service, "build_work_job_store", lambda **_kwargs: store)
    monkeypatch.setattr(service, "work_aux_concurrency", lambda: 3)
    monkeypatch.setattr(service, "run_work_status_publisher", status_publisher)
    task = asyncio.create_task(
        service.run_work_service(
            {
                "group.insight": insight_handler,
                "repeater.message": media_handler,
                "sing.request_song": media_handler,
            },
            priority_tiers=(frozenset({"sing.request_song"}),),
        )
    )
    try:
        await asyncio.wait_for(insight_started.wait(), timeout=1)
        await store.enqueue(WorkJob.create(kind="sing.request_song", payload={}, idempotency_key="sing:fresh"))
        await asyncio.wait_for(media_started.wait(), timeout=1)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_work_service_keeps_short_jobs_moving_while_group_insight_is_blocked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    from types import SimpleNamespace

    from pallas.core.platform.work_jobs import service
    from pallas.core.platform.work_jobs.models import WorkJob
    from pallas.core.platform.work_jobs.store import MemoryWorkJobStore
    from pallas.core.shared.utils import media_cache

    store = MemoryWorkJobStore()
    group_started = asyncio.Event()
    release_group = asyncio.Event()
    message_finished = asyncio.Event()
    image_inserted = asyncio.Event()
    active = 0
    max_active = 0

    async def track_start() -> None:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)

    async def track_end() -> None:
        nonlocal active
        active -= 1

    async def group_handler(_payload):
        await track_start()
        group_started.set()
        try:
            await release_group.wait()
        finally:
            await track_end()

    async def message_handler(payload):
        await track_start()
        try:
            if payload.get("id") == "first":
                for index in range(20):
                    await store.enqueue(
                        WorkJob.create(
                            kind="repeater.message",
                            payload={"id": f"tail-{index}"},
                            idempotency_key=f"message:tail:{index}",
                        )
                    )
            await asyncio.sleep(0.02)
            message_finished.set()
        finally:
            await track_end()

    class ImageRepository:
        async def find_by_cq_code(self, _cq_code):
            return None

        async def insert(self, _image):
            image_inserted.set()

    async def fetch_image(_url):
        return b"image", 200

    async def image_handler(payload):
        await track_start()
        try:
            await media_cache.handle_image_cache_capture(payload)
        finally:
            await track_end()

    monkeypatch.setattr(media_cache, "time", SimpleNamespace(time=lambda: 1000.0))
    monkeypatch.setattr(media_cache, "image_cache_repo", ImageRepository())
    monkeypatch.setattr(media_cache, "_fetch_image_bytes", fetch_image)

    await store.enqueue(WorkJob.create(kind="group.insight", payload={}, idempotency_key="insight:blocked"))
    await store.enqueue(
        WorkJob.create(kind="repeater.message", payload={"id": "first"}, idempotency_key="message:first")
    )
    await store.enqueue(
        WorkJob.create(
            kind="image_cache.capture",
            payload={
                "cq_code": "[CQ:image,file=fresh.image]",
                "url": "https://example.com/fresh.png",
                "created_at": 1000.0,
            },
            idempotency_key="image:fresh",
        )
    )

    async def init_db():
        return None

    async def wait_for_shutdown(_store, **_kwargs):
        await asyncio.Event().wait()

    monkeypatch.setattr("pallas.core.foundation.db.init_db", init_db)
    monkeypatch.setattr(service, "build_work_job_store", lambda **_kwargs: store)
    monkeypatch.setattr(service, "work_aux_concurrency", lambda: 2)
    monkeypatch.setattr(service, "run_work_status_publisher", wait_for_shutdown)
    monkeypatch.setattr(service, "_IDLE_BACKOFF_BASE_SEC", 0.001)
    monkeypatch.setattr(service, "_IDLE_BACKOFF_MAX_SEC", 0.01)

    task = asyncio.create_task(
        service.run_work_service(
            {
                "group.insight": group_handler,
                "repeater.message": message_handler,
                "image_cache.capture": image_handler,
            },
            exclude_kinds=frozenset({"bot_action.send"}),
            priority_tiers=(frozenset({"repeater.message"}),),
            handler_timeout_sec=60,
        )
    )
    try:
        await asyncio.wait_for(group_started.wait(), timeout=0.5)
        await asyncio.wait_for(message_finished.wait(), timeout=0.5)
        await asyncio.wait_for(image_inserted.wait(), timeout=0.15)
        assert not release_group.is_set()
        assert max_active == 2
    finally:
        release_group.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_work_service_survives_transient_ack_error_without_cancelling_other_lane(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from pallas.core.platform.work_jobs import service
    from pallas.core.platform.work_jobs.models import WorkJob
    from pallas.core.platform.work_jobs.store import MemoryWorkJobStore

    ack_started = asyncio.Event()
    fail_ack = asyncio.Event()
    ack_failed = asyncio.Event()
    processing_logged = asyncio.Event()
    steady_started = asyncio.Event()
    steady_cancelled = asyncio.Event()
    release_steady = asyncio.Event()
    publisher_started = asyncio.Event()
    publisher_cancelled = asyncio.Event()
    ack_handler_calls = 0

    class TransientAckStore(MemoryWorkJobStore):
        ack_attempts = 0

        async def complete_many(self, *, jobs, owner):
            if any(job.kind == "a.ack" for job in jobs):
                self.ack_attempts += 1
                if self.ack_attempts == 1:
                    ack_failed.set()
                    raise RuntimeError("transient ACK failure")
            return await super().complete_many(jobs=jobs, owner=owner)

    store = TransientAckStore()
    await store.enqueue(WorkJob.create(kind="a.ack", payload={}, idempotency_key="ack:transient"))
    await store.enqueue(WorkJob.create(kind="z.steady", payload={}, idempotency_key="steady:running"))

    async def ack_handler(_payload):
        nonlocal ack_handler_calls
        ack_handler_calls += 1
        ack_started.set()
        await fail_ack.wait()

    async def steady_handler(_payload):
        steady_started.set()
        try:
            await release_steady.wait()
        except asyncio.CancelledError:
            steady_cancelled.set()
            raise

    async def status_publisher(_store, **_kwargs):
        publisher_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            publisher_cancelled.set()
            raise

    async def init_db():
        return None

    def log_processing_error(kind, error):
        assert kind == "a.ack"
        assert str(error) == "transient ACK failure"
        processing_logged.set()

    monkeypatch.setattr("pallas.core.foundation.db.init_db", init_db)
    monkeypatch.setattr("pallas.core.foundation.db.is_postgresql_backend", lambda: True)
    monkeypatch.setattr(service, "build_work_job_store", lambda **_kwargs: store)
    monkeypatch.setattr(service, "work_aux_concurrency", lambda: 3)
    monkeypatch.setattr(service, "run_work_status_publisher", status_publisher)
    monkeypatch.setattr(service, "log_work_lane_processing_error", log_processing_error)
    task = asyncio.create_task(
        service.run_work_service(
            {"a.ack": ack_handler, "z.steady": steady_handler},
            priority_tiers=(frozenset({"a.ack"}),),
            handler_timeout_sec=60,
        )
    )
    try:
        await asyncio.wait_for(
            asyncio.gather(ack_started.wait(), steady_started.wait(), publisher_started.wait()),
            timeout=0.5,
        )
        fail_ack.set()
        await asyncio.wait_for(ack_failed.wait(), timeout=0.5)
        await asyncio.wait_for(processing_logged.wait(), timeout=0.5)
        await asyncio.sleep(0.02)

        assert not task.done()
        assert not steady_cancelled.is_set()
        assert not publisher_cancelled.is_set()
        assert ack_handler_calls == 1
        assert store.ack_attempts == 1
        assert (await store.stats())["leased"] == 2
    finally:
        release_steady.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("concurrency", [2, 3, 5])
async def test_work_service_reserves_short_capacity_and_cleans_up_all_pools(
    monkeypatch: pytest.MonkeyPatch, concurrency: int
) -> None:
    import asyncio

    from pallas.core.platform.work_jobs import service
    from pallas.core.platform.work_jobs.models import WorkJob
    from pallas.core.platform.work_jobs.store import MemoryWorkJobStore

    store = MemoryWorkJobStore()
    other_capacity = concurrency // 2
    long_started = asyncio.Event()
    short_started = asyncio.Event()
    blocked = asyncio.Event()
    active_long = active = peak = 0
    completed_short = 0

    async def long_handler(_payload):
        nonlocal active_long, active, peak
        active_long += 1
        active += 1
        peak = max(peak, active)
        if active_long == other_capacity:
            long_started.set()
        try:
            await blocked.wait()
        finally:
            active_long -= 1
            active -= 1

    async def short_handler(_payload):
        nonlocal active, peak, completed_short
        active += 1
        peak = max(peak, active)
        try:
            # Keep short work arriving while every long-task slot is occupied.
            await store.enqueue(
                WorkJob.create(kind="repeater.message", payload={}, idempotency_key=f"short:{completed_short + 1}")
            )
            completed_short += 1
            if long_started.is_set():
                short_started.set()
            await asyncio.sleep(0)
        finally:
            active -= 1

    for index in range(concurrency * 2):
        await store.enqueue(WorkJob.create(kind="group.insight", payload={}, idempotency_key=f"long:{index}"))
    await store.enqueue(WorkJob.create(kind="repeater.message", payload={}, idempotency_key="short:0"))

    async def init_db():
        return None

    async def status_publisher(_store, **_kwargs):
        await blocked.wait()

    monkeypatch.setattr("pallas.core.foundation.db.init_db", init_db)
    monkeypatch.setattr(service, "build_work_job_store", lambda **_kwargs: store)
    monkeypatch.setattr(service, "work_aux_concurrency", lambda: concurrency)
    monkeypatch.setattr(service, "run_work_status_publisher", status_publisher)
    existing_tasks = asyncio.all_tasks()
    task = asyncio.create_task(
        service.run_work_service({"group.insight": long_handler, "repeater.message": short_handler})
    )
    try:
        await asyncio.wait_for(long_started.wait(), timeout=1)
        await asyncio.wait_for(short_started.wait(), timeout=1)
        assert active_long == other_capacity
        assert completed_short > 0
        assert peak <= concurrency
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert active == 0
    assert not [child for child in asyncio.all_tasks() - existing_tasks if not child.done()]


@pytest.mark.asyncio
@pytest.mark.parametrize("failing_child", ["consumer", "publisher"])
async def test_work_service_joins_sibling_pools_when_child_fails(
    monkeypatch: pytest.MonkeyPatch, failing_child: str
) -> None:
    import asyncio

    from pallas.core.platform.work_jobs import service

    started: set[str] = set()
    cleaned: set[str] = set()
    all_started = asyncio.Event()
    never = asyncio.Event()

    class Worker:
        def __init__(self, **options):
            self.owner = options["owner"]

    async def child(name: str) -> None:
        started.add(name)
        if len(started) == 3:
            all_started.set()
        try:
            await all_started.wait()
            if name == failing_child or name == f"{failing_child}-0":
                raise RuntimeError("test child failure")
            await never.wait()
        finally:
            cleaned.add(name)

    async def init_db():
        return None

    async def run_consumer(worker):
        index = worker.owner.rsplit(":", maxsplit=1)[-1]
        await child(f"consumer-{index}")

    async def status_publisher(_store, **_kwargs):
        await child("publisher")

    async def handler(_payload):
        return None

    monkeypatch.setattr("pallas.core.foundation.db.init_db", init_db)
    monkeypatch.setattr("pallas.core.foundation.db.is_postgresql_backend", lambda: False)
    monkeypatch.setattr(service, "build_work_job_store", lambda **_kwargs: object())
    monkeypatch.setattr(service, "WorkJobWorker", Worker)
    monkeypatch.setattr(service, "work_aux_concurrency", lambda: 2)
    monkeypatch.setattr(service, "run_work_consumer", run_consumer)
    monkeypatch.setattr(service, "run_work_status_publisher", status_publisher)

    existing_tasks = asyncio.all_tasks()
    with pytest.raises(ExceptionGroup):
        await service.run_work_service({"group.insight": handler, "repeater.message": handler})

    assert started == {"consumer-0", "consumer-1", "publisher"}
    assert cleaned == started
    assert not [task for task in asyncio.all_tasks() - existing_tasks if not task.done()]


@pytest.mark.asyncio
async def test_work_service_initializes_database_before_building_store(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from pallas.core.platform.work_jobs import service

    steps: list[str] = []
    service_task: asyncio.Task | None = None

    async def init_db() -> None:
        steps.append("db")

    class Worker:
        async def run_once(self) -> bool:
            steps.append("run")
            service_task.cancel()
            await asyncio.Event().wait()

    monkeypatch.setattr("pallas.core.foundation.db.init_db", init_db)
    monkeypatch.setattr("pallas.core.foundation.db.is_postgresql_backend", lambda: False)
    monkeypatch.setattr(service, "build_work_job_store", lambda **_kwargs: steps.append("store"))
    monkeypatch.setattr(service, "WorkJobWorker", lambda **_kwargs: Worker())
    monkeypatch.setattr(service, "work_aux_concurrency", lambda: 1)

    service_task = asyncio.create_task(service.run_work_service({}))
    with pytest.raises(asyncio.CancelledError):
        await service_task

    assert steps == ["db", "store", "run"]


@pytest.mark.asyncio
async def test_work_consumer_idle_backoff_slows_idle_polling(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from pallas.core.platform.work_jobs import service

    class Worker:
        def __init__(self) -> None:
            self.count = 0

        async def run_once(self) -> bool:
            self.count += 1
            return False

    async def collect(worker: Worker, idle_backoff: bool, seconds: float) -> int:
        task = asyncio.create_task(service.run_work_consumer(worker, idle_backoff=idle_backoff))
        try:
            await asyncio.sleep(seconds)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        return worker.count

    monkeypatch.setattr(service, "_IDLE_BACKOFF_MAX_SEC", 2.0)
    monkeypatch.setattr(service, "_IDLE_BACKOFF_BASE_SEC", 0.1)

    fast = await collect(Worker(), idle_backoff=False, seconds=0.5)
    slow = await collect(Worker(), idle_backoff=True, seconds=0.5)

    assert fast > slow
    assert slow >= 1


@pytest.mark.asyncio
async def test_idle_backoff_caps_exponent_to_avoid_overflow() -> None:
    from pallas.core.platform.work_jobs import service

    assert service.idle_backoff_seconds(10**6) == service._IDLE_BACKOFF_MAX_SEC
    assert service.idle_backoff_seconds(0) == service._IDLE_BACKOFF_BASE_SEC
    assert service.idle_backoff_seconds(1) == pytest.approx(0.3)


@pytest.mark.asyncio
async def test_work_consumer_survives_run_once_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from pallas.core.platform.work_jobs import service

    claims = []
    monkeypatch.setattr(service, "_CLAIM_TIMEOUT_COOLDOWN_SEC", 0.01)
    monkeypatch.setattr(service, "log_work_lane_claim_error", lambda kind, error, *, timed_out: claims.append(timed_out))

    class Worker:
        def __init__(self) -> None:
            self.calls = 0

        async def run_once(self) -> bool:
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("boom")
            if self.calls == 2:
                raise service.WorkJobClaimError(TimeoutError())
            return False

    worker = Worker()
    monkeypatch.setattr(service, "_IDLE_BACKOFF_BASE_SEC", 0.01)
    monkeypatch.setattr(service, "_IDLE_BACKOFF_MAX_SEC", 0.02)

    task = asyncio.create_task(service.run_work_consumer(worker))
    try:
        await asyncio.sleep(0.08)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert worker.calls >= 3
    assert claims == [True]


@pytest.mark.asyncio
async def test_work_lane_keeps_polling_ready_kind_while_empty_kinds_back_off(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from pallas.core.platform.work_jobs import service

    monkeypatch.setattr(service, "_IDLE_BACKOFF_BASE_SEC", 0.01)
    monkeypatch.setattr(service, "_IDLE_BACKOFF_MAX_SEC", 0.02)
    calls: list[str] = []
    repeated_hot = asyncio.Event()
    stop = asyncio.Event()

    class Worker:
        async def run_once_for_kind(self, kind: str, *, max_jobs: int | None = None) -> bool:
            calls.append(kind)
            if kind == "b.hot":
                if calls.count("b.hot") == 2:
                    repeated_hot.set()
                    await stop.wait()
                return True
            return False

    task = asyncio.create_task(
        service.run_work_lane_consumer(
            Worker(),
            kinds=frozenset({"a.empty", "b.hot", "c.empty"}),
        )
    )
    try:
        await asyncio.wait_for(repeated_hot.wait(), timeout=0.5)
    finally:
        stop.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert calls[:3] == ["a.empty", "b.hot", "c.empty"]
    assert calls.count("b.hot") >= 2


@pytest.mark.asyncio
async def test_work_lane_rotates_between_ready_kinds() -> None:
    import asyncio

    from pallas.core.platform.work_jobs import service

    calls: list[str] = []
    six_polls_started = asyncio.Event()
    stop = asyncio.Event()

    class Worker:
        batch_size = 2

        async def run_once_for_kind(self, kind: str, *, max_jobs: int | None = None) -> bool:
            calls.append(kind)
            if len(calls) >= 5:
                if len(calls) == 6:
                    six_polls_started.set()
                await stop.wait()
            return True

    task = asyncio.create_task(
        service.run_work_lane_consumer(
            Worker(),
            kinds=frozenset({"a.hot", "b.hot"}),
        )
    )
    try:
        await asyncio.wait_for(six_polls_started.wait(), timeout=0.5)
    finally:
        stop.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert calls == ["a.hot", "b.hot"] * 3


@pytest.mark.asyncio
async def test_work_lane_backs_off_processing_errors_without_mislabeling_them_as_claim_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from pallas.core.platform.work_jobs import service

    monkeypatch.setattr(service, "_PROCESSING_ERROR_COOLDOWN_SEC", 0.01)
    processing_logged = asyncio.Event()
    retried = asyncio.Event()
    stop = asyncio.Event()
    calls = 0

    class Worker:
        batch_size = 1

        async def run_once_for_kind(self, _kind: str, *, max_jobs: int | None = None) -> bool:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("completion failed")
            retried.set()
            await stop.wait()
            return True

    def record_processing_error(_kind, error):
        assert str(error) == "completion failed"
        processing_logged.set()

    def unexpected_claim_error(*_args, **_kwargs):
        pytest.fail("processing errors must not be logged as claim errors")

    monkeypatch.setattr(service, "log_work_lane_processing_error", record_processing_error)
    monkeypatch.setattr(service, "log_work_lane_claim_error", unexpected_claim_error)
    task = asyncio.create_task(service.run_work_lane_consumer(Worker(), kinds=frozenset({"a.kind"})))
    try:
        await asyncio.wait_for(processing_logged.wait(), timeout=0.5)
        await asyncio.wait_for(retried.wait(), timeout=0.5)
        assert not task.done()
    finally:
        stop.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_work_lane_uses_due_lower_priority_kind_when_higher_tier_is_backing_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from pallas.core.platform.work_jobs import service

    monkeypatch.setattr(service, "_IDLE_BACKOFF_BASE_SEC", 0.01)
    monkeypatch.setattr(service, "_IDLE_BACKOFF_MAX_SEC", 0.02)
    calls: list[str] = []
    lower_started = asyncio.Event()
    stop = asyncio.Event()

    class Worker:
        async def run_once_for_kind(self, kind: str, *, max_jobs: int | None = None) -> bool:
            calls.append(kind)
            if kind == "a.low":
                lower_started.set()
                await stop.wait()
            return False

    task = asyncio.create_task(
        service.run_work_lane_consumer(
            Worker(),
            kinds=frozenset({"a.low", "z.high"}),
            priority_tiers=(frozenset({"z.high"}),),
        )
    )
    try:
        await asyncio.wait_for(lower_started.wait(), timeout=0.5)
    finally:
        stop.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert calls[:2] == ["z.high", "a.low"]


@pytest.mark.asyncio
async def test_work_lane_timeout_gets_cooldown_without_advancing_empty_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import time

    from pallas.core.platform.work_jobs import service
    from pallas.core.platform.work_jobs.worker import WorkJobClaimError

    monkeypatch.setattr(service, "_IDLE_BACKOFF_BASE_SEC", 0.001)
    monkeypatch.setattr(service, "_IDLE_BACKOFF_MAX_SEC", 0.002)
    monkeypatch.setattr(service, "_CLAIM_TIMEOUT_COOLDOWN_SEC", 0.08)
    retry_times: list[float] = []
    retried = asyncio.Event()
    stop = asyncio.Event()

    class Worker:
        async def run_once_for_kind(self, kind: str, *, max_jobs: int | None = None) -> bool:
            if kind == "a.slow":
                retry_times.append(time.monotonic())
                if len(retry_times) == 1:
                    raise WorkJobClaimError(TimeoutError("claim timed out"))
                retried.set()
                await stop.wait()
            return False

    task = asyncio.create_task(
        service.run_work_lane_consumer(
            Worker(),
            kinds=frozenset({"a.slow", "b.empty"}),
        )
    )
    try:
        await asyncio.wait_for(retried.wait(), timeout=0.5)
    finally:
        stop.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert retry_times[1] - retry_times[0] >= 0.07


@pytest.mark.asyncio
async def test_work_lane_success_does_not_clear_concurrent_claim_timeout_cooldown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from pallas.core.platform.work_jobs import service
    from pallas.core.platform.work_jobs.worker import WorkJobClaimError

    cooldown = 2.0
    monkeypatch.setattr(service, "_CLAIM_TIMEOUT_COOLDOWN_SEC", cooldown)
    first_started = asyncio.Event()
    second_started = asyncio.Event()
    release_timeout = asyncio.Event()
    release_success = asyncio.Event()
    timeout_logged = asyncio.Event()
    retry_started = asyncio.Event()
    stop = asyncio.Event()
    retry_times: list[float] = []
    timeout_at: list[float] = []

    class StatementTimeoutError(Exception):
        sqlstate = "57014"

    class Worker:
        batch_size = 2
        calls = 0

        async def run_once_for_kind(self, _kind: str, *, max_jobs: int | None = None) -> bool:
            self.calls += 1
            if self.calls == 1:
                first_started.set()
                await release_timeout.wait()
                raise WorkJobClaimError(StatementTimeoutError("statement timeout"))
            if self.calls == 2:
                second_started.set()
                await release_success.wait()
                return True
            retry_times.append(asyncio.get_running_loop().time())
            retry_started.set()
            await stop.wait()
            return True

    def record_timeout(_kind, _error, *, timed_out):
        assert timed_out
        timeout_at.append(asyncio.get_running_loop().time())
        timeout_logged.set()

    monkeypatch.setattr(service, "log_work_lane_claim_error", record_timeout)
    task = asyncio.create_task(service.run_work_lane_consumer(Worker(), kinds=frozenset({"a.kind"})))
    try:
        await asyncio.wait_for(asyncio.gather(first_started.wait(), second_started.wait()), timeout=0.5)
        release_timeout.set()
        await asyncio.wait_for(timeout_logged.wait(), timeout=0.5)
        release_success.set()
        await asyncio.wait_for(retry_started.wait(), timeout=cooldown + 0.5)

        assert retry_times[0] - timeout_at[0] >= cooldown - 0.05
    finally:
        stop.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_work_consumer_does_not_auto_route_workers_with_lane_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from pallas.core.platform.work_jobs import service

    class Worker:
        lane_kinds = frozenset({"known"})
        lane_priority_tiers = (frozenset({"known"}),)

        async def run_once(self) -> bool:
            generic_called.set()
            raise asyncio.CancelledError

    async def lane_poller(*_args, **_kwargs):
        pytest.fail("generic consumers must not be routed to the lane poller")

    monkeypatch.setattr(service, "run_work_lane_consumer", lane_poller)
    generic_called = asyncio.Event()
    worker = Worker()

    with pytest.raises(asyncio.CancelledError):
        await service.run_work_consumer(worker)

    assert generic_called.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize(("backend", "expected"), [("postgresql", True), ("mongodb", False)])
async def test_work_service_opts_into_lane_polling_only_for_postgresql(
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    expected: bool,
) -> None:
    import asyncio

    from pallas.core.platform.work_jobs import service

    started = asyncio.Event()
    shutdown = asyncio.Event()
    calls = []

    class Worker:
        def __init__(self, **kwargs):
            self.lane_kinds = kwargs["kinds"]
            self.lane_priority_tiers = kwargs["priority_tiers"]

    async def init_db():
        return None

    async def run_consumer(_worker):
        calls.append(("generic", {}))
        started.set()
        await shutdown.wait()

    async def run_lane_consumer(_worker, **kwargs):
        calls.append(("lane", kwargs))
        started.set()
        await shutdown.wait()

    async def status_publisher(_store, **_kwargs):
        await shutdown.wait()

    async def handler(_payload):
        return None

    monkeypatch.setattr("pallas.core.foundation.db.init_db", init_db)
    monkeypatch.setattr("pallas.core.foundation.db.is_postgresql_backend", lambda: backend == "postgresql")
    monkeypatch.setattr(service, "build_work_job_store", lambda **_kwargs: object())
    monkeypatch.setattr(service, "work_aux_concurrency", lambda: 1)
    monkeypatch.setattr(service, "WorkJobWorker", Worker)
    monkeypatch.setattr(service, "run_work_consumer", run_consumer)
    monkeypatch.setattr(service, "run_work_lane_consumer", run_lane_consumer)
    monkeypatch.setattr(service, "run_work_status_publisher", status_publisher)
    task = asyncio.create_task(service.run_work_service({"known": handler}))
    try:
        await asyncio.wait_for(started.wait(), timeout=0.5)
    finally:
        shutdown.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    if expected:
        assert calls == [("lane", {"kinds": frozenset({"known"}), "priority_tiers": None})]
    else:
        assert calls == [("generic", {})]


@pytest.mark.asyncio
async def test_real_worker_bounds_refill_for_one_kind() -> None:
    import asyncio

    from pallas.core.platform.work_jobs.models import WorkJob
    from pallas.core.platform.work_jobs.store import MemoryWorkJobStore
    from pallas.core.platform.work_jobs.worker import WorkJobWorker

    extra_refill = asyncio.Event()
    hot_claims = 0

    class RecordingStore(MemoryWorkJobStore):
        async def claim_many(self, **kwargs):
            nonlocal hot_claims
            if kwargs.get("kinds") == frozenset({"a.hot"}):
                hot_claims += 1
                if hot_claims > 2:
                    extra_refill.set()
            return await super().claim_many(**kwargs)

    store = RecordingStore()
    for job_id in ("slow", "fast-1", "fast-2", "fast-3", "fast-4"):
        await store.enqueue(WorkJob.create(kind="a.hot", payload={"id": job_id}, idempotency_key=f"lane:hot:{job_id}"))

    slow_started = asyncio.Event()
    release_slow = asyncio.Event()
    fast_refill_started = asyncio.Event()
    release_fast_refill = asyncio.Event()

    async def hot_handler(payload):
        if payload["id"] == "slow":
            slow_started.set()
            await release_slow.wait()
        elif payload["id"] == "fast-2":
            fast_refill_started.set()
            await release_fast_refill.wait()

    worker = WorkJobWorker(
        store=store,
        owner="bounded-refill",
        handlers={"a.hot": hot_handler},
        batch_size=2,
    )
    task = asyncio.create_task(worker.run_once_for_kind("a.hot"))
    try:
        await asyncio.wait_for(slow_started.wait(), timeout=0.5)
        await asyncio.wait_for(fast_refill_started.wait(), timeout=0.5)
        release_fast_refill.set()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(extra_refill.wait(), timeout=0.05)
        assert hot_claims == 2
        release_slow.set()
        assert await task is True
    finally:
        release_fast_refill.set()
        release_slow.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_real_worker_polls_next_kind_while_slow_handler_is_running() -> None:
    import asyncio

    from pallas.core.platform.work_jobs import service
    from pallas.core.platform.work_jobs.models import WorkJob
    from pallas.core.platform.work_jobs.store import MemoryWorkJobStore
    from pallas.core.platform.work_jobs.worker import WorkJobWorker

    store = MemoryWorkJobStore()
    await store.enqueue(WorkJob.create(kind="a.slow", payload={}, idempotency_key="lane:slow"))
    await store.enqueue(WorkJob.create(kind="b.ready", payload={}, idempotency_key="lane:ready"))

    slow_started = asyncio.Event()
    slow_finished = asyncio.Event()
    ready_started = asyncio.Event()
    release_slow = asyncio.Event()

    async def slow_handler(_payload):
        slow_started.set()
        await release_slow.wait()
        slow_finished.set()

    async def ready_handler(_payload):
        ready_started.set()

    worker = WorkJobWorker(
        store=store,
        owner="slow-lane",
        handlers={"a.slow": slow_handler, "b.ready": ready_handler},
        batch_size=2,
    )
    task = asyncio.create_task(service.run_work_lane_consumer(worker, kinds=worker.lane_kinds))
    try:
        await asyncio.wait_for(slow_started.wait(), timeout=0.5)
        await asyncio.wait_for(ready_started.wait(), timeout=0.5)
        assert not slow_finished.is_set()
    finally:
        release_slow.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_real_worker_refill_timeout_does_not_cancel_running_sibling() -> None:
    import asyncio

    from pallas.core.platform.work_jobs.models import WorkJob
    from pallas.core.platform.work_jobs.store import MemoryWorkJobStore
    from pallas.core.platform.work_jobs.worker import WorkJobClaimError, WorkJobWorker

    refill_failed = asyncio.Event()
    slow_started = asyncio.Event()
    slow_finished = asyncio.Event()
    slow_cancelled = asyncio.Event()
    release_slow = asyncio.Event()

    class RefillTimeoutStore(MemoryWorkJobStore):
        slow_claims = 0

        async def claim_many(self, **kwargs):
            if kwargs.get("kinds") == frozenset({"a.slow"}):
                self.slow_claims += 1
                if self.slow_claims == 2:
                    refill_failed.set()
                    raise TimeoutError("refill timed out")
            return await super().claim_many(**kwargs)

    store = RefillTimeoutStore()
    for job_id in ("slow", "fast"):
        await store.enqueue(
            WorkJob.create(kind="a.slow", payload={"id": job_id}, idempotency_key=f"lane:slow:{job_id}")
        )

    async def slow_handler(payload):
        if payload["id"] == "fast":
            return
        slow_started.set()
        try:
            await release_slow.wait()
            slow_finished.set()
        except asyncio.CancelledError:
            slow_cancelled.set()
            raise

    worker = WorkJobWorker(
        store=store,
        owner="refill-timeout",
        handlers={"a.slow": slow_handler},
        batch_size=2,
    )
    task = asyncio.create_task(worker.run_once_for_kind("a.slow"))
    try:
        await asyncio.wait_for(slow_started.wait(), timeout=0.5)
        await asyncio.wait_for(refill_failed.wait(), timeout=0.5)
        assert not slow_cancelled.is_set()
        release_slow.set()
        with pytest.raises(WorkJobClaimError, match="refill timed out"):
            await task
        assert slow_finished.is_set()
    finally:
        release_slow.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_work_lane_rechecks_empty_kind_for_later_jobs(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from pallas.core.platform.work_jobs import service

    monkeypatch.setattr(service, "_IDLE_BACKOFF_BASE_SEC", 0.01)
    monkeypatch.setattr(service, "_IDLE_BACKOFF_MAX_SEC", 0.02)
    has_job = False
    empty_polled = asyncio.Event()
    handled = asyncio.Event()
    stop = asyncio.Event()

    class Worker:
        async def run_once_for_kind(self, _kind: str, *, max_jobs: int | None = None) -> bool:
            if not has_job:
                empty_polled.set()
                return False
            handled.set()
            await stop.wait()
            return True

    task = asyncio.create_task(service.run_work_lane_consumer(Worker(), kinds=frozenset({"delayed.kind"})))
    try:
        await asyncio.wait_for(empty_polled.wait(), timeout=0.5)
        await asyncio.sleep(0.03)
        has_job = True
        await asyncio.wait_for(handled.wait(), timeout=0.2)
    finally:
        stop.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

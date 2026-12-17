from __future__ import annotations

import asyncio

import pytest

from pallas.api.runtime import DirectBotAction, DirectWorkResult


@pytest.mark.asyncio
async def test_lost_lease_does_not_publish_result(monkeypatch) -> None:
    from pallas.core.platform.work_jobs.models import WorkJob
    from pallas.core.platform.work_jobs.store import MemoryWorkJobStore
    from pallas.core.platform.work_jobs.worker import WorkJobWorker

    store = MemoryWorkJobStore()
    await store.enqueue(WorkJob.create(kind="test", payload={}, idempotency_key="lost"))

    async def reply(_payload):
        return DirectWorkResult((DirectBotAction("send_group_msg", 1, {"group_id": 2, "message_text": "late"}),))

    worker = WorkJobWorker(store=store, owner="worker", handlers={"test": reply}, max_attempts=1)
    monkeypatch.setattr(worker, "_renew_lease", lambda job: asyncio.sleep(0))
    await worker.run_once()
    assert (await store.stats())["pending"] == 0
    assert (await store.stats())["dead_lettered"] == 1


def test_interactive_budget_is_capped_by_global_timeout() -> None:
    from pallas.core.platform.work_jobs.worker import handler_budget

    assert handler_budget("sing.submit", 600) == 90
    assert handler_budget("tts.submit", 8) == 8
    assert handler_budget("group.insight", 600) == 600
    assert handler_budget("sing.request_song", None) is None


@pytest.mark.asyncio
async def test_group_work_round_trip_and_replay() -> None:
    from pallas.api.runtime import DirectCommandContext, group_work_handler
    from pallas.core.platform.work_jobs.models import WorkJob
    from pallas.core.platform.work_jobs.store import MemoryWorkJobStore
    from pallas.core.platform.work_jobs.worker import WorkJobWorker

    ctx = DirectCommandContext(None, None, 123, 42, -7, "test")
    store = MemoryWorkJobStore()
    for _ in range(2):
        (job,) = ctx.group_work("demo.echo", {"group_id": 999}).work_jobs
        await store.enqueue(WorkJob.create(kind=job.kind, payload=job.payload, idempotency_key=job.idempotency_key))

    @group_work_handler
    async def echo(data):
        return str(data["group_id"])

    worker = WorkJobWorker(store=store, owner="worker", handlers={"demo.echo": echo})
    assert await worker.run_once()
    assert not await worker.run_once()
    reply = await store.claim(owner="bot", lease_sec=1)
    assert reply.payload["bot_qq"] == 123
    assert reply.payload["payload"] == {"group_id": 42, "message_text": "999"}
    assert worker.metrics.by_kind["demo.echo"]["succeeded"] == 1


@pytest.mark.asyncio
async def test_multiple_replies_survive_replay() -> None:
    from pallas.core.platform.work_jobs.result_committer import WorkResultCommitter
    from pallas.core.platform.work_jobs.store import MemoryWorkJobStore

    store = MemoryWorkJobStore()
    result = DirectWorkResult(
        tuple(
            DirectBotAction("send_group_msg", 1, {"group_id": 2, "message_text": text}) for text in ("first", "second")
        )
    )
    for _ in range(2):
        await WorkResultCommitter(store=store).commit(result, job_kind="demo", job_id="1")
    jobs = await store.claim_many(owner="bot", lease_sec=1, limit=5)
    assert sorted(job.payload["payload"]["message_text"] for job in jobs) == ["first", "second"]


@pytest.mark.asyncio
async def test_worker_completes_a_claimed_job() -> None:
    from pallas.core.platform.work_jobs.models import WorkJob
    from pallas.core.platform.work_jobs.observability import WorkAuxRuntimeMetrics
    from pallas.core.platform.work_jobs.store import MemoryWorkJobStore
    from pallas.core.platform.work_jobs.worker import WorkJobWorker

    store = MemoryWorkJobStore()
    await store.enqueue(WorkJob.create(kind="test", payload={"value": 1}, idempotency_key="test:1"))
    seen: list[dict] = []

    async def handler(payload: dict) -> None:
        seen.append(payload)

    metrics = WorkAuxRuntimeMetrics()
    worker = WorkJobWorker(store=store, owner="test-worker", handlers={"test": handler}, metrics=metrics)
    assert await worker.run_once() is True
    assert seen == [{"value": 1}]
    assert await store.claim(owner="other", lease_sec=1) is None
    assert metrics.snapshot() == {
        "completed_since_start": 1,
        "failed_since_start": 0,
        "retried_since_start": 0,
        "dead_lettered_since_start": 0,
    }


@pytest.mark.asyncio
async def test_worker_commits_a_handler_result_before_completing_the_job() -> None:
    from pallas.core.platform.work_jobs.models import WorkJob
    from pallas.core.platform.work_jobs.store import MemoryWorkJobStore
    from pallas.core.platform.work_jobs.worker import WorkJobWorker

    store = MemoryWorkJobStore()
    await store.enqueue(WorkJob.create(kind="test", payload={}, idempotency_key="test:result"))
    result = DirectWorkResult(
        actions=(DirectBotAction("send_group_msg", 1001, {"group_id": 42, "message_text": "hello"}),)
    )
    result_committer = SimpleResultCommitter()

    async def handler(_payload: dict) -> DirectWorkResult:
        return result

    worker = WorkJobWorker(
        store=store,
        owner="test-worker",
        handlers={"test": handler},
        result_committer=result_committer,
    )

    assert await worker.run_once() is True
    assert result_committer.results == [result]
    assert result_committer.committed[0][0] == "test"
    assert result_committer.committed[0][1]
    assert await store.claim(owner="other", lease_sec=1) is None


@pytest.mark.asyncio
async def test_worker_dead_letters_when_result_commit_fails() -> None:
    from pallas.core.platform.work_jobs.models import WorkJob
    from pallas.core.platform.work_jobs.result_committer import WorkResultCommitError
    from pallas.core.platform.work_jobs.store import MemoryWorkJobStore
    from pallas.core.platform.work_jobs.worker import WorkJobWorker

    store = MemoryWorkJobStore()
    await store.enqueue(WorkJob.create(kind="test", payload={}, idempotency_key="test:result-failure"))
    result = DirectWorkResult(
        actions=(DirectBotAction("send_group_msg", 1001, {"group_id": 42, "message_text": "hello"}),)
    )
    result_committer = SimpleResultCommitter(error=WorkResultCommitError("delivery failed"))

    async def handler(_payload: dict) -> DirectWorkResult:
        return result

    worker = WorkJobWorker(
        store=store,
        owner="test-worker",
        handlers={"test": handler},
        result_committer=result_committer,
        retry_after_sec=0,
    )

    assert await worker.run_once() is True
    assert result_committer.results == [result]
    assert await store.claim(owner="other", lease_sec=1) is None
    assert (await store.stats())["dead_lettered"] == 1


@pytest.mark.asyncio
async def test_worker_handler_timeout_requeues_and_frees_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.core.platform.work_jobs.models import WorkJob
    from pallas.core.platform.work_jobs.observability import WorkAuxRuntimeMetrics
    from pallas.core.platform.work_jobs.store import MemoryWorkJobStore
    from pallas.core.platform.work_jobs.worker import WorkJobWorker

    store = MemoryWorkJobStore()
    await store.enqueue(WorkJob.create(kind="test", payload={}, idempotency_key="test:timeout"))

    async def handler(_payload: dict) -> None:
        await asyncio.Event().wait()

    metrics = WorkAuxRuntimeMetrics()
    worker = WorkJobWorker(
        store=store,
        owner="test-worker",
        handlers={"test": handler},
        handler_timeout_sec=0.05,
        retry_after_sec=0,
        metrics=metrics,
    )

    assert await worker.run_once() is True
    assert metrics.snapshot() == {
        "completed_since_start": 0,
        "failed_since_start": 1,
        "retried_since_start": 1,
        "dead_lettered_since_start": 0,
    }
    reclaimed = await store.claim(owner="replacement", lease_sec=1)
    assert reclaimed is not None
    assert reclaimed.attempts == 2


class SimpleResultCommitter:
    def __init__(self, error: Exception | None = None) -> None:
        self.results: list[DirectWorkResult] = []
        self.committed: list[tuple[str, str]] = []
        self.error = error

    async def commit(
        self,
        result: DirectWorkResult,
        *,
        job_kind: str = "",
        job_id: str = "",
    ) -> bool:
        self.results.append(result)
        self.committed.append((job_kind, job_id))
        if self.error is not None:
            raise self.error
        return True


@pytest.mark.asyncio
async def test_worker_requeues_a_failed_job() -> None:
    from pallas.core.platform.work_jobs.models import WorkJob
    from pallas.core.platform.work_jobs.observability import WorkAuxRuntimeMetrics
    from pallas.core.platform.work_jobs.store import MemoryWorkJobStore
    from pallas.core.platform.work_jobs.worker import WorkJobWorker

    store = MemoryWorkJobStore()
    await store.enqueue(WorkJob.create(kind="test", payload={}, idempotency_key="test:2"))

    async def handler(_payload: dict) -> None:
        raise RuntimeError("retry")

    metrics = WorkAuxRuntimeMetrics()
    worker = WorkJobWorker(
        store=store,
        owner="test-worker",
        handlers={"test": handler},
        retry_after_sec=0,
        metrics=metrics,
    )
    assert await worker.run_once() is True
    assert (await store.claim(owner="other", lease_sec=1)).attempts == 2
    assert metrics.snapshot() == {
        "completed_since_start": 0,
        "failed_since_start": 1,
        "retried_since_start": 1,
        "dead_lettered_since_start": 0,
    }


@pytest.mark.asyncio
async def test_worker_dead_letters_job_after_max_attempts() -> None:
    from pallas.core.platform.work_jobs.models import WorkJob
    from pallas.core.platform.work_jobs.observability import WorkAuxRuntimeMetrics
    from pallas.core.platform.work_jobs.store import MemoryWorkJobStore
    from pallas.core.platform.work_jobs.worker import WorkJobWorker

    store = MemoryWorkJobStore()
    await store.enqueue(WorkJob.create(kind="test", payload={}, idempotency_key="test:dead-letter"))

    async def handler(_payload: dict) -> None:
        raise RuntimeError("permanent failure")

    metrics = WorkAuxRuntimeMetrics()
    worker = WorkJobWorker(store=store, owner="worker", handlers={"test": handler}, max_attempts=1, metrics=metrics)
    assert await worker.run_once() is True
    assert await store.claim(owner="other", lease_sec=1) is None
    assert (await store.stats())["dead_lettered"] == 1
    assert metrics.snapshot() == {
        "completed_since_start": 0,
        "failed_since_start": 1,
        "retried_since_start": 0,
        "dead_lettered_since_start": 1,
    }


@pytest.mark.asyncio
async def test_worker_does_not_claim_kind_without_a_local_handler() -> None:
    from pallas.core.platform.work_jobs.models import WorkJob
    from pallas.core.platform.work_jobs.store import MemoryWorkJobStore
    from pallas.core.platform.work_jobs.worker import WorkJobWorker

    store = MemoryWorkJobStore()
    await store.enqueue(WorkJob.create(kind="new-kind", payload={}, idempotency_key="test:unknown"))

    worker = WorkJobWorker(store=store, owner="old-worker", handlers={}, retry_after_sec=0, max_attempts=1)

    assert await worker.run_once() is False
    assert (await store.stats())["pending"] == 1
    assert (await store.stats())["dead_lettered"] == 0


@pytest.mark.asyncio
async def test_worker_can_claim_one_registered_kind_without_touching_other_kinds() -> None:
    from pallas.core.platform.work_jobs.models import WorkJob
    from pallas.core.platform.work_jobs.store import MemoryWorkJobStore
    from pallas.core.platform.work_jobs.worker import WorkJobWorker

    class RecordingStore(MemoryWorkJobStore):
        claim_kinds: list[frozenset[str] | None]

        def __init__(self) -> None:
            super().__init__()
            self.claim_kinds = []

        async def claim_many(self, **kwargs):
            self.claim_kinds.append(kwargs.get("kinds"))
            return await super().claim_many(**kwargs)

    store = RecordingStore()
    for job_id in ("slow", "fast", "next"):
        await store.enqueue(WorkJob.create(kind="hot", payload={"id": job_id}, idempotency_key=f"lane:hot:{job_id}"))
    await store.enqueue(WorkJob.create(kind="cold", payload={}, idempotency_key="lane:cold"))
    await store.enqueue(WorkJob.create(kind="unknown", payload={}, idempotency_key="lane:unknown"))

    slow_started = asyncio.Event()
    release_slow = asyncio.Event()
    next_started = asyncio.Event()

    async def handler(payload):
        if payload["id"] == "slow":
            slow_started.set()
            await release_slow.wait()
        elif payload["id"] == "next":
            next_started.set()

    worker = WorkJobWorker(store=store, owner="lane-worker", handlers={"hot": handler, "cold": handler}, batch_size=2)

    assert await worker.run_once_for_kind("unknown") is False
    assert store.claim_kinds == []
    task = asyncio.create_task(worker.run_once_for_kind("hot"))
    await slow_started.wait()
    try:
        await asyncio.wait_for(next_started.wait(), timeout=0.5)
    finally:
        release_slow.set()
    assert await task is True
    assert store.claim_kinds == [frozenset({"hot"}), frozenset({"hot"})]
    assert (await store.stats())["pending"] == 2


@pytest.mark.asyncio
async def test_worker_completion_error_does_not_cancel_running_sibling() -> None:
    from pallas.core.platform.work_jobs.models import WorkJob
    from pallas.core.platform.work_jobs.store import MemoryWorkJobStore
    from pallas.core.platform.work_jobs.worker import WorkJobWorker

    completion_failed = asyncio.Event()
    slow_started = asyncio.Event()
    slow_finished = asyncio.Event()
    slow_cancelled = asyncio.Event()
    release_slow = asyncio.Event()

    class CompletionErrorStore(MemoryWorkJobStore):
        failed_once = False

        async def complete_many(self, **kwargs):
            if not self.failed_once:
                self.failed_once = True
                completion_failed.set()
                raise RuntimeError("completion failed")
            return await super().complete_many(**kwargs)

    store = CompletionErrorStore()
    for job_id in ("fast", "slow"):
        await store.enqueue(WorkJob.create(kind="hot", payload={"id": job_id}, idempotency_key=f"completion:{job_id}"))

    async def handler(payload):
        if payload["id"] != "slow":
            return
        slow_started.set()
        try:
            await release_slow.wait()
            slow_finished.set()
        except asyncio.CancelledError:
            slow_cancelled.set()
            raise

    worker = WorkJobWorker(store=store, owner="completion-error", handlers={"hot": handler}, batch_size=2)
    task = asyncio.create_task(worker.run_once_for_kind("hot"))
    try:
        await asyncio.wait_for(slow_started.wait(), timeout=0.5)
        await asyncio.wait_for(completion_failed.wait(), timeout=0.5)
        assert not slow_cancelled.is_set()
        release_slow.set()
        with pytest.raises(RuntimeError, match="completion failed"):
            await task
        assert slow_finished.is_set()
    finally:
        release_slow.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_worker_handlers_are_an_immutable_snapshot() -> None:
    from pallas.core.platform.work_jobs.store import MemoryWorkJobStore
    from pallas.core.platform.work_jobs.worker import WorkJobWorker

    async def handler(_payload):
        return None

    source_handlers = {"kind.a": handler}
    worker = WorkJobWorker(store=MemoryWorkJobStore(), owner="static-handlers", handlers=source_handlers)
    source_handlers.clear()
    source_handlers["kind.b"] = handler

    assert worker.lane_kinds == frozenset({"kind.a"})
    assert set(worker.handlers) == {"kind.a"}
    with pytest.raises(TypeError):
        worker.handlers["kind.a"] = handler
    with pytest.raises(AttributeError):
        worker.handlers = {"kind.b": handler}


@pytest.mark.asyncio
async def test_worker_renews_lease_while_handler_is_running() -> None:
    from pallas.core.platform.work_jobs.models import WorkJob
    from pallas.core.platform.work_jobs.store import MemoryWorkJobStore
    from pallas.core.platform.work_jobs.worker import WorkJobWorker

    store = MemoryWorkJobStore()
    await store.enqueue(WorkJob.create(kind="test", payload={}, idempotency_key="test:renew"))
    claimed_by_other: list[object] = []

    async def handler(_payload: dict) -> None:
        await asyncio.sleep(1.05)
        claimed_by_other.append(await store.claim(owner="other", lease_sec=1))

    worker = WorkJobWorker(store=store, owner="test-worker", handlers={"test": handler}, lease_sec=1)

    assert await worker.run_once() is True
    assert claimed_by_other == [None]


@pytest.mark.asyncio
@pytest.mark.parametrize("stalled", [False, True])
async def test_worker_cancels_handler_after_losing_its_lease(monkeypatch: pytest.MonkeyPatch, stalled: bool) -> None:
    from pallas.core.platform.work_jobs.models import WorkJob
    from pallas.core.platform.work_jobs.store import MemoryWorkJobStore
    from pallas.core.platform.work_jobs.worker import WorkJobWorker

    store = MemoryWorkJobStore()
    await store.enqueue(WorkJob.create(kind="test", payload={}, idempotency_key="test:lost-lease"))
    monkeypatch.setattr(store, "renew", lambda **_kwargs: asyncio.sleep(60 if stalled else 0, result=False))
    cancelled = asyncio.Event()

    async def handler(_payload: dict) -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    worker = WorkJobWorker(store=store, owner="worker", handlers={"test": handler}, lease_sec=1, retry_after_sec=0)

    assert await asyncio.wait_for(worker.run_once(), timeout=3) is True
    assert cancelled.is_set()
    assert await store.claim(owner="replacement", lease_sec=1) is not None


@pytest.mark.asyncio
async def test_worker_completes_handler_when_lease_check_finishes_in_same_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pallas.core.platform.work_jobs.models import WorkJob
    from pallas.core.platform.work_jobs.observability import WorkAuxRuntimeMetrics
    from pallas.core.platform.work_jobs.store import MemoryWorkJobStore
    from pallas.core.platform.work_jobs.worker import WorkJobWorker

    store = MemoryWorkJobStore()
    await store.enqueue(WorkJob.create(kind="test", payload={}, idempotency_key="test:simultaneous-completion"))

    async def lost_lease(_self, _job) -> None:
        return None

    monkeypatch.setattr(WorkJobWorker, "_renew_lease", lost_lease)
    metrics = WorkAuxRuntimeMetrics()
    worker = WorkJobWorker(
        store=store,
        owner="worker",
        handlers={"test": lambda _payload: asyncio.sleep(0)},
        metrics=metrics,
    )

    assert await worker.run_once() is True
    assert await store.claim(owner="replacement", lease_sec=1) is None
    assert metrics.snapshot() == {
        "completed_since_start": 1,
        "failed_since_start": 0,
        "retried_since_start": 0,
        "dead_lettered_since_start": 0,
    }


@pytest.mark.asyncio
async def test_worker_runs_claimed_batch_concurrently_and_acknowledges_it() -> None:
    from pallas.core.platform.work_jobs.models import WorkJob
    from pallas.core.platform.work_jobs.store import MemoryWorkJobStore
    from pallas.core.platform.work_jobs.worker import WorkJobWorker

    store = MemoryWorkJobStore()
    await store.enqueue(WorkJob.create(kind="test", payload={"id": 1}, idempotency_key="test:batch-worker:1"))
    await store.enqueue(WorkJob.create(kind="test", payload={"id": 2}, idempotency_key="test:batch-worker:2"))
    release = asyncio.Event()
    started = 0

    async def handler(_payload: dict) -> None:
        nonlocal started
        started += 1
        await release.wait()

    worker = WorkJobWorker(store=store, owner="test-worker", handlers={"test": handler}, batch_size=2)
    task = asyncio.create_task(worker.run_once())
    for _ in range(20):
        if started == 2:
            break
        await asyncio.sleep(0.01)
    release.set()

    assert await task is True
    assert started == 2
    assert await store.claim_many(owner="other", lease_sec=1, limit=2) == []


@pytest.mark.asyncio
async def test_worker_refills_a_completed_slot_while_another_job_is_still_running() -> None:
    from pallas.core.platform.work_jobs.models import WorkJob
    from pallas.core.platform.work_jobs.store import MemoryWorkJobStore
    from pallas.core.platform.work_jobs.worker import WorkJobWorker

    store = MemoryWorkJobStore()
    for job_id in ("slow", "fast", "next"):
        await store.enqueue(WorkJob.create(kind="test", payload={"id": job_id}, idempotency_key=f"test:{job_id}"))
    slow_started = asyncio.Event()
    release_slow = asyncio.Event()
    next_started = asyncio.Event()

    async def handler(payload: dict) -> None:
        if payload["id"] == "slow":
            slow_started.set()
            await release_slow.wait()
        elif payload["id"] == "next":
            next_started.set()

    worker = WorkJobWorker(store=store, owner="test-worker", handlers={"test": handler}, batch_size=2)
    run_task = asyncio.create_task(worker.run_once())
    await slow_started.wait()
    try:
        await asyncio.wait_for(next_started.wait(), timeout=0.1)
    finally:
        release_slow.set()
        await run_task

    assert next_started.is_set()

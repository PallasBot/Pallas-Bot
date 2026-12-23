"""后台任务 worker 的通用领取与确认循环。"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from nonebot import logger

from pallas.api.runtime import DirectWorkResult

from .observability import WorkAuxRuntimeMetrics

if TYPE_CHECKING:
    from .result_committer import WorkResultCommitter
    from .store import WorkJobStore

WorkJobHandler = Callable[[dict[str, Any]], Awaitable[DirectWorkResult | None]]
INTERACTIVE_KINDS = frozenset({"sing.submit", "sing.request_song", "tts.submit"})


def handler_budget(kind: str, timeout: float | None) -> float | None:
    if timeout is not None and kind in INTERACTIVE_KINDS:
        return min(timeout, 90.0)
    return timeout


class WorkJobClaimError(Exception):
    def __init__(self, original: Exception) -> None:
        self.original = original
        super().__init__(str(original))


class WorkJobWorker:
    """Handlers are an immutable snapshot for the worker lifetime."""

    def __init__(
        self,
        *,
        store: WorkJobStore,
        owner: str,
        handlers: dict[str, WorkJobHandler],
        lease_sec: float = 60.0,
        retry_after_sec: float = 5.0,
        batch_size: int = 1,
        max_attempts: int = 8,
        handler_timeout_sec: float | None = None,
        metrics: WorkAuxRuntimeMetrics | None = None,
        result_committer: WorkResultCommitter | None = None,
        kinds: frozenset[str] | None = None,
        exclude_kinds: frozenset[str] | None = None,
        bot_owner_ids: frozenset[int] | None = None,
        priority_tiers: tuple[frozenset[str], ...] | None = None,
    ) -> None:
        self.store = store
        self.owner = str(owner)
        self._handlers = MappingProxyType(dict(handlers))
        self.lease_sec = max(1.0, float(lease_sec))
        self.retry_after_sec = max(0.0, float(retry_after_sec))
        self.batch_size = max(1, int(batch_size))
        self.max_attempts = max(1, int(max_attempts))
        self.handler_timeout_sec = max(0.0, float(handler_timeout_sec)) if handler_timeout_sec is not None else None
        self._kinds = frozenset(self.handlers) if kinds is None else frozenset(kinds).intersection(self.handlers)
        self._exclude_kinds = frozenset(exclude_kinds) if exclude_kinds is not None else None
        self._bot_owner_ids = frozenset(int(q) for q in bot_owner_ids) if bot_owner_ids is not None else None
        self._priority_tiers = tuple(frozenset(tier) for tier in priority_tiers) if priority_tiers is not None else None
        self.metrics = metrics or WorkAuxRuntimeMetrics()
        if result_committer is None:
            from .result_committer import WorkResultCommitter

            result_committer = WorkResultCommitter(store=store)
        self.result_committer = result_committer

    @property
    def handlers(self) -> Mapping[str, WorkJobHandler]:
        return self._handlers

    @property
    def lane_kinds(self) -> frozenset[str]:
        return self._kinds - (self._exclude_kinds or frozenset())

    @property
    def lane_priority_tiers(self) -> tuple[frozenset[str], ...] | None:
        return self._priority_tiers

    def _claim_filters(self) -> dict[str, tuple[frozenset[str], ...] | frozenset]:
        filters: dict[str, tuple[frozenset[str], ...] | frozenset] = {}
        if self._kinds is not None:
            filters["kinds"] = self._kinds
        if self._exclude_kinds is not None:
            filters["exclude_kinds"] = self._exclude_kinds
        if self._bot_owner_ids is not None:
            filters["bot_owner_ids"] = self._bot_owner_ids
        if self._priority_tiers is not None:
            filters["priority_tiers"] = self._priority_tiers
        return filters

    async def run_once(self) -> bool:
        return await self._run_once(
            self._claim_filters(),
            batch_size=self.batch_size,
            max_refills=None,
            refill_when_idle=True,
        )

    async def run_once_for_kind(self, kind: str, *, max_jobs: int | None = None) -> bool:
        if kind not in self.lane_kinds:
            return False
        filters = self._claim_filters()
        filters["kinds"] = frozenset({kind})
        filters.pop("priority_tiers", None)
        batch_size = self.batch_size if max_jobs is None else min(self.batch_size, max(1, int(max_jobs)))
        return await self._run_once(
            filters,
            batch_size=batch_size,
            max_refills=1,
            refill_when_idle=False,
        )

    async def _run_once(
        self,
        claim_filters: dict[str, tuple[frozenset[str], ...] | frozenset],
        *,
        batch_size: int,
        max_refills: int | None,
        refill_when_idle: bool,
    ) -> bool:
        try:
            jobs = await self.store.claim_many(
                owner=self.owner,
                lease_sec=self.lease_sec,
                limit=batch_size,
                **claim_filters,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            raise WorkJobClaimError(exc) from exc
        if not jobs:
            return False
        logger.debug(
            "work aux: claimed [{}] jobs of kinds [{}] by owner [{}]",
            len(jobs),
            ",".join(sorted({job.kind for job in jobs})),
            self.owner,
        )
        tasks = {asyncio.create_task(self._run_job(job)): job for job in jobs}
        refill_slots = True
        refill_attempts = 0
        refill_error: Exception | None = None
        processing_error: Exception | None = None
        try:
            while tasks:
                completed_tasks, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                completed_jobs = []
                for task in completed_tasks:
                    job = tasks.pop(task)
                    try:
                        completed = task.result()
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        processing_error = processing_error or exc
                        refill_slots = False
                    else:
                        if completed:
                            completed_jobs.append(job)
                        else:
                            refill_slots = False
                if completed_jobs:
                    try:
                        completed_count = await self.store.complete_many(jobs=completed_jobs, owner=self.owner)
                        self.metrics.record_completed(completed_count)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        processing_error = processing_error or exc
                        refill_slots = False
                    else:
                        logger.debug(
                            "work aux: completed [{}] jobs of kinds [{}] by owner [{}]",
                            len(completed_jobs),
                            ",".join(sorted({job.kind for job in completed_jobs})),
                            self.owner,
                        )
                available_slots = batch_size - len(tasks)
                within_refill_budget = max_refills is None or refill_attempts < max_refills
                if (
                    processing_error is None
                    and refill_slots
                    and within_refill_budget
                    and available_slots > 0
                    and (tasks or refill_when_idle)
                ):
                    refill_attempts += 1
                    try:
                        next_jobs = await self.store.claim_many(
                            owner=self.owner,
                            lease_sec=self.lease_sec,
                            limit=available_slots,
                            **claim_filters,
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        refill_error = exc
                        refill_slots = False
                        continue
                    tasks.update({asyncio.create_task(self._run_job(job)): job for job in next_jobs})
            if processing_error is not None:
                raise processing_error
            if refill_error is not None:
                raise WorkJobClaimError(refill_error) from refill_error
            return True
        finally:
            if tasks:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    async def _run_handler_with_timeout(
        self,
        kind: str,
        handler: WorkJobHandler,
        payload: dict[str, Any],
    ) -> DirectWorkResult | None:
        """运行单个 handler；开启硬超时后，超时即抛 TimeoutError 交由调用方按失败处理。"""
        budget = handler_budget(kind, self.handler_timeout_sec)
        if budget is None:
            return await handler(payload)
        async with asyncio.timeout(budget) as deadline:
            result = await handler(payload)
        if deadline.expired():
            raise TimeoutError(f"handler ignored cancellation after {budget}s")
        return result

    async def _run_job(self, job) -> str | None:
        stats = self.metrics.by_kind.setdefault(job.kind, {"running": 0, "succeeded": 0, "failed": 0, "cancelled": 0})
        stats["running"] += 1
        stats["last_age_at_start_ms"] = max(0, int((time.time() - job.created_at) * 1000))
        start = time.monotonic()
        outcome = "failed"
        try:
            result = await self.execute_job(job)
            if result is not None:
                outcome = "succeeded"
            return result
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        finally:
            stats["running"] -= 1
            stats[outcome] += 1
            stats["last_duration_ms"] = int((time.monotonic() - start) * 1000)

    async def execute_job(self, job) -> str | None:
        handler = self.handlers.get(job.kind)
        if handler is None:
            logger.error("Work auxiliary service received unknown job kind [{}] with ID [{}].", job.kind, job.id)
            await self._fail_or_dead_letter(job, f"unknown job kind: {job.kind}")
            return None
        lease_task = asyncio.create_task(self._renew_lease(job), name=f"work_job_lease:{job.id}")
        payload = dict(job.payload)
        if job.kind == "sticker.label.visual":
            payload["job_id"] = job.id
        handler_task = asyncio.create_task(
            self._run_handler_with_timeout(job.kind, handler, payload),
            name=f"work_job_handler:{job.id}",
        )
        try:
            done, _ = await asyncio.wait((handler_task, lease_task), return_when=asyncio.FIRST_COMPLETED)
            if handler_task in done:
                result = await handler_task
                if result is not None:
                    if lease_task.done():
                        raise RuntimeError("lease renewal stopped before result submission")
                    await self.result_committer.commit(
                        result,
                        job_kind=job.kind,
                        job_id=job.id,
                    )
            elif lease_task in done:
                handler_task.cancel()
                await asyncio.gather(handler_task, return_exceptions=True)
                await lease_task
                raise RuntimeError("lease lost while handler was running")
        except Exception as exc:
            reason = str(exc) or type(exc).__name__
            logger.warning("Work auxiliary job of kind [{}] with ID [{}] failed: [{}].", job.kind, job.id, reason)
            self.metrics.record_failed()
            if getattr(exc, "committed", False):
                dead_lettered = await self.store.dead_letter(
                    job_id=job.id,
                    owner=self.owner,
                    lease_id=job.lease_id or "",
                    reason=str(exc),
                )
                if dead_lettered:
                    self.metrics.record_dead_lettered()
                    logger.error(
                        "Work auxiliary job [{}] of kind [{}] failed permanently [{}].",
                        job.id,
                        job.kind,
                        type(exc).__name__,
                    )
                return None
            if await self._fail_or_dead_letter(job, reason):
                logger.error(
                    "Work auxiliary job [{}] of kind [{}] failed permanently [{}].",
                    job.id,
                    job.kind,
                    type(exc).__name__,
                )
            return None
        finally:
            if not handler_task.done():
                handler_task.cancel()
                await asyncio.gather(handler_task, return_exceptions=True)
            lease_task.cancel()
            await asyncio.gather(lease_task, return_exceptions=True)
        return job.id

    async def _fail_or_dead_letter(self, job, reason: str) -> bool:
        if job.attempts >= self.max_attempts:
            dead_lettered = await self.store.dead_letter(
                job_id=job.id,
                owner=self.owner,
                lease_id=job.lease_id or "",
                reason=reason,
            )
            if dead_lettered:
                self.metrics.record_dead_lettered()
            return dead_lettered
        if await self.store.fail(
            job_id=job.id,
            owner=self.owner,
            lease_id=job.lease_id or "",
            retry_after_sec=self.retry_after_sec,
        ):
            self.metrics.record_retried()
        return False

    async def _renew_lease(self, job) -> None:
        while True:
            await asyncio.sleep(self.lease_sec / 3)
            async with asyncio.timeout(self.lease_sec / 3):
                if await self.store.renew(
                    job_id=job.id,
                    owner=self.owner,
                    lease_id=job.lease_id or "",
                    lease_sec=self.lease_sec,
                ):
                    continue
            logger.warning("Work auxiliary lease for job [{}] was lost by owner [{}].", job.id, self.owner)
            return

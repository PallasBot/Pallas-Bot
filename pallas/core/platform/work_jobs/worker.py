"""后台任务 worker 的通用领取与确认循环。"""

from __future__ import annotations

import asyncio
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
        return await self._run_once(self._claim_filters(), max_refills=None, refill_when_idle=True)

    async def run_once_for_kind(self, kind: str) -> bool:
        if kind not in self.lane_kinds:
            return False
        filters = self._claim_filters()
        filters["kinds"] = frozenset({kind})
        filters.pop("priority_tiers", None)
        return await self._run_once(filters, max_refills=1, refill_when_idle=False)

    async def _run_once(
        self,
        claim_filters: dict[str, tuple[frozenset[str], ...] | frozenset],
        *,
        max_refills: int | None,
        refill_when_idle: bool,
    ) -> bool:
        jobs = await self.store.claim_many(
            owner=self.owner,
            lease_sec=self.lease_sec,
            limit=self.batch_size,
            **claim_filters,
        )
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
        try:
            while tasks:
                completed_tasks, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                completed = [task.result() for task in completed_tasks]
                completed_jobs = [tasks[task] for task in completed_tasks if task.result()]
                for task in completed_tasks:
                    tasks.pop(task)
                if len(completed_jobs) != len(completed):
                    refill_slots = False
                if completed_jobs:
                    self.metrics.record_completed(await self.store.complete_many(jobs=completed_jobs, owner=self.owner))
                    logger.debug(
                        "work aux: completed [{}] jobs of kinds [{}] by owner [{}]",
                        len(completed_jobs),
                        ",".join(sorted({job.kind for job in completed_jobs})),
                        self.owner,
                    )
                available_slots = self.batch_size - len(tasks)
                within_refill_budget = max_refills is None or refill_attempts < max_refills
                if refill_slots and within_refill_budget and available_slots > 0 and (tasks or refill_when_idle):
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
            if refill_error is not None:
                raise refill_error
            return True
        finally:
            if tasks:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    async def _run_handler_with_timeout(
        self,
        handler: WorkJobHandler,
        payload: dict[str, Any],
    ) -> DirectWorkResult | None:
        """运行单个 handler；开启硬超时后，超时即抛 TimeoutError 交由调用方按失败处理。"""
        if self.handler_timeout_sec is None:
            return await handler(payload)
        return await asyncio.wait_for(handler(payload), timeout=self.handler_timeout_sec)

    async def _run_job(self, job) -> str | None:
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
            self._run_handler_with_timeout(handler, payload),
            name=f"work_job_handler:{job.id}",
        )
        try:
            done, _ = await asyncio.wait((handler_task, lease_task), return_when=asyncio.FIRST_COMPLETED)
            if handler_task in done:
                result = await handler_task
                if result is not None:
                    await self.result_committer.commit(
                        result,
                        job_kind=job.kind,
                        job_id=job.id,
                    )
            elif lease_task in done:
                handler_task.cancel()
                await asyncio.gather(handler_task, return_exceptions=True)
                self.metrics.record_failed()
                if await self.store.fail(
                    job_id=job.id,
                    owner=self.owner,
                    lease_id=job.lease_id or "",
                    retry_after_sec=self.retry_after_sec,
                ):
                    self.metrics.record_retried()
                return None
        except Exception as exc:
            logger.warning("Work auxiliary job of kind [{}] with ID [{}] failed: [{}].", job.kind, job.id, exc)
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
                return None
            await self._fail_or_dead_letter(job, str(exc))
            return None
        finally:
            if not handler_task.done():
                handler_task.cancel()
                await asyncio.gather(handler_task, return_exceptions=True)
            lease_task.cancel()
            await asyncio.gather(lease_task, return_exceptions=True)
        return job.id

    async def _fail_or_dead_letter(self, job, reason: str) -> None:
        if job.attempts >= self.max_attempts:
            dead_lettered = await self.store.dead_letter(
                job_id=job.id,
                owner=self.owner,
                lease_id=job.lease_id or "",
                reason=reason,
            )
            if dead_lettered:
                self.metrics.record_dead_lettered()
            return
        if await self.store.fail(
            job_id=job.id,
            owner=self.owner,
            lease_id=job.lease_id or "",
            retry_after_sec=self.retry_after_sec,
        ):
            self.metrics.record_retried()

    async def _renew_lease(self, job) -> None:
        while True:
            await asyncio.sleep(self.lease_sec / 3)
            if await self.store.renew(
                job_id=job.id,
                owner=self.owner,
                lease_id=job.lease_id or "",
                lease_sec=self.lease_sec,
            ):
                continue
            logger.warning("Work auxiliary lease for job [{}] was lost by owner [{}].", job.id, self.owner)
            return

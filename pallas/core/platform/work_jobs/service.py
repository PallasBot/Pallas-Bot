"""独立 work aux 的启动入口。"""

from __future__ import annotations

import asyncio
import math
import os
import socket
from typing import TYPE_CHECKING

from nonebot import logger

from .runtime import build_work_job_store
from .store import normalize_priority_tiers
from .worker import WorkJobClaimError, WorkJobWorker

if TYPE_CHECKING:
    from .worker import WorkJobHandler


def work_aux_concurrency() -> int:
    from pallas.core.foundation.config.repo_settings import repo_env_raw_value
    from pallas.core.foundation.db.pool_budget import cap_by_pg_pool

    raw = repo_env_raw_value("PALLAS_WORK_AUX_CONCURRENCY")
    try:
        requested = int(str(raw if raw is not None else "4").strip())
    except ValueError:
        requested = 4
    return cap_by_pg_pool(max(1, min(32, requested)), workload_fraction=0.15)


def work_aux_batch_sizes(concurrency: int) -> list[int]:
    total = max(1, int(concurrency))
    workers = math.ceil(total / 4)
    base, extra = divmod(total, workers)
    return [base + (1 if index < extra else 0) for index in range(workers)]


_WORK_HANDLER_TIMEOUT_DEFAULT_SEC = 600.0
_SHORT_WORK_KINDS = frozenset({"repeater.message", "repeater.learn", "image_cache.capture"})
_WorkerSpec = tuple[
    int,
    frozenset[str],
    frozenset[str] | None,
    tuple[frozenset[str], ...] | None,
]


def work_aux_worker_specs(
    concurrency: int,
    handler_kinds: frozenset[str],
    exclude_kinds: frozenset[str] | None,
    priority_tiers: tuple[frozenset[str], ...] | None,
) -> list[_WorkerSpec]:
    excluded = exclude_kinds or frozenset()
    active = handler_kinds - excluded
    short = active & _SHORT_WORK_KINDS
    interactive = (active & priority_tiers[0]) - short if priority_tiers else frozenset()
    specs = []
    if concurrency > 1 and interactive and active - interactive:
        specs.append((1, interactive, exclude_kinds, None))
        concurrency -= 1
        excluded |= interactive
        exclude_kinds = excluded
        active -= interactive
        if concurrency == 1 and short and active - short:
            return [*specs, (1, active, excluded, (short,))]

    if concurrency > 1 and short and active - short:
        short_capacity = (concurrency + 1) // 2
        other_capacity = concurrency - short_capacity
        specs.extend((size, short, exclude_kinds, None) for size in work_aux_batch_sizes(short_capacity))
        specs.extend(
            (size, active - short, excluded | short, priority_tiers) for size in work_aux_batch_sizes(other_capacity)
        )
    else:
        # When capacity cannot be split, avoid starving short jobs behind strict tiers.
        worker_priorities = None if short else priority_tiers
        specs.extend((size, active, exclude_kinds, worker_priorities) for size in work_aux_batch_sizes(concurrency))
    return specs


def work_handler_timeout_sec(explicit: float | None) -> float | None:
    """handler 硬超时兜底：显式传入优先，其次读取 env，都无则用默认值。"""
    from pallas.core.foundation.config.repo_settings import repo_env_raw_value

    if explicit is not None:
        return max(1.0, float(explicit))
    raw = repo_env_raw_value("PALLAS_WORK_HANDLER_TIMEOUT_SEC")
    if raw is None:
        return _WORK_HANDLER_TIMEOUT_DEFAULT_SEC
    try:
        parsed = float(str(raw).strip())
    except ValueError:
        logger.warning("Invalid PALLAS_WORK_HANDLER_TIMEOUT_SEC [{}], falling back to default.", raw)
        return _WORK_HANDLER_TIMEOUT_DEFAULT_SEC
    if parsed <= 0:
        return None
    return max(1.0, parsed)


_IDLE_BACKOFF_BASE_SEC = 0.2
_IDLE_BACKOFF_MAX_SEC = 2.0
_IDLE_BACKOFF_EXPONENT_CAP = 8
_CLAIM_TIMEOUT_COOLDOWN_SEC = 2.0
_CLAIM_ERROR_COOLDOWN_SEC = 1.0
_PROCESSING_ERROR_COOLDOWN_SEC = 1.0


def idle_backoff_seconds(idle_rounds: int) -> float:
    exponent = min(idle_rounds, _IDLE_BACKOFF_EXPONENT_CAP)
    return min(_IDLE_BACKOFF_MAX_SEC, _IDLE_BACKOFF_BASE_SEC * (1.5**exponent))


def work_lane_priority_groups(
    kinds: frozenset[str],
    priority_tiers: tuple[frozenset[str], ...] | None,
) -> tuple[frozenset[str], ...]:
    groups = normalize_priority_tiers(priority_tiers, kinds=kinds)
    fallback = kinds - frozenset().union(*groups)
    return (*groups, fallback) if fallback else groups


def next_due_work_kind(
    ordered_kinds: tuple[str, ...],
    priority_groups: tuple[frozenset[str], ...],
    empty_due_at: dict[str, float],
    cooldown_due_at: dict[str, float],
    *,
    now: float,
    cursor: int,
) -> tuple[str | None, int]:
    for group in priority_groups:
        due = {kind for kind in group if max(empty_due_at[kind], cooldown_due_at[kind]) <= now}
        for offset in range(len(ordered_kinds)):
            index = (cursor + offset) % len(ordered_kinds)
            kind = ordered_kinds[index]
            if kind in due:
                return kind, (index + 1) % len(ordered_kinds)
    return None, cursor


def is_work_claim_timeout(error: Exception) -> bool:
    from pallas.core.foundation.db.pool_budget import is_pg_pool_timeout_error

    if is_pg_pool_timeout_error(error):
        return True
    original = getattr(error, "orig", error)
    return getattr(original, "sqlstate", None) == "57014" or getattr(original, "pgcode", None) == "57014"


def log_work_lane_claim_error(kind: str, error: Exception, *, timed_out: bool) -> None:
    from nonebot import logger

    from pallas.core.foundation.logging import log_rate_limited

    category = "timeout" if timed_out else "error"
    message = (
        "Work auxiliary claim for kind [{}] timed out; retrying after cooldown [{}]s."
        if timed_out
        else "Work auxiliary claim for kind [{}] failed: [{}]."
    )
    args = (kind, _CLAIM_TIMEOUT_COOLDOWN_SEC) if timed_out else (kind, error)
    log_rate_limited(logger, "warning", f"work_aux_claim_{category}:{kind}", message, *args)


def log_work_lane_processing_error(kind: str, error: Exception) -> None:
    from nonebot import logger

    from pallas.core.foundation.logging import log_rate_limited

    log_rate_limited(
        logger,
        "warning",
        f"work_aux_processing:{kind}",
        "Work auxiliary processing for kind [{}] failed after claim: [{}]; backing off lane for [{}]s.",
        kind,
        error,
        _PROCESSING_ERROR_COOLDOWN_SEC,
    )


async def run_work_lane_consumer(
    worker: WorkJobWorker,
    *,
    kinds: frozenset[str],
    priority_tiers: tuple[frozenset[str], ...] | None = None,
    idle_backoff: bool = True,
) -> None:
    ordered_kinds = tuple(sorted(kinds))
    if not ordered_kinds:
        return
    priority_groups = work_lane_priority_groups(frozenset(ordered_kinds), priority_tiers)
    empty_rounds = dict.fromkeys(ordered_kinds, 0)
    empty_due_at = dict.fromkeys(ordered_kinds, 0.0)
    cooldown_due_at = dict.fromkeys(ordered_kinds, 0.0)
    loop = asyncio.get_running_loop()
    cursor = 0
    capacity = max(1, int(getattr(worker, "batch_size", 1)))
    tasks: dict[asyncio.Task[bool], tuple[str, int]] = {}
    poll_generations = dict.fromkeys(ordered_kinds, 0)
    observed_generations = dict.fromkeys(ordered_kinds, 0)

    try:
        while True:
            now = loop.time()
            while len(tasks) < capacity:
                kind, cursor = next_due_work_kind(
                    ordered_kinds,
                    priority_groups,
                    empty_due_at,
                    cooldown_due_at,
                    now=now,
                    cursor=cursor,
                )
                if kind is None:
                    break
                poll_generations[kind] += 1
                task = asyncio.create_task(
                    worker.run_once_for_kind(kind, max_jobs=1),
                    name=f"work_aux_lane_poll:{kind}",
                )
                tasks[task] = kind, poll_generations[kind]

            if not tasks:
                next_due = min(max(empty_due_at[item], cooldown_due_at[item]) for item in ordered_kinds)
                await asyncio.sleep(max(0.0, next_due - loop.time()))
                continue

            timeout = None
            if len(tasks) < capacity:
                next_due = min(max(empty_due_at[item], cooldown_due_at[item]) for item in ordered_kinds)
                timeout = max(0.0, next_due - loop.time())
            completed_tasks, _ = await asyncio.wait(
                tasks,
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in completed_tasks:
                kind, generation = tasks.pop(task)
                newest = generation > observed_generations[kind]
                observed_generations[kind] = max(observed_generations[kind], generation)
                try:
                    polled = task.result()
                except WorkJobClaimError as exc:
                    error = exc.original
                    timed_out = is_work_claim_timeout(error)
                    cooldown = _CLAIM_TIMEOUT_COOLDOWN_SEC if timed_out else _CLAIM_ERROR_COOLDOWN_SEC
                    cooldown_due_at[kind] = max(cooldown_due_at[kind], loop.time() + cooldown)
                    log_work_lane_claim_error(kind, error, timed_out=timed_out)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    cooldown_due_at[kind] = max(
                        cooldown_due_at[kind],
                        loop.time() + _PROCESSING_ERROR_COOLDOWN_SEC,
                    )
                    log_work_lane_processing_error(kind, exc)
                else:
                    if newest and polled:
                        empty_rounds[kind] = 0
                        empty_due_at[kind] = 0.0
                    elif newest:
                        empty_rounds[kind] += 1
                        delay = idle_backoff_seconds(empty_rounds[kind]) if idle_backoff else _IDLE_BACKOFF_BASE_SEC
                        empty_due_at[kind] = loop.time() + delay
    finally:
        if tasks:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def run_work_consumer(worker: WorkJobWorker, *, idle_backoff: bool = True) -> None:
    idle_rounds = 0
    while True:
        try:
            polled = await worker.run_once()
        except asyncio.CancelledError:
            raise
        except WorkJobClaimError as exc:
            timed_out = is_work_claim_timeout(exc.original)
            log_work_lane_claim_error("generic", exc.original, timed_out=timed_out)
            await asyncio.sleep(_CLAIM_TIMEOUT_COOLDOWN_SEC if timed_out else _CLAIM_ERROR_COOLDOWN_SEC)
            idle_rounds = 0
            continue
        except Exception as exc:
            reason = str(exc).strip()
            logger.warning(
                "work aux consumer loop crashed, will retry: {}{}",
                type(exc).__name__,
                f": {reason}" if reason else "",
            )
            polled = False
            idle_rounds = 0
        if polled:
            idle_rounds = 0
            continue
        idle_rounds += 1
        if not idle_backoff:
            await asyncio.sleep(_IDLE_BACKOFF_BASE_SEC)
            continue
        await asyncio.sleep(idle_backoff_seconds(idle_rounds))


async def run_work_status_publisher(store, *, consumers: int, metrics) -> None:
    from .observability import write_work_aux_status

    while True:
        try:
            from pallas.core.platform.federate.ingress_audit import federate_ingress_audit_summary_sync

            runtime_metrics = metrics.snapshot()
            runtime_metrics.update(await asyncio.to_thread(federate_ingress_audit_summary_sync))
            async with asyncio.timeout(10):
                stats = await store.stats()
            write_work_aux_status(
                consumers=consumers,
                stats=stats,
                runtime_metrics={**runtime_metrics, "by_kind": metrics.by_kind},
            )
        except Exception as exc:
            logger.warning("work aux status publish failed: {}", exc)
        await asyncio.sleep(5.0)


async def run_work_service(
    handlers: dict[str, WorkJobHandler],
    *,
    exclude_kinds: frozenset[str] | None = None,
    priority_tiers: tuple[frozenset[str], ...] | None = None,
    handler_timeout_sec: float | None = None,
) -> None:
    from pallas.core.foundation.db import get_db_backend, init_db, is_postgresql_backend
    from pallas.core.foundation.loop import install_loop_exception_logging
    from pallas.core.platform.work_jobs import pg_notify

    install_loop_exception_logging()
    backend = get_db_backend()
    await init_db()
    lane_local_polling = is_postgresql_backend()
    notify_completed = pg_notify.notify_delivery_ready
    if backend == "sqlite":
        notify_completed = None
        logger.info("SQLite work jobs use polling because the runtime has no cross-process notification channel.")
    store = build_work_job_store(
        completion_retention={"sticker_vision.select": "done"},
        notify_completed=notify_completed,
    )
    concurrency = work_aux_concurrency()
    handler_timeout_sec = work_handler_timeout_sec(handler_timeout_sec)
    owner_prefix = f"{socket.gethostname()}:{os.getpid()}"
    worker_specs = work_aux_worker_specs(concurrency, frozenset(handlers), exclude_kinds, priority_tiers)

    from .observability import WorkAuxRuntimeMetrics

    metrics = WorkAuxRuntimeMetrics()
    workers = [
        WorkJobWorker(
            store=store,
            owner=f"{owner_prefix}:{index}",
            handlers=handlers,
            batch_size=batch_size,
            metrics=metrics,
            kinds=kinds,
            exclude_kinds=worker_excluded,
            priority_tiers=worker_priorities,
            handler_timeout_sec=handler_timeout_sec,
        )
        for index, (batch_size, kinds, worker_excluded, worker_priorities) in enumerate(worker_specs)
    ]
    logger.info(
        "Work auxiliary service started with handlers [{}], consumers [{}], excluded kinds [{}], "
        "and priority tiers [{}].",
        sorted(handlers),
        concurrency,
        sorted(exclude_kinds) if exclude_kinds else None,
        [sorted(tier) for tier in priority_tiers] if priority_tiers else None,
    )
    async with asyncio.TaskGroup() as task_group:
        for index, worker in enumerate(workers):
            if lane_local_polling:
                consumer = run_work_lane_consumer(
                    worker,
                    kinds=worker.lane_kinds,
                    priority_tiers=worker.lane_priority_tiers,
                )
            else:
                consumer = run_work_consumer(worker)
            task_group.create_task(consumer, name=f"work_aux_consumer:{index}")
        task_group.create_task(
            run_work_status_publisher(store, consumers=concurrency, metrics=metrics),
            name="work_aux_status_publisher",
        )

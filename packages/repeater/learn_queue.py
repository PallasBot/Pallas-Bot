"""复读学习 outbox producer：主路径只捕获并有界入队。"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from nonebot import get_driver, logger

from pallas.core.foundation.db.runtime import is_postgresql_backend
from pallas.core.foundation.logging.throttle import log_rate_limited
from pallas.core.foundation.startup_report import register_startup_ready
from pallas.core.platform.multi_bot.group import claim_group_message_event
from pallas.core.platform.work_jobs.models import InvalidWorkJobPayloadError, WorkJob, normalize_work_job_batch
from pallas.core.platform.work_jobs.runtime import build_work_job_store

from .learn_runtime_config import get_repeater_learn_runtime_config

if TYPE_CHECKING:
    from nonebot.adapters.onebot.v11 import GroupMessageEvent

    from .model import Chat

_LEARN_PLUGIN = "repeater_learn"
_outbox_ready = asyncio.Event()
_queue: asyncio.Queue[WorkJob] | None = None
_message_queue: asyncio.Queue[WorkJob] | None = None
_sem: asyncio.Semaphore | None = None
_sem_limit: int | None = None
_worker_tasks: list[asyncio.Task[None]] = []
_learn_pool_wait_spins: int = 0
_LIFECYCLE_BOUND = False
_FLUSH_BATCH_SIZE = 64
_SHUTDOWN_DRAIN_SEC = 0.2
_OUTBOX_RETRY_BASE_SEC = 0.2
_OUTBOX_RETRY_MAX_SEC = 30.0


def drain_learn_pause_stats() -> int:
    global _learn_pool_wait_spins
    spins = _learn_pool_wait_spins
    _learn_pool_wait_spins = 0
    return spins


async def wait_pg_pool_headroom_for_learn() -> None:
    global _learn_pool_wait_spins
    from pallas.core.foundation.db.pool_budget import pg_pool_under_pressure

    while pg_pool_under_pressure(threshold=0.25):
        _learn_pool_wait_spins += 1
        await asyncio.sleep(0.2)


def learn_queue_pressure_threshold() -> int:
    """队列到达该水位时优先保护接话，跳过新增 learn。"""
    # learn 队列一旦堆高，后续还会连带压住 image cache / corpus prefetch
    # 这里提前刹车，让主循环更快恢复，而不是把回填吞吐吃满。
    return max(64, learn_queue_max_size() // 16)


def learn_concurrency() -> int:
    from pallas.core.foundation.db.pool_budget import pg_pool_capacity

    requested = get_repeater_learn_runtime_config().learn_concurrency
    # learn 会持续制造本地写入、cache invalidate 与镜像回填，实际比普通后台 IO 更容易拖慢主循环。
    # 0.03 比例在容量 ≤33 的池上会归零（20*0.03<1），下限提到 2 保证小池也能并行消化 outbox。
    ceiling = max(2, int(pg_pool_capacity() * 0.03))
    return max(1, min(int(requested), ceiling))


def learn_queue_max_size() -> int:
    return get_repeater_learn_runtime_config().learn_queue_max_size


def clear_repeater_learn_runtime_state() -> None:
    """清信号量/队列缓存；配合 WebUI 热重载或 worker 重启。"""
    global _queue, _message_queue, _sem, _sem_limit, _outbox_ready
    _outbox_ready = asyncio.Event()
    _sem = None
    _sem_limit = None
    _queue = None
    _message_queue = None


def learn_sem() -> asyncio.Semaphore:
    global _sem, _sem_limit
    limit = learn_concurrency()
    if _sem is None or _sem_limit != limit:
        _sem = asyncio.Semaphore(limit)
        _sem_limit = limit
    return _sem


def learn_queue() -> asyncio.Queue[WorkJob]:
    global _queue
    if _queue is None:
        _queue = asyncio.Queue(maxsize=learn_queue_max_size())
    return _queue


def message_queue() -> asyncio.Queue[WorkJob]:
    """message 落库独立队列，与 learn 共享 worker 但消费优先。"""
    global _message_queue
    if _message_queue is None:
        _message_queue = asyncio.Queue(maxsize=learn_queue_max_size())
    return _message_queue


def learn_queue_under_pressure() -> bool:
    return learn_queue().qsize() >= learn_queue_pressure_threshold()


def learn_pressure_reason() -> str | None:
    from pallas.core.foundation.db.pool_budget import pg_pool_under_pressure
    from pallas.core.platform.ingress.message_load import learn_shed_reason

    if reason := learn_shed_reason():
        return f"shed_{reason}"
    # 消息优先落库，但不挤占学习的一批缓冲；任一队列积压时停止扩张。
    if pg_pool_under_pressure(threshold=0.55) or (
        pg_pool_under_pressure(threshold=0.25)
        and max(learn_queue().qsize(), message_queue().qsize()) >= _FLUSH_BATCH_SIZE
    ):
        return "pg"
    return "queue" if learn_queue_under_pressure() else None


def is_nul_payload_error(exc: Exception) -> bool:
    return "\\u0000 cannot be converted to text" in str(exc)


async def run_learn_consumer() -> None:
    while True:
        first = await _next_outbox_job()
        jobs = [first]
        try:
            while len(jobs) < _FLUSH_BATCH_SIZE:
                try:
                    jobs.append(_next_outbox_job_nowait())
                except asyncio.QueueEmpty:
                    break
            pending, invalid_count = normalize_work_job_batch(jobs) if is_postgresql_backend() else (jobs, 0)
            if invalid_count:
                log_rate_limited(
                    logger,
                    "warning",
                    "repeater.learn.outbox.invalid_payload",
                    "Repeater outbox discarded [{}] permanently invalid jobs",
                    invalid_count,
                )
            retry_delay = min(_OUTBOX_RETRY_BASE_SEC, _OUTBOX_RETRY_MAX_SEC)
            while pending:
                try:
                    await wait_pg_pool_headroom_for_learn()
                    await build_work_job_store().enqueue_many(pending)
                    from pallas.core.platform.ingress.hotpath_metrics import record_learn_persisted

                    record_learn_persisted(len(pending))
                    break
                except InvalidWorkJobPayloadError as exc:
                    pending, invalid_count = normalize_work_job_batch(pending)
                    if invalid_count:
                        log_rate_limited(
                            logger,
                            "warning",
                            "repeater.learn.outbox.invalid_payload",
                            "Repeater outbox discarded [{}] permanently invalid jobs",
                            invalid_count,
                        )
                        continue
                    error_class = type(exc).__name__
                except Exception as exc:
                    if is_postgresql_backend() and is_nul_payload_error(exc):
                        pending, invalid_count = normalize_work_job_batch(pending)
                        if invalid_count:
                            log_rate_limited(
                                logger,
                                "warning",
                                "repeater.learn.outbox.invalid_payload",
                                "Repeater outbox discarded [{}] permanently invalid jobs",
                                invalid_count,
                            )
                            if not pending:
                                break
                    error_class = type(exc).__name__
                log_rate_limited(
                    logger,
                    "warning",
                    "repeater.learn.outbox.retry",
                    "Repeater outbox batch with [{}] jobs failed ([{}]); retrying",
                    len(pending),
                    error_class,
                )
                await asyncio.sleep(retry_delay)
                retry_delay = min(retry_delay * 2, _OUTBOX_RETRY_MAX_SEC)
        except asyncio.CancelledError:
            from pallas.core.platform.ingress.hotpath_metrics import record_learn_dropped_shutdown

            record_learn_dropped_shutdown(len(jobs))
            raise
        finally:
            for _job in jobs:
                _source_queue_for(_job).task_done()


async def _next_outbox_job() -> WorkJob:
    """任一队列入队均唤醒消费者；抢到任务前始终优先检查消息。"""
    while True:
        try:
            return _next_outbox_job_nowait()
        except asyncio.QueueEmpty:
            _outbox_ready.clear()
            await _outbox_ready.wait()


def _next_outbox_job_nowait() -> WorkJob:
    try:
        return message_queue().get_nowait()
    except asyncio.QueueEmpty:
        return learn_queue().get_nowait()


def _source_queue_for(job: WorkJob) -> asyncio.Queue[WorkJob]:
    """按 job 归属找源队列，确保 task_done 落在正确队列。"""
    if job.kind == "repeater.message":
        return message_queue()
    return learn_queue()


async def enqueue_repeater_learn(chat: Chat, event: GroupMessageEvent) -> bool:
    """抢占成功后先保证 message 落库，再按压力保护入队 learn。"""
    from pallas.core.platform.ingress.hotpath_metrics import record_learn_skip
    from pallas.core.platform.ingress.reply_coordination import trace_repeater

    def skip(reason: str) -> bool:
        record_learn_skip(reason)
        trace_repeater(event, "learn", reason)
        return False

    if not await claim_group_message_event(_LEARN_PLUGIN, event, int(event.self_id)):
        return skip("claim")
    observe_quoted_semantic_style_feedback(event)

    from .learner import Learner

    message_dict = await Learner.capture_message_for_persist(chat.chat_data)
    if message_dict is None:
        return skip("ineligible")
    enqueue_message_persist_job(message_dict, event)
    from .config import get_repeater_config

    if not get_repeater_config().for_group(event.group_id).repeater_learn_enabled:
        return skip("disabled")
    from pallas.core.platform.ingress.message_load import chat_shed_reason

    under_lane = chat_shed_reason() == "lane"
    if reason := learn_pressure_reason():
        return skip(reason)
    from .model import Chat

    payload = await Learner.capture_for_work(chat.chat_data, Chat._topics_lock, Chat._recent_topics)
    if payload is None:
        return skip("ineligible")
    job = WorkJob.create(
        kind="repeater.learn",
        payload=payload.to_dict(),
        idempotency_key=f"repeater.learn:{int(event.group_id)}:{int(event.message_id)}:{int(event.self_id)}",
    )
    try:
        learn_queue().put_nowait(job)
        _outbox_ready.set()
    except asyncio.QueueFull:
        return skip("full")
    from pallas.core.platform.ingress.hotpath_metrics import record_learn_buffered, record_learn_enqueued

    record_learn_enqueued(under_lane=under_lane)
    trace_repeater(event, "learn", "enqueued")
    record_learn_buffered()
    return True


def enqueue_message_persist_job(message_dict: dict[str, object], event: GroupMessageEvent) -> bool:
    """message 落库独立于 learn 压力：进独立队列，由同一批 worker 优先消费。"""
    from pallas.core.platform.ingress.message_recorder import message_persisted

    if message_persisted(event, message_dict):
        from pallas.core.platform.ingress.hotpath_metrics import record_message_persist_reused

        record_message_persist_reused()
        return True
    job = WorkJob.create(
        kind="repeater.message",
        payload={"message": message_dict},
        idempotency_key=f"repeater.message:{int(event.self_id)}:{int(event.group_id)}:{int(event.message_id)}",
    )
    try:
        message_queue().put_nowait(job)
        _outbox_ready.set()
    except asyncio.QueueFull:
        from pallas.core.platform.ingress.hotpath_metrics import record_message_persist_skipped_full

        record_message_persist_skipped_full()
        return False
    from pallas.core.platform.ingress.hotpath_metrics import record_message_persist_buffered

    record_message_persist_buffered()
    return True


def observe_quoted_semantic_style_feedback(event: GroupMessageEvent) -> object | None:
    replied_message_id = 0
    for segment in getattr(event, "message", ()):
        if segment.type == "reply" and str(segment.data.get("id") or "").isdigit():
            replied_message_id = int(segment.data["id"])
            break
    if replied_message_id <= 0:
        return
    from pallas.product.llm.reply_snapshot import record_quoted_semantic_style_feedback

    return record_quoted_semantic_style_feedback(
        bot_id=int(event.self_id),
        group_id=int(event.group_id),
        replied_bot_message_id=replied_message_id,
        following_created_at=int(event.time),
        following_user_id=int(event.user_id),
        following_text=str(event.get_plaintext() or "").strip(),
    )


def _learn_workers_running() -> bool:
    return bool(_worker_tasks) and any(not t.done() for t in _worker_tasks)


async def start_repeater_learn_worker() -> None:
    global _worker_tasks
    if _learn_workers_running():
        return
    await stop_repeater_learn_worker()
    _worker_tasks = [
        asyncio.create_task(run_learn_consumer(), name=f"repeater_learn_outbox_writer:{index}")
        for index in range(learn_concurrency())
    ]
    logger.debug(
        "repeater learn outbox writer started: queue_max={} workers={}",
        learn_queue_max_size(),
        len(_worker_tasks),
    )


def discard_buffered_repeater_jobs() -> None:
    dropped = 0
    for source in (message_queue(), learn_queue()):
        while True:
            try:
                source.get_nowait()
            except asyncio.QueueEmpty:
                break
            source.task_done()
            dropped += 1
    if dropped:
        from pallas.core.platform.ingress.hotpath_metrics import record_learn_dropped_shutdown

        record_learn_dropped_shutdown(dropped)


async def stop_repeater_learn_worker() -> None:
    global _worker_tasks
    tasks = list(_worker_tasks)
    _worker_tasks = []
    if tasks:
        try:
            await asyncio.wait_for(
                asyncio.gather(message_queue().join(), learn_queue().join()), timeout=_SHUTDOWN_DRAIN_SEC
            )
        except TimeoutError:
            pass
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    discard_buffered_repeater_jobs()


async def reload_repeater_learn_worker_runtime() -> None:
    """WebUI 保存 learn 配置后：失效缓存并重启 worker。"""
    from .learn_runtime_config import clear_repeater_learn_runtime_config_cache

    await stop_repeater_learn_worker()
    clear_repeater_learn_runtime_config_cache()
    clear_repeater_learn_runtime_state()
    await start_repeater_learn_worker()
    logger.info(
        "repeater learn runtime reloaded: queue_max={}",
        learn_queue_max_size(),
    )


def bind_repeater_learn_lifecycle() -> None:
    global _LIFECYCLE_BOUND
    if _LIFECYCLE_BOUND:
        return
    _LIFECYCLE_BOUND = True
    driver = get_driver()

    @driver.on_startup
    async def _on_startup():
        from .model import warmup_keyword_extraction

        await asyncio.to_thread(warmup_keyword_extraction)
        await start_repeater_learn_worker()
        register_startup_ready(
            "复读学习队列",
            f"worker [{len(_worker_tasks)}] | 队列上限 [{learn_queue_max_size()}]",
        )

    @driver.on_shutdown
    async def _on_shutdown():
        await stop_repeater_learn_worker()

"""Hub 周期语料扫库。"""

from __future__ import annotations

from datetime import datetime, timedelta

from nonebot import get_driver, logger
from nonebot_plugin_apscheduler import scheduler

from pallas.core.foundation.startup_report import register_startup_scheduled, register_startup_skipped
from pallas.core.platform.bot_runtime.roles import is_sharded_worker
from pallas.product.llm.corpus_contamination import (
    corpus_cleanup_interval_sec,
    corpus_cleanup_scheduled_enabled,
    run_corpus_contamination_cleanup,
)

_JOB_ID = "corpus_contamination_cleanup"
_LIFECYCLE_BOUND = False


def corpus_cleanup_scheduler_skip_reason() -> str | None:
    if is_sharded_worker():
        return "分片 worker 不运行周期语料清理"
    if not corpus_cleanup_scheduled_enabled():
        return "周期语料清理未启用"
    from pallas.core.foundation.db import get_db_backend

    backend = get_db_backend()
    if backend == "sqlite":
        return "SQLite 暂不支持周期语料清理"
    if backend not in {"postgresql", "mongodb"}:
        return f"数据库后端 [{backend}] 不支持周期语料清理"
    return None


def should_run_corpus_cleanup_scheduler() -> bool:
    return corpus_cleanup_scheduler_skip_reason() is None


async def run_corpus_cleanup_round() -> None:
    if not should_run_corpus_cleanup_scheduler():
        return
    try:
        report = await run_corpus_contamination_cleanup(apply=True, preview_limit=5)
    except Exception:
        logger.exception("语料污染周期扫库失败")
        return
    if report.deleted_answer_messages or report.deleted_message_history:
        logger.info(
            "Corpus contamination periodic scan completed with [{}] answer messages, [{}] empty answers, "
            "and [{}] message-history entries",
            report.deleted_answer_messages,
            report.deleted_empty_answers,
            report.deleted_message_history,
        )


async def start_corpus_cleanup_job() -> None:
    if reason := corpus_cleanup_scheduler_skip_reason():
        register_startup_skipped("语料污染扫库", reason)
        return
    if scheduler.get_job(_JOB_ID):
        scheduler.remove_job(_JOB_ID)
    interval_sec = corpus_cleanup_interval_sec()
    scheduler.add_job(
        run_corpus_cleanup_round,
        trigger="interval",
        seconds=interval_sec,
        id=_JOB_ID,
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=600,
        next_run_time=datetime.now() + timedelta(seconds=300),
    )
    logger.debug("Corpus cleanup scan: interval [{}s]", interval_sec)
    register_startup_scheduled("语料污染扫库", f"间隔 [{interval_sec}s]")


async def reload_corpus_cleanup_job() -> None:
    if scheduler.get_job(_JOB_ID):
        scheduler.remove_job(_JOB_ID)
    if should_run_corpus_cleanup_scheduler():
        await start_corpus_cleanup_job()


def bind_corpus_cleanup_lifecycle() -> None:
    global _LIFECYCLE_BOUND
    if _LIFECYCLE_BOUND:
        return
    _LIFECYCLE_BOUND = True
    driver = get_driver()

    @driver.on_startup
    async def _on_startup() -> None:
        await start_corpus_cleanup_job()

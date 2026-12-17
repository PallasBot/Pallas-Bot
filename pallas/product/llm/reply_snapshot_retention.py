"""回复注入快照周期清理。"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

from nonebot import get_driver, logger
from nonebot_plugin_apscheduler import scheduler

from pallas.core.foundation.startup_report import register_startup_scheduled
from pallas.product.llm.reply_snapshot import compact_reply_snapshots

_JOB_ID = "llm_reply_snapshot_retention"
_RETENTION_DAYS = 7
_INTERVAL_SEC = 86400
_LIFECYCLE_BOUND = False


async def run_reply_snapshot_retention_round() -> None:
    try:
        report = await asyncio.to_thread(compact_reply_snapshots, retention_days=_RETENTION_DAYS)
    except Exception:
        logger.exception("LLM reply snapshot retention cleanup failed")
        return
    if report.get("removed"):
        logger.info(
            "LLM reply snapshot retention removed [{}] snapshots, retained [{}] of [{}]",
            report.get("removed"),
            report.get("retained"),
            report.get("total"),
        )


async def start_reply_snapshot_retention_job() -> None:
    if scheduler.get_job(_JOB_ID):
        scheduler.remove_job(_JOB_ID)
    scheduler.add_job(
        run_reply_snapshot_retention_round,
        trigger="interval",
        seconds=_INTERVAL_SEC,
        id=_JOB_ID,
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=600,
        next_run_time=datetime.now() + timedelta(seconds=300),
    )
    logger.debug(
        "Reply snapshot retention: interval [{}s], retention [{}d]",
        _INTERVAL_SEC,
        _RETENTION_DAYS,
    )
    register_startup_scheduled("回复快照清理", f"间隔 [{_INTERVAL_SEC}s] 保留 [{_RETENTION_DAYS}d]")


async def reload_reply_snapshot_retention_job() -> None:
    if scheduler.get_job(_JOB_ID):
        scheduler.remove_job(_JOB_ID)
    await start_reply_snapshot_retention_job()


def bind_reply_snapshot_retention_lifecycle() -> None:
    global _LIFECYCLE_BOUND
    if _LIFECYCLE_BOUND:
        return
    _LIFECYCLE_BOUND = True
    driver = get_driver()

    @driver.on_startup
    async def _on_startup() -> None:
        await start_reply_snapshot_retention_job()

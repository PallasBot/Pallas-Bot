"""Periodic cleanup of versioned LLM observability files."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

from nonebot import get_driver, logger
from nonebot_plugin_apscheduler import scheduler

from pallas.core.foundation.startup_report import register_startup_scheduled, register_startup_skipped
from pallas.core.platform.bot_runtime.roles import is_sharded_worker
from pallas.product.llm.runtime_retention import prune_llm_observability_files

_JOB_ID = "llm_observability_retention"
_LIFECYCLE_BOUND = False


def should_run_llm_observability_retention() -> bool:
    return not is_sharded_worker()


async def run_llm_observability_retention_round() -> None:
    if not should_run_llm_observability_retention():
        return
    try:
        report = await asyncio.to_thread(prune_llm_observability_files)
    except Exception:
        logger.exception("LLM observability retention failed; chat behavior is unchanged")
        return
    if report["snapshots"] or report["telemetry"] or report["traces"]:
        logger.info(
            "LLM observability retention removed [{}] snapshots, [{}] telemetry files, and [{}] trace files",
            report["snapshots"],
            report["telemetry"],
            report["traces"],
        )


async def start_llm_observability_retention_job() -> None:
    if not should_run_llm_observability_retention():
        register_startup_skipped("LLM 观测数据保留", "reason=worker")
        return
    scheduler.add_job(
        run_llm_observability_retention_round,
        trigger="interval",
        hours=6,
        id=_JOB_ID,
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=600,
        next_run_time=datetime.now() + timedelta(minutes=5),
    )
    register_startup_scheduled("LLM 观测数据保留", "每 6 小时检查一次")


def bind_llm_observability_retention_lifecycle() -> None:
    global _LIFECYCLE_BOUND
    if _LIFECYCLE_BOUND or is_sharded_worker():
        return
    _LIFECYCLE_BOUND = True
    driver = get_driver()

    @driver.on_startup
    async def _on_startup() -> None:
        try:
            await start_llm_observability_retention_job()
        except Exception as exc:
            logger.warning(
                "LLM observability retention scheduling failed; chat behavior is unchanged [{}]",
                type(exc).__name__,
            )

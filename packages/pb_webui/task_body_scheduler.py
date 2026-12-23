"""Expire task bodies even when the console has no active readers."""

from __future__ import annotations

import asyncio
from datetime import datetime

from nonebot import logger
from nonebot_plugin_apscheduler import scheduler

from pallas.core.foundation.task_body_observation import cleanup_task_bodies


async def run_task_body_cleanup() -> None:
    try:
        await asyncio.to_thread(cleanup_task_bodies)
    except Exception:  # noqa: BLE001
        logger.warning("Task message diagnostics cleanup failed")


def install_task_body_cleanup() -> None:
    scheduler.add_job(
        run_task_body_cleanup,
        "interval",
        minutes=1,
        next_run_time=datetime.now().astimezone(),
        id="pallas_task_body_cleanup",
        replace_existing=True,
    )

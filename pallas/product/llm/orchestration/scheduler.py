from __future__ import annotations

import asyncio
import time

from nonebot import logger

from .task_store import TaskStoreError, create_task, list_tasks, settle_due_reminders, update_task_status

_POLL_INTERVAL_SEC = 15


def register_once(
    name: str,
    *,
    run_at: int,
    payload: dict | None = None,
    group_id: int | None = None,
    user_id: int | None = None,
):
    return create_task(name, payload, group_id=group_id, user_id=user_id, run_at=run_at)


def register_interval(
    name: str,
    *,
    interval_sec: int,
    payload: dict | None = None,
    group_id: int | None = None,
    user_id: int | None = None,
):
    interval = max(1, interval_sec)
    return create_task(
        name,
        payload,
        group_id=group_id,
        user_id=user_id,
        run_at=int(time.time()) + interval,
        interval_sec=interval_sec,
    )


def list_due_tasks(now: int | None = None):
    current = int(time.time()) if now is None else int(now)
    return [task for task in list_tasks(status="pending") if task.run_at is None or task.run_at <= current]


def mark_task_done(task_id: str):
    return update_task_status(task_id, "done")


def run_due_tasks(*, now: int | None = None) -> int:
    return settle_due_reminders(now=now)


def poll_due_tasks():
    return list_due_tasks()


async def run_task_worker() -> None:
    while True:
        try:
            await asyncio.to_thread(run_due_tasks)
        except TaskStoreError as exc:
            logger.warning("到期任务轮询失败，任务存储未变更：{}", exc)
        await asyncio.sleep(_POLL_INTERVAL_SEC)

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING

from nonebot import get_bot, logger

from .task_store import (
    TaskStoreError,
    claim_due_wake,
    create_task,
    finish_wake,
    list_tasks,
    settle_due_reminders,
    update_task_status,
)

if TYPE_CHECKING:
    from .models import TaskRecord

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


async def generate_wake_reply(task: TaskRecord) -> str:
    from pallas.product.llm.config import get_llm_config
    from pallas.product.llm.persona_output_firewall import (
        persona_output_firewall_policy_from_data,
        resolve_persona_output,
    )
    from pallas.product.llm.provider_client import complete_chat_message
    from pallas.product.llm.session_store import build_llm_chat_messages

    cfg = get_llm_config()
    topic = task.payload["text"]
    history = await build_llm_chat_messages(task.bot_id, task.group_id, task.user_id, topic, cfg=cfg)
    if not history:
        return ""
    # A wake is terminal: no tool bundle or further scheduling on this turn.
    response = await complete_chat_message(
        [
            {
                "role": "system",
                "content": "上次约定的时间已到。结合原会话，直接简短地跟进最后一条事项，不要再次安排任务。",
            },
            *({"role": item.role, "content": item.content} for item in history),
        ],
        model="",
        task="llm_chat",
        cfg=cfg,
        telemetry_context={"request_id": task.task_id},
    )
    policy = persona_output_firewall_policy_from_data(cfg.llm_persona_output_firewall)
    return resolve_persona_output(
        str(response.get("content") or ""),
        policy=policy,
        self_aliases=[],
        fallback_text="",
        retry_count=policy.max_retries,
        current_user_text=topic,
    ).text


async def deliver_wake(task: TaskRecord) -> str | None:
    from pallas.product.llm.availability import llm_chat_exit_gate_reason
    from pallas.product.llm.delivery import deliver_llm_callback_success

    bot_id = str(task.bot_id)
    try:
        bot = get_bot(bot_id)
    except (KeyError, ValueError):
        return "bot_unavailable"
    if str(getattr(bot, "self_id", "")) != bot_id:
        return "bot_unavailable"
    if reason := await llm_chat_exit_gate_reason(task.bot_id, task.group_id):
        return reason
    text = await generate_wake_reply(task)
    if not text.strip():
        return "wake_empty_reply"
    if get_bot(bot_id) is not bot:
        return "bot_changed"
    outcome = await deliver_llm_callback_success(
        task.task_id,
        {"task_type": "llm_chat", "bot_id": task.bot_id, "group_id": task.group_id, "user_id": task.user_id},
        bot=bot,
        bot_id=task.bot_id,
        bot_id_str=bot_id,
        group_id=task.group_id,
        text=text,
        parsed_agent_trace=None,
        history_summary=None,
        history_keep_messages=None,
    )
    return None if outcome.text_delivered else f"delivery_{outcome.status}"


async def run_due_wakes(*, now: int | None = None) -> None:
    while task := await asyncio.to_thread(claim_due_wake, now=now):
        error = "wake_interrupted"
        try:
            error = await asyncio.wait_for(deliver_wake(task), timeout=120)
        except Exception as exc:
            error = f"wake_{type(exc).__name__}"
            logger.warning("Session wake [{}] failed with [{}]", task.task_id, error)
        finally:
            await asyncio.to_thread(finish_wake, task, error)


async def run_task_worker() -> None:
    while True:
        try:
            await asyncio.to_thread(run_due_tasks)
            await run_due_wakes()
        except TaskStoreError as exc:
            logger.warning("Due task polling failed with [{}]", exc)
        await asyncio.sleep(_POLL_INTERVAL_SEC)

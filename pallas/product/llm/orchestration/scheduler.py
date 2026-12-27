from __future__ import annotations

import asyncio
import json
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
    """清理旧任务类型与已过期记录；实际到期投递由 run_due_wakes 完成。"""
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
    payload = task.payload if isinstance(task.payload, dict) else {}
    if task.name == "background_result":
        topic = str(payload.get("summary") or payload.get("text") or "").strip()
        fallback = topic or "后台任务已完成。"
        tool = str(payload.get("tool") or "工具")
        status = str(payload.get("status") or "completed")
        result = payload.get("result")
        result_text = json.dumps(result, ensure_ascii=False, default=str)[:1200] if result else ""
        error = str(payload.get("error") or "").strip()
        system_prompt = (
            "后台工具任务已完成。根据下面的结果，用自然简短的中文向用户补充结论；"
            "不要再次调用工具，不要编造结果中没有的内容；失败或没有可用结果时如实说明。"
        )
        topic = "\n".join(
            part
            for part in (
                f"工具：{tool}",
                f"状态：{status}",
                f"摘要：{fallback}",
                f"错误：{error}" if error else "",
                f"结果：{result_text}" if result_text else "",
            )
            if part
        )
    elif task.name == "followup":
        topic = str(payload.get("text") or "").strip()
        fallback = f"之前提到的「{topic}」，现在有进展了吗？" if topic else ""
        system_prompt = (
            "现在到了约定的主动跟进时间。结合原会话，自然简短地询问对方之前事项的进展，不要编造细节，不要再次安排任务。"
        )
    else:
        topic = str(payload.get("text") or "").strip()
        fallback = topic
        system_prompt = (
            "上次约定的时间已到。结合原会话，直接简短地跟进最后一条事项，不要再安排任务。"
            if task.name in {"task.wait", "task.schedule"}
            else "到提醒时间了。结合原会话，用自然简短的一句话提醒对方下面的事项，不要添加原文没有的信息。"
        )
    if not topic:
        return ""
    history = await build_llm_chat_messages(task.bot_id, task.group_id, task.user_id, topic, cfg=cfg)
    if not history:
        return fallback
    try:
        messages = [
            {"role": "system", "content": system_prompt},
            *({"role": item.role, "content": item.content} for item in history),
        ]
        response = await complete_chat_message(
            messages,
            model="",
            task="llm_chat",
            cfg=cfg,
            telemetry_context={
                "request_id": task.task_id,
                "group_id": str(int(task.group_id or 0)),
            },
        )
    except Exception as exc:
        logger.warning("Wake reply generation failed for [{}]: [{}]", task.task_id, type(exc).__name__)
        return fallback
    policy = persona_output_firewall_policy_from_data(cfg.llm_persona_output_firewall)
    text = resolve_persona_output(
        str(response.get("content") or ""),
        policy=policy,
        self_aliases=[],
        fallback_text=fallback,
        retry_count=policy.max_retries,
        current_user_text=topic,
    ).text
    return text or fallback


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
    is_group = bool(task.group_id and int(task.group_id) > 0)
    group_id = int(task.group_id) if is_group else None
    if task.name == "followup" and group_id is None:
        return "followup_group_required"
    if task.name == "followup":
        from pallas.product.llm.proactive_emitter import followup_block_reason

        if reason := followup_block_reason(group_id or 0):
            return reason
    if reason := await llm_chat_exit_gate_reason(task.bot_id, group_id):
        return reason
    text = await generate_wake_reply(task)
    if not text.strip():
        return "wake_empty_reply"
    if get_bot(bot_id) is not bot:
        return "bot_changed"
    if is_group:
        if task.name == "followup":
            from pallas.product.llm.proactive_emitter import followup_block_reason, run_group_proactive

            outcome_status = "blocked"

            async def send_followup() -> bool:
                nonlocal outcome_status
                outcome = await deliver_llm_callback_success(
                    task.task_id,
                    {
                        "task_type": "llm_chat",
                        "bot_id": task.bot_id,
                        "group_id": task.group_id,
                        "user_id": task.user_id,
                    },
                    bot=bot,
                    bot_id=task.bot_id,
                    bot_id_str=bot_id,
                    group_id=task.group_id,
                    text=text,
                    parsed_agent_trace=None,
                    history_summary=None,
                    history_keep_messages=None,
                )
                outcome_status = outcome.status
                return outcome.text_delivered

            if not await run_group_proactive(group_id or 0, send_followup):
                return followup_block_reason(group_id or 0) or f"delivery_{outcome_status}"
            return None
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
        if not outcome.text_delivered:
            return f"delivery_{outcome.status}"
        return None
    if not task.user_id or int(task.user_id) <= 0:
        return "delivery_target_missing"
    from pallas.core.shared.utils.private_send import send_private_msg_compat

    try:
        await send_private_msg_compat(bot, int(task.user_id), text)
    except Exception as exc:
        logger.warning("Private wake delivery failed for [{}]: [{}]", task.task_id, type(exc).__name__)
        return "delivery_failed"
    try:
        from pallas.product.llm import delivery as llm_delivery

        await llm_delivery.append_llm_message(int(task.bot_id), None, int(task.user_id), "assistant", text)
    except Exception as exc:
        logger.debug("Private wake history append skipped for [{}]: [{}]", task.task_id, type(exc).__name__)
    return None


async def run_due_wakes(*, now: int | None = None) -> None:
    while task := await asyncio.to_thread(claim_due_wake, now=now):
        error = "wake_interrupted"
        try:
            error = await asyncio.wait_for(deliver_wake(task), timeout=120)
        except Exception as exc:
            error = f"wake_{type(exc).__name__}"
            logger.warning("Session wake [{}] failed with [{}]", task.task_id, error)
        finally:
            next_run_at = None
            if error is None and task.name == "followup":
                repeat_sec = (task.payload or {}).get("repeat_sec", 0)
                if (
                    type(repeat_sec) is int
                    and repeat_sec > 0
                    and task.run_at is not None
                    and task.expires_at is not None
                ):
                    candidate = task.run_at + repeat_sec
                    if candidate < task.expires_at:
                        next_run_at = candidate
            await asyncio.to_thread(finish_wake, task, error, next_run_at=next_run_at)
            if task.name != "background_result":
                from pallas.product.llm.task_metrics import record_bot_llm_task

                record_bot_llm_task("llm_chat", "wake_failed" if error else "wake_delivered")
            if error is None and task.name == "background_result":
                try:
                    task_id = str((task.payload or {}).get("source_task_id") or "")
                    if task_id:
                        from pallas.product.llm.tools.background_store import acknowledge_background_tool_event

                        await asyncio.to_thread(acknowledge_background_tool_event, task_id)
                except Exception as exc:
                    logger.debug(
                        "Background result acknowledgement skipped for [{}]: [{}]",
                        task.task_id,
                        type(exc).__name__,
                    )


async def run_task_worker() -> None:
    while True:
        try:
            await asyncio.to_thread(run_due_tasks)
            await run_due_wakes()
        except TaskStoreError as exc:
            logger.warning("Due task polling failed with [{}]", exc)
        await asyncio.sleep(_POLL_INTERVAL_SEC)

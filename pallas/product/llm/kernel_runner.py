"""Bot 内核闲聊：进程内补全并投递结果。"""

from __future__ import annotations

import asyncio
import json
import time
from typing import TYPE_CHECKING, Any

from nonebot import logger

from pallas.core.foundation.config import TaskManager
from pallas.product.llm.availability import LlmChatExitGateError, llm_chat_exit_gate_reason
from pallas.product.llm.execution_budget import (
    LlmExecutionSlot,
    release_llm_execution_slot,
    try_acquire_llm_execution_slot,
)
from pallas.product.llm.governance import LlmChatGovernance
from pallas.product.llm.models import ChatSubmitRequest, ChatSubmitResult
from pallas.product.llm.provider_client import ModelQuotaCooldownError
from pallas.product.llm.tool_loop import complete_with_tool_loop
from pallas.product.llm.turn_budget import LlmTurnBudgetExceeded

if TYPE_CHECKING:
    from pallas.core.platform.observability import SlowPathTimer
    from pallas.product.llm.config import LlmConfig


from pallas.product.llm.delivery import deliver_llm_chat_result


async def run_kernel_chat_job(
    request_id: str,
    *,
    system_prompt: str | None,
    messages: list[dict[str, Any]],
    metadata: dict[str, Any],
    cfg: LlmConfig,
    execution_slot: LlmExecutionSlot | None = None,
) -> None:
    started = time.monotonic()
    metadata.setdefault("request_id", request_id)
    task = str(metadata.get("task") or "llm_chat").strip() or "llm_chat"
    turn_budget = None
    if task == "llm_chat":
        from pallas.product.llm.turn_budget import new_llm_chat_turn_budget

        turn_budget = new_llm_chat_turn_budget(cfg, started_at=started)

    async def exit_gate_reason() -> str:
        return await llm_chat_exit_gate_reason(
            metadata.get("bot_id"),
            metadata.get("group_id"),
            captured_enabled=cfg.llm_chat_enabled,
        )

    async def ensure_exit_gate(*, side_effect_started: bool = False) -> None:
        if reason := await exit_gate_reason():
            raise LlmChatExitGateError(reason, side_effect_started=side_effect_started)

    async def record_exit_gate_skip(reason: str, *, side_effect_started: bool = False) -> None:
        from pallas.product.llm.runtime_debug import append_runtime_trace

        try:
            append_runtime_trace(
                request_id=request_id,
                trace={
                    "status": "skipped",
                    "skip_reason": reason,
                    "side_effect_started": side_effect_started,
                    "agent_trace": None,
                },
            )
        except Exception:
            logger.debug("LLM kernel skip trace failed for request [{}]", request_id)
        turn_id = str(metadata.get("turn_id") or "").strip()
        if turn_id:
            try:
                from pallas.product.llm.turn_telemetry import record_turn_event

                record_turn_event(
                    turn_id=turn_id,
                    stage="output",
                    decision="skipped",
                    reason=reason,
                    request_id=request_id,
                    scope={"bot": metadata.get("bot_id"), "group": metadata.get("group_id")},
                    speak_trigger=str(metadata.get("speak_trigger") or "") or None,
                )
            except Exception:
                logger.debug("LLM kernel skip telemetry failed for request [{}]", request_id)
        try:
            await TaskManager.remove_task(request_id)
        except Exception:
            logger.warning("LLM task cleanup failed after exit gate closed for request [{}]", request_id)

    try:
        if gate_reason := await exit_gate_reason():
            await record_exit_gate_skip(gate_reason)
            return

        from pallas.product.llm.semantic_protocol import claim_protocol_candidate

        protocol_candidate = ""
        give_space = bool(metadata.get("give_space"))
        if (
            not give_space
            and task == "llm_chat"
            and int(metadata.get("bot_id") or 0) > 0
            and int(metadata.get("group_id") or 0) > 0
        ):
            protocol_candidate = claim_protocol_candidate(
                bot_id=int(metadata["bot_id"]),
                group_id=int(metadata["group_id"]),
                trigger_text=str(metadata.get("user_text") or ""),
                recent_bot_id=metadata.get("recent_group_bot_speaker"),
                explicitly_targeted=bool(metadata.get("protocol_explicit_target")),
                nickname_targeted=bool(metadata.get("protocol_nickname_target")),
            )
        if protocol_candidate:
            from pallas.product.llm.runtime_debug import append_runtime_trace

            append_runtime_trace(
                request_id=request_id,
                trace={"status": "success", "semantic_protocol_direct": True, "agent_trace": None},
            )
            if gate_reason := await exit_gate_reason():
                await record_exit_gate_skip(gate_reason)
                return
            await deliver_llm_chat_result(
                request_id,
                status="success",
                text=protocol_candidate,
                delivery_source="protocol_direct",
                record_runtime_trace=False,
            )
            return

        from pallas.product.llm.repeater_semantic_style import should_deliver_semantic_style_direct_candidate

        direct_candidate = "" if give_space else str(metadata.get("semantic_style_direct_candidate") or "").strip()
        if direct_candidate:
            from pallas.product.llm.repeater_semantic_style import SAFE_DIRECT_ACTION_TEXT
            from pallas.product.llm.semantic_style_experiment import trip_semantic_channel_circuit

            if direct_candidate not in SAFE_DIRECT_ACTION_TEXT.values():
                trip_semantic_channel_circuit("semantic_direct", "candidate_not_in_safe_map")
                direct_candidate = ""
        if should_deliver_semantic_style_direct_candidate(
            bot_id=metadata.get("bot_id"),
            group_id=metadata.get("group_id"),
            candidate=direct_candidate,
        ):
            from pallas.product.llm.runtime_debug import append_runtime_trace

            append_runtime_trace(
                request_id=request_id,
                trace={"status": "success", "semantic_style_direct": True, "agent_trace": None},
            )
            if gate_reason := await exit_gate_reason():
                await record_exit_gate_skip(gate_reason)
                return
            await deliver_llm_chat_result(
                request_id,
                status="success",
                text=direct_candidate,
                delivery_source="semantic_direct",
                record_runtime_trace=False,
            )
            return
        from pallas.product.llm.provider_client.client import task_quota_paused

        if metadata.get("speak_trigger") == "ambient" and task_quota_paused(task, cfg):
            await record_exit_gate_skip("model_quota_cooldown")
            return
        content, assistant_message = await complete_with_tool_loop(
            system_prompt=system_prompt,
            messages=messages,
            metadata=metadata,
            cfg=cfg,
            exit_gate=ensure_exit_gate,
            turn_budget=turn_budget,
        )
        if gate_reason := await exit_gate_reason():
            await record_exit_gate_skip(gate_reason)
            return
        generate_ms = int((time.monotonic() - started) * 1000)
        from pallas.product.llm.persona_output_firewall import (
            persona_output_firewall_policy_from_data,
            persona_output_retry_instruction,
            redact_agent_trace_for_firewall,
            resolve_persona_output,
        )

        policy = persona_output_firewall_policy_from_data(cfg.llm_persona_output_firewall)
        self_aliases = [str(item) for item in metadata.get("self_aliases", []) if str(item).strip()]
        fallback_text = str(metadata.get("conversation_fallback_text") or "").strip()
        current_user_text = next(
            (
                str(item.get("content") or "")
                for item in reversed(messages)
                if str(item.get("role") or "").strip().lower() == "user"
            ),
            "",
        )
        raw_social_action = metadata.get("social_action")
        social_action = str(getattr(raw_social_action, "value", raw_social_action) or "").strip().upper()
        reply_target = str(metadata.get("reply_target") or "").strip().lower()
        decision = resolve_persona_output(
            content,
            policy=policy,
            self_aliases=self_aliases,
            fallback_text=fallback_text,
            current_user_text=current_user_text,
            social_action=social_action,
            reply_target=reply_target,
        )
        initial_quality = decision.trace.get("chat_quality")
        if int(decision.trace.get("rule_count") or 0) > 0 and decision.action != "allow":
            from pallas.product.llm.task_metrics import record_bot_llm_task

            record_bot_llm_task(task, "persona_firewall_hit")
        initial_agent_trace = assistant_message.get("_agent_trace")
        tool_loop_ran = (
            isinstance(initial_agent_trace, dict) and int(initial_agent_trace.get("tool_call_count") or 0) > 0
        )
        budget_exhausted = isinstance(initial_agent_trace, dict) and bool(initial_agent_trace.get("budget_exhausted"))
        budget_spent = turn_budget is not None and (turn_budget.expired() or turn_budget.http_attempts_exhausted())
        if decision.action == "retry" and (tool_loop_ran or budget_exhausted or budget_spent):
            decision = resolve_persona_output(
                content,
                policy=policy,
                self_aliases=self_aliases,
                fallback_text=fallback_text,
                retry_count=policy.max_retries,
                current_user_text=current_user_text,
                social_action=social_action,
                reply_target=reply_target,
            )
        elif decision.action == "retry":
            if gate_reason := await exit_gate_reason():
                await record_exit_gate_skip(gate_reason)
                return
            from pallas.product.llm.task_metrics import record_bot_llm_task

            record_bot_llm_task(task, "persona_firewall_retry")
            retry_instruction = persona_output_retry_instruction(list((initial_quality or {}).get("rule_ids") or []))
            retry_messages = [
                *messages,
                {"role": "assistant", "content": content},
                {
                    "role": "user",
                    "content": retry_instruction,
                },
            ]
            content, assistant_message = await complete_with_tool_loop(
                system_prompt=system_prompt,
                messages=retry_messages,
                metadata={**metadata, "persona_output_retry": 1},
                cfg=cfg,
                exit_gate=ensure_exit_gate,
                turn_budget=turn_budget,
            )
            if gate_reason := await exit_gate_reason():
                await record_exit_gate_skip(gate_reason)
                return
            decision = resolve_persona_output(
                content,
                policy=policy,
                self_aliases=self_aliases,
                fallback_text=fallback_text,
                retry_count=1,
                current_user_text=current_user_text,
                social_action=social_action,
                reply_target=reply_target,
            )
        content = decision.text
        firewall_ms = int((time.monotonic() - started) * 1000) - generate_ms
        agent_trace_raw = assistant_message.get("_agent_trace")
        if int(decision.trace.get("rule_count") or 0) > 0:
            agent_trace_raw = redact_agent_trace_for_firewall(agent_trace_raw)
        agent_trace = None
        trace = {
            "status": "success",
            "agent_trace": agent_trace_raw if isinstance(agent_trace_raw, dict) else None,
            "persona_output_firewall": decision.trace,
            "chat_reply_quality": {
                "initial": initial_quality,
                "final": decision.trace.get("chat_quality"),
            },
        }
        if isinstance(agent_trace_raw, dict):
            agent_trace = json.dumps(agent_trace_raw, ensure_ascii=False)
            trace.update(agent_trace_raw)
        trace["retrieval_mode"] = metadata.get("retrieval_mode")
        trace["reply_target"] = metadata.get("reply_target")
        stage_durations_ms = {
            "generate": generate_ms,
            "output_firewall": max(0, firewall_ms),
            "total": int((time.monotonic() - started) * 1000),
        }
        pre_submit_duration_ms = metadata.get("pre_submit_duration_ms")
        if isinstance(pre_submit_duration_ms, (int, float)):
            stage_durations_ms["pre_submit"] = max(0, int(pre_submit_duration_ms))
        trace["stage_durations_ms"] = stage_durations_ms
        for field in ("pre_submit_stage_durations_ms", "pre_submit_context_durations_ms"):
            durations = metadata.get(field)
            if not isinstance(durations, dict):
                continue
            trace[field] = {
                str(stage): max(0, int(duration))
                for stage, duration in durations.items()
                if isinstance(duration, (int, float))
            }
        if isinstance(agent_trace_raw, dict):
            provider_calls = agent_trace_raw.get("provider_calls")
            if isinstance(provider_calls, list):
                trace["provider_calls"] = provider_calls
        from pallas.product.llm.runtime_debug import append_runtime_trace

        append_runtime_trace(request_id=request_id, trace=trace)
        delivery_kwargs = {
            "status": "success",
            "text": content,
            "agent_trace": agent_trace,
            "record_runtime_trace": False,
        }
        if decision.action == "silent":
            from pallas.product.llm.task_metrics import record_bot_llm_task

            record_bot_llm_task(task, "reply_silenced")
        await deliver_llm_chat_result(request_id, **delivery_kwargs)
    except LlmChatExitGateError as exc:
        await record_exit_gate_skip(exc.reason, side_effect_started=exc.side_effect_started)
    except LlmTurnBudgetExceeded as exc:
        # 单轮预算耗尽（no-tools / early prepare 等逃逸点）：不伪成功、不投失败文案、不补发。
        logger.warning(
            "LLM kernel turn budget exhausted for request [{}], reason [{}], http attempts [{}/{}]",
            request_id,
            exc.reason,
            getattr(turn_budget, "used_http_attempts", 0),
            getattr(turn_budget, "max_http_attempts", None),
        )
        try:
            from pallas.product.llm.runtime_debug import append_runtime_trace
            from pallas.product.llm.turn_budget import budget_trace_fields

            budget_fields = budget_trace_fields(turn_budget, reason=exc.reason)
            append_runtime_trace(
                request_id=request_id,
                trace={"status": "budget_exhausted", "agent_trace": None, **budget_fields},
            )
        except Exception:
            logger.debug("LLM kernel budget trace skipped for request [{}]", request_id)
        try:
            from pallas.product.llm.task_metrics import record_bot_llm_task

            record_bot_llm_task(task, "turn_budget_exhausted")
        except Exception:
            logger.debug("LLM kernel budget metric skipped for request [{}]", request_id)
        try:
            await TaskManager.remove_task(request_id)
        except Exception:
            logger.debug("LLM task cleanup failed after turn budget exhausted for request [{}]", request_id)
    except Exception as exc:
        if isinstance(exc, ModelQuotaCooldownError):
            logger.debug("LLM quota cooldown blocked request [{}]", request_id)
        else:
            logger.exception("LLM kernel chat failed for request [{}]", request_id)
        try:
            from pallas.product.llm.runtime_debug import append_runtime_trace

            append_runtime_trace(
                request_id=request_id,
                trace={
                    "status": "failed",
                    "error_class": type(exc).__name__,
                    "agent_trace": None,
                },
            )
        except Exception:
            logger.exception("LLM kernel runtime trace failed for request [{}]", request_id)
        try:
            await deliver_llm_chat_result(request_id, status="failed", record_runtime_trace=False)
        except Exception:
            logger.exception("LLM kernel delivery failed for request [{}]", request_id)
    finally:
        release_llm_execution_slot(execution_slot, cfg=cfg)


def schedule_kernel_chat_job(
    request_id: str,
    *,
    system_prompt: str | None,
    messages: list[dict[str, Any]],
    metadata: dict[str, Any],
    cfg: LlmConfig,
    execution_slot: LlmExecutionSlot,
) -> None:
    asyncio.create_task(
        run_kernel_chat_job(
            request_id,
            system_prompt=system_prompt,
            messages=messages,
            metadata=metadata,
            cfg=cfg,
            execution_slot=execution_slot,
        )
    )


async def submit_kernel_llm_chat_task(
    request: ChatSubmitRequest,
    *,
    system_prompt: str | None,
    messages: list[dict[str, Any]],
    metadata: dict[str, Any],
    timer: SlowPathTimer,
    message_count: int,
    cfg: LlmConfig,
) -> ChatSubmitResult:
    async with LlmChatGovernance(wait=False, queue=request.priority == "explicit", cfg=cfg) as gov:
        if gov.skipped:
            timer.finish(status="skipped_busy", request_id=request.request_id)
            return ChatSubmitResult(status="busy", ok=False)
        execution_slot = await try_acquire_llm_execution_slot(request.priority, cfg=cfg)
        if execution_slot is None:
            timer.finish(status="shared_budget_busy", request_id=request.request_id)
            return ChatSubmitResult(status="shared_budget_busy", ok=False)
        try:
            schedule_kernel_chat_job(
                request.request_id,
                system_prompt=system_prompt,
                messages=messages,
                metadata=metadata,
                cfg=cfg,
                execution_slot=execution_slot,
            )
        except Exception:
            release_llm_execution_slot(execution_slot, cfg=cfg)
            raise
    timer.mark("kernel_schedule")
    timer.finish(status="processing", request_id=request.request_id, message_count=message_count)
    return ChatSubmitResult(task_id=request.request_id, status="processing", ok=True)

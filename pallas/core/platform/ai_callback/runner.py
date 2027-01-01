"""AI 任务 HTTP 回调执行。"""

from __future__ import annotations

import asyncio
import json
import re
from uuid import uuid4

from fastapi import HTTPException, UploadFile
from nonebot import get_bot, logger

from pallas.core.foundation.config import GroupConfig, TaskManager
from pallas.core.foundation.db import SingProgress
from pallas.core.platform.ai_callback.delivery import (
    MediaDeliveryEvidence,
    send_group_image,
    send_group_message,
    send_group_voice,
)
from pallas.core.platform.ai_callback.handlers import failure_reply_for_task
from pallas.core.platform.ai_callback.media_task_hooks import (
    invoke_media_task_failure,
    invoke_media_task_success,
)
from pallas.core.platform.ai_callback.media_task_ledger import (
    record_media_task_callback_received,
    record_media_task_outcome,
)
from pallas.core.platform.ai_callback.task_types import (
    CHAT_DRUNK_TASK_TYPE,
    DRAW_IMAGE_TASK_TYPE,
    LEGACY_LLM_CHAT_TASK_TYPES,
    MEDIA_TASK_TYPES,
    VOICE_TASK_TYPES,
)
from pallas.product.llm.delivery import (
    deliver_llm_callback_success,
    emit_turn_delivery_telemetry,
    track_llm_callback,
)
from pallas.product.llm.turn_body import observe_turn_body
from pallas.product.llm.turn_telemetry import record_turn_event

# 注意：runner 是协调 LLM 回调投递的平台执行层，与 product.llm 投递语义天然耦合，
# 与 core/runtime/boot.py 同理属合理的产品-平台接线，不纳入 core→product 编译期依赖收敛目标。

__all__ = [
    "resolve_callback_task",
    "run_ai_callback",
]


def __getattr__(name: str):
    """惰性提供兼容性重导出符号（历史上曾列于 __all__，现无消费方），避免模块级导入。"""
    if name == "deliver_llm_chat_result":
        from pallas.product.llm.delivery import deliver_llm_chat_result

        return deliver_llm_chat_result
    raise AttributeError(name)


async def resolve_callback_task(task_id: str) -> dict | None:
    """原子领取回调任务；有 Redis 协调时以其为唯一终态权威，Redis 异常返回可重试错误。"""
    from pallas.core.platform.shard.coord.ai_task_registry import AiTaskRedisError

    try:
        return await TaskManager.claim_task(task_id)
    except AiTaskRedisError as exc:
        raise HTTPException(status_code=503, detail="task_claim_retry") from exc


def validate_callback_payload(
    *,
    status: str,
    text: str | None = None,
    agent_trace: str | None = None,
    song_id: str | None = None,
    chunk_index: int | None = None,
    key: int | None = None,
    history_summary: str | None = None,
    history_keep_messages: int | None = None,
    file: UploadFile | None = None,
) -> None:
    """claim 之前的字段/大小校验：无效请求不得消费任务。"""
    from pallas.core.platform.ai_callback.boundary_limits import (
        callback_history_max_bytes,
        callback_max_file_bytes,
        callback_text_max_bytes,
        callback_trace_max_bytes,
    )

    if status not in {"success", "failed"}:
        raise HTTPException(status_code=400, detail="invalid_status")
    if text and len(text.encode("utf-8")) > callback_text_max_bytes():
        raise HTTPException(status_code=413, detail="text_too_large")
    if agent_trace and len(agent_trace.encode("utf-8")) > callback_trace_max_bytes():
        raise HTTPException(status_code=413, detail="trace_too_large")
    if history_summary and len(history_summary.encode("utf-8")) > callback_history_max_bytes():
        raise HTTPException(status_code=413, detail="history_too_large")
    if song_id is not None and len(str(song_id)) > 128:
        raise HTTPException(status_code=400, detail="song_id_too_long")
    # key 为音调半音，沿用 sing 命令既有 -12..12 范围
    if key is not None and not -12 <= key <= 12:
        raise HTTPException(status_code=400, detail="invalid_key")
    for value in (chunk_index, history_keep_messages):
        if value is not None and (value < 0 or value > 10_000_000):
            raise HTTPException(status_code=400, detail="invalid_numeric_field")
    file_size = getattr(file, "size", None)
    if file is not None and isinstance(file_size, int) and file_size > callback_max_file_bytes():
        raise HTTPException(status_code=413, detail="file_too_large")


def _verify_song_binding(task: dict, song_id: str | None) -> None:
    bound = str(task.get("song_id") or "").strip()
    if bound and song_id is not None and str(song_id).strip() != bound:
        raise HTTPException(status_code=400, detail="song_id_binding_mismatch")


async def _peek_callback_task(task_id: str) -> dict | None:
    """非破坏读取待处理任务，用于 claim 之前校验受保护绑定（不消费）。"""
    from pallas.core.platform.coord.redis_settings import coord_redis_task_required

    if coord_redis_task_required():
        from pallas.core.platform.shard.coord.ai_task_registry import AiTaskRedisError, get_ai_task_record

        try:
            return get_ai_task_record(task_id)
        except AiTaskRedisError as exc:
            raise HTTPException(status_code=503, detail="task_lookup_retry") from exc
    return await TaskManager.get_task(task_id)


def _safe_media_summary(values: dict[str, str | None], *, failed: bool) -> dict[str, int | str]:
    from pallas.core.platform.ai_callback.media_failures import media_failure_detail
    from pallas.core.platform.ai_callback.task_types import MEDIA_EXECUTION_FAILURES

    out: dict[str, int | str] = {}
    failure = values.get("failure_class")
    if failed and failure is not None and failure in MEDIA_EXECUTION_FAILURES:
        out["failure_class"] = failure
    if failed and (detail := media_failure_detail(values.get("failure_detail"))):
        out["failure_detail"] = detail
    remote_id = values.get("remote_task_id")
    if remote_id and re.fullmatch(r"[A-Za-z0-9_-]{1,96}", remote_id):
        out["remote_task_id"] = remote_id
    for field in ("queue_wait_ms", "task_runtime_ms", "attempt"):
        raw = values.get(field)
        if raw and re.fullmatch(r"[0-9]{1,9}", raw):
            value = int(raw)
            if (1 <= value <= 1000) if field == "attempt" else (value <= 604_800_000):
                out[field] = value
    return out


async def run_ai_callback(
    task_id: str,
    *,
    status: str,
    delivery_source: str | None = None,
    text: str | None = None,
    agent_trace: str | None = None,
    record_runtime_trace: bool = True,
    song_id: str | None = None,
    chunk_index: int | None = None,
    key: int | None = None,
    file: UploadFile | None = None,
    history_summary: str | None = None,
    history_keep_messages: int | None = None,
    execution_summary: dict[str, str | None] | None = None,
) -> dict[str, str]:
    if status not in {"success", "failed"}:
        raise HTTPException(status_code=400, detail="invalid_status")
    if song_id is not None:
        # 受保护绑定在 claim 之前非破坏校验：错 song_id 不得消费任务
        pending = await _peek_callback_task(task_id)
        if not pending:
            raise HTTPException(status_code=404, detail="Task not found")
        _verify_song_binding(pending, song_id)
    task = await resolve_callback_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    _verify_song_binding(task, song_id)
    if delivery_source is not None:
        task = {**task, "delivery_source": delivery_source}
    is_media_task = str(task.get("task_type") or "").strip() in MEDIA_TASK_TYPES
    media_summary = _safe_media_summary(execution_summary or {}, failed=status == "failed") if is_media_task else {}
    evidence = MediaDeliveryEvidence(task_id, uuid4().hex) if is_media_task else None
    try:
        if evidence is not None:
            await asyncio.to_thread(
                record_media_task_callback_received,
                task_id,
                task,
                processing_id=evidence.processing_id,
            )
        return await _run_claimed_callback(
            task_id,
            task=task,
            status=status,
            text=text,
            agent_trace=agent_trace,
            record_runtime_trace=record_runtime_trace,
            song_id=song_id,
            chunk_index=chunk_index,
            key=key,
            file=file,
            history_summary=history_summary,
            history_keep_messages=history_keep_messages,
            media_summary=media_summary,
            evidence=evidence,
        )
    except (Exception, asyncio.CancelledError) as exc:
        if evidence is not None:
            # Preserve HTTP/cancellation semantics. Observational interruption is
            # not permission to submit, claim or send a second time.
            if status == "failed":
                failure = str(media_summary.get("failure_class") or "task_failed")
            elif evidence.confirmed is True:
                failure = None
            elif evidence.confirmed is False:
                failure = "delivery_failed"
            elif evidence.started_at is not None or isinstance(exc, asyncio.CancelledError):
                failure = "delivery_unknown"
            else:
                failure = "delivery_failed"
            if failure in {"delivery_failed", "delivery_unknown"} and not evidence.failure_detail:
                evidence.failure_detail = type(exc).__name__
            await _finish_media_observation(
                task_id, task, evidence, succeeded=evidence.confirmed is True, failure=failure, result=media_summary
            )
        raise


async def _finish_media_observation(
    task_id: str,
    task: dict,
    evidence: MediaDeliveryEvidence,
    *,
    succeeded: bool,
    failure: str | None,
    result: dict,
) -> None:
    if failure in {"delivery_failed", "delivery_unknown"}:
        result = {**result, "failure_detail": evidence.failure_detail}
    await asyncio.to_thread(
        record_media_task_outcome,
        task_id,
        succeeded=succeeded,
        task_status=task,
        failure_class=failure,
        result=result,
        processing_id=evidence.processing_id,
        delivery_started_at=evidence.started_at,
        delivery_finished_at=evidence.finished_at,
    )


async def _run_claimed_callback(
    task_id: str,
    *,
    task: dict,
    status: str,
    text: str | None,
    agent_trace: str | None,
    record_runtime_trace: bool,
    song_id: str | None,
    chunk_index: int | None,
    key: int | None,
    file: UploadFile | None,
    history_summary: str | None,
    history_keep_messages: int | None,
    media_summary: dict[str, int | str],
    evidence: MediaDeliveryEvidence | None,
) -> dict[str, str]:
    parsed_agent_trace: dict | None = None
    if agent_trace:
        try:
            raw_trace = json.loads(agent_trace)
        except json.JSONDecodeError:
            raw_trace = None
        if isinstance(raw_trace, dict):
            parsed_agent_trace = raw_trace
            task["agent_trace"] = raw_trace
            if record_runtime_trace:
                from pallas.product.llm.runtime_debug import append_runtime_trace

                append_runtime_trace(
                    request_id=task_id,
                    trace={**raw_trace, "status": status, "callback_status": status},
                )

    bot_id = task.get("bot_id")
    group_id = task.get("group_id")

    bot_id_str = str(bot_id).strip() if bot_id is not None else ""
    bot = None
    try:
        bot = get_bot(bot_id_str)
    except Exception as e:
        logger.warning(
            "AI callback failed to get bot [{}] for task [{}]: [{}].",
            bot_id_str,
            task_id,
            type(e).__name__ if evidence is not None else e,
        )
    logger.info(
        f"Bot [{bot_id_str or '<missing>'}] resolved AI task [{task_id}], "
        f"a [{str(task.get('task_type') or '').strip()}] request in group [{group_id}], status [{status}]"
    )
    logger.debug(
        "AI callback resolved task [{}] with text [{}], file [{}], song [{}], chunk [{}], "
        "key [{}], history summary [{}], retained history messages [{}], and agent trace [{}].",
        task_id,
        bool(str(text or "").strip()),
        file is not None,
        song_id,
        chunk_index,
        key,
        bool(history_summary),
        history_keep_messages,
        bool(agent_trace),
    )

    if group_id and song_id is not None and chunk_index is not None and key is not None and bot is not None:
        config = GroupConfig(group_id)
        sing_progress = SingProgress(
            song_id=str(song_id),
            chunk_index=chunk_index,
            key=key,
        )
        await config.update_sing_progress(sing_progress)

    if status == "failed":
        turn_id = str(task.get("turn_id") or "").strip()
        if turn_id:
            try:
                record_turn_event(
                    turn_id=turn_id,
                    stage="output",
                    decision="failed",
                    reason="callback_failed",
                    text="",
                    message_id=task.get("message_id"),
                    request_id=task_id,
                    scope={
                        "bot": task.get("bot_id"),
                        "group": task.get("group_id"),
                        "user": task.get("user_id"),
                    },
                    is_to_me=bool(task.get("is_to_me", False)),
                    speak_trigger=str(task.get("speak_trigger") or "") or None,
                )
            except Exception:
                logger.debug("LLM callback failure telemetry skipped for task [{}]", task_id)
        track_llm_callback(task, "callback_fail")
        invoke_media_task_failure(task)
        if evidence is not None:
            await _finish_media_observation(
                task_id,
                task,
                evidence,
                succeeded=False,
                failure=str(media_summary.get("failure_class") or "task_failed"),
                result=media_summary,
            )
        if bot is not None and group_id:
            fail_msg = failure_reply_for_task(task)
            if fail_msg:
                logger.info(
                    "AI callback is sending failure reply for task [{}] from bot [{}] to group [{}] with length [{}].",
                    task_id,
                    getattr(bot, "self_id", bot_id_str or "<missing>"),
                    group_id,
                    len(fail_msg),
                )
                if (
                    await send_group_message(bot, group_id, fail_msg)
                    and str(task.get("task_type") or "") in LEGACY_LLM_CHAT_TASK_TYPES
                ):
                    await observe_turn_body(turn_id, group_id, output_text=fail_msg)
        return {"message": "ok"}

    if status == "success":
        delivery_outcome = await deliver_llm_callback_success(
            task_id,
            task,
            bot=bot,
            group_id=group_id,
            bot_id=bot_id,
            bot_id_str=bot_id_str,
            text=text,
            parsed_agent_trace=parsed_agent_trace,
            history_summary=history_summary,
            history_keep_messages=history_keep_messages,
        )
        reply_text = delivery_outcome.reply_text
        text_delivered = delivery_outcome.text_delivered
        delivered = delivery_outcome.delivered
        task_type = str(task.get("task_type") or "").strip()
        media_delivered: bool | None = None
        file_bytes_len: int | None = None
        if file and group_id and bot is not None:
            if evidence is not None:
                evidence.failure_detail = "media_read_failed"
            file_bytes = await file.read()
            file_bytes_len = len(file_bytes)
            if evidence is not None:
                evidence.failure_detail = None if file_bytes else "empty_media"
            logger.debug(
                "AI callback read file for task [{}] from bot [{}] in group [{}]; type [{}], "
                "bytes [{}], song [{}], chunk [{}], key [{}].",
                task_id,
                getattr(bot, "self_id", bot_id_str or "<missing>"),
                group_id,
                task_type,
                len(file_bytes),
                song_id,
                chunk_index,
                key,
            )
            if task_type == DRAW_IMAGE_TASK_TYPE:
                at_user = task.get("user_id")
                at_user_id = int(at_user) if at_user is not None else None
                logger.info(
                    f"Bot [{getattr(bot, 'self_id', bot_id_str or '<missing>')}] delivering a "
                    f"[{task_type}] image [{task_id}] to group [{group_id}], length [{len(file_bytes)}]"
                )
                media_delivered = await send_group_image(
                    bot,
                    group_id,
                    file_bytes,
                    at_user_id=at_user_id,
                    **({"evidence": evidence} if evidence is not None else {}),
                )
                if media_delivered and file_bytes:
                    invoke_media_task_success(
                        {**task, "request_id": task_id}, image_bytes=file_bytes, group_id=int(group_id)
                    )
            elif task_type in VOICE_TASK_TYPES or (song_id is not None and chunk_index is not None):
                logger.info(
                    f"Bot [{getattr(bot, 'self_id', bot_id_str or '<missing>')}] delivering a "
                    f"[{task_type}] voice [{task_id}] to group [{group_id}], length [{len(file_bytes)}]"
                )
                media_delivered = await send_group_voice(
                    bot,
                    group_id,
                    file_bytes,
                    **({"evidence": evidence} if evidence is not None else {}),
                )
                if media_delivered and file_bytes:
                    invoke_media_task_success(task, image_bytes=file_bytes, group_id=int(group_id))

        if file is not None:
            text_sent = bool(text_delivered)
            media_sent = bool(media_delivered)
            final_status = "sent" if text_sent or media_sent else "failed"
            if text_sent != media_sent and (text_sent or media_sent):
                final_status = "partial"
            delivered = text_sent or media_sent
            emit_turn_delivery_telemetry(
                task_id,
                task,
                stage="delivery",
                decision=final_status,
                reason=f"media_delivery_{final_status}",
                text=reply_text,
                bot_id=bot_id,
                group_id=group_id,
                delivery_status=final_status,
                sent_bubble_count=delivery_outcome.sent_bubble_count,
                total_bubble_count=delivery_outcome.total_bubble_count,
            )

        if evidence is not None:
            media_succeeded = bool(media_delivered)
            if file is None:
                evidence.failure_detail = "missing_media"
            elif not group_id:
                evidence.failure_detail = "missing_target"
            elif bot is None:
                evidence.failure_detail = "bot_unavailable"
            result: dict[str, object] = dict(media_summary)
            if file_bytes_len is not None:
                result["file_size"] = file_bytes_len
            if song_id is not None:
                result["song_id"] = song_id
            if chunk_index is not None:
                result["chunk_index"] = chunk_index
            if key is not None:
                result["key"] = key
            failure = (
                None
                if media_succeeded
                else (
                    "delivery_unknown"
                    if evidence.started_at is not None and evidence.confirmed is None
                    else "delivery_failed"
                )
            )
            await _finish_media_observation(
                task_id,
                task,
                evidence,
                succeeded=media_succeeded,
                failure=failure,
                result=result,
            )

        if (
            task_type == CHAT_DRUNK_TASK_TYPE
            and task.get("want_tts")
            and not task.get("voice_only")
            and reply_text
            and text_delivered
            and file is None
            and group_id is not None
            and bot_id is not None
        ):
            from pallas.product.llm.drunk_tts import enqueue_ai_drunk_tts, should_attach_drunk_tts

            try:
                if await should_attach_drunk_tts(
                    bot_id=bot_id,
                    group_id=int(group_id),
                    reply_text=reply_text,
                ):
                    await enqueue_ai_drunk_tts(
                        bot_id=bot_id_str or bot_id or "",
                        group_id=int(group_id),
                        user_id=int(task.get("user_id") or 0) or None,
                        text=reply_text,
                    )
            except Exception:
                logger.exception("Enqueuing drunk TTS failed for task [{}].", task_id)

        logger.info(
            f"Bot [{bot_id_str or '<missing>'}] completed AI task [{task_id}], "
            f"a [{str(task.get('task_type') or '').strip()}] request in group [{group_id}], delivered [{delivered}]"
        )
        intentional_silent = file is None and delivery_outcome.status == "silent"
        return {"message": "ok" if delivered or intentional_silent else "failed"}

    raise HTTPException(status_code=400, detail="Invalid status")

"""受控的 VLM 表情候选选择。"""

from __future__ import annotations

import asyncio
import json
import time
from collections import deque
from dataclasses import replace

from nonebot import logger

from pallas.core.foundation.logging.bridge import format_business_event
from pallas.core.platform.work_jobs.models import WorkJob
from pallas.core.platform.work_jobs.runtime import build_work_job_store
from pallas.product.llm.inference_params import task_token_budget

_DISPATCH_TASK: asyncio.Task[None] | None = None
_LISTEN_TASK: asyncio.Task[None] | None = None
DELIVERY_WAKE_EVENT = asyncio.Event()
_DISPATCH_FALLBACK_SEC = 2.0
_VISION_SELECT_SEMAPHORE = asyncio.Semaphore(1)
_VISION_ENQUEUED_AT: deque[float] = deque()
VISION_CANDIDATE_MAX_SIDE = 384


def _storage_backend() -> str:
    from pallas.core.foundation.db.runtime import (
        get_db_backend,
        is_postgresql_backend,
        require_supported_db_backend,
    )

    backend = get_db_backend()
    if backend == "sqlite":
        return backend
    require_supported_db_backend(backend)
    return "postgresql" if is_postgresql_backend() else "mongodb"


def allow_sticker_vision_enqueue(max_per_hour: int, *, now: float | None = None) -> bool:
    current = time.monotonic() if now is None else float(now)
    while _VISION_ENQUEUED_AT and current - _VISION_ENQUEUED_AT[0] >= 3600:
        _VISION_ENQUEUED_AT.popleft()
    if max(0, int(max_per_hour)) <= len(_VISION_ENQUEUED_AT):
        return False
    _VISION_ENQUEUED_AT.append(current)
    return True


def parse_sticker_vision_choice(raw: str, *, candidate_count: int) -> int | None:
    try:
        payload = json.loads(str(raw or ""))
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    index = payload.get("index")
    if isinstance(index, bool) or not isinstance(index, int) or not 1 <= index <= int(candidate_count):
        return None
    return index - 1


def prepare_sticker_vision_candidates(candidates: list[tuple[str, bytes]]) -> list[tuple[str, bytes]]:
    from pallas.product.llm.delivery import prepare_sticker_image

    return [
        (cq_code, prepare_sticker_image(image, max_side=VISION_CANDIDATE_MAX_SIDE)) for cq_code, image in candidates
    ]


def build_sticker_vision_stats(records: list[dict[str, object]], *, recent_limit: int = 8) -> dict[str, object]:
    """将 durable job 里的表情视觉状态聚合为控制台可读数据。"""
    requests = selected = failed = skipped = no_match = sent = delivery_failed = candidate_total = 0
    durations: list[int] = []
    latest_error = ""
    recent: list[dict[str, object]] = []
    ordered = sorted(records, key=lambda row: float(row.get("created_at") or 0), reverse=True)
    for row in ordered:
        payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
        observation = payload.get("vision_observation") if isinstance(payload.get("vision_observation"), dict) else {}
        delivery = payload.get("delivery") if isinstance(payload.get("delivery"), dict) else {}
        state = str(observation.get("state") or "queued")
        # Older tasks only recorded model and duration on provider failures.
        called = observation.get("model_attempted")
        if called is None:
            called = state in {"selected", "no_match"} or (
                state == "failed" and observation.get("model") and observation.get("duration_ms") is not None
            )
        if called:
            requests += 1
        if state == "selected":
            selected += 1
        elif state == "failed":
            failed += 1
        elif state == "skipped":
            skipped += 1
        elif state == "no_match":
            no_match += 1
        if str(delivery.get("state") or "") == "sent":
            sent += 1
        elif str(delivery.get("state") or "") == "failed":
            delivery_failed += 1
        candidate_total += max(0, int(observation.get("candidate_count") or 0))
        duration = max(0, int(observation.get("duration_ms") or 0))
        if duration:
            durations.append(duration)
        error = str(observation.get("error") or delivery.get("error") or "").strip()[:240]
        if error and not latest_error:
            latest_error = error
        if len(recent) < max(1, int(recent_limit)):
            recent.append({
                "job_id": str(row.get("job_id") or "")[:64],
                "created_at": float(row.get("created_at") or 0),
                "state": state,
                "candidate_count": max(0, int(observation.get("candidate_count") or 0)),
                "provider": str(observation.get("provider") or ""),
                "model": str(observation.get("model") or ""),
                "duration_ms": duration or None,
                "delivery_state": str(delivery.get("state") or "pending"),
                "error": error or None,
            })
    return {
        "requests": requests,
        "selected": selected,
        "failed": failed,
        "skipped": skipped,
        "no_match": no_match,
        "sent": sent,
        "delivery_failed": delivery_failed,
        "candidate_total": candidate_total,
        "avg_duration_ms": round(sum(durations) / len(durations)) if durations else None,
        "recent_error": latest_error or None,
        "recent": recent,
    }


async def fetch_sticker_vision_stats(*, recent_limit: int = 8, aggregate_limit: int = 500) -> dict[str, object]:
    """读取当日 VLM 表情任务，work aux 与主进程共享同一 durable store。"""
    from datetime import datetime

    backend = _storage_backend()

    day_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    records: list[dict[str, object]] = []
    if backend == "postgresql":
        from sqlalchemy import select

        from pallas.core.foundation.db.repository_pg import BackgroundJobRow, get_session

        async with get_session(read_only=True) as session:
            rows = (
                await session.execute(
                    select(BackgroundJobRow.id, BackgroundJobRow.created_at, BackgroundJobRow.payload)
                    .where(BackgroundJobRow.kind == "sticker_vision.select", BackgroundJobRow.created_at >= day_start)
                    .order_by(BackgroundJobRow.created_at.desc())
                    .limit(max(1, int(aggregate_limit)))
                )
            ).all()
        records = [
            {"job_id": str(row.id), "created_at": float(row.created_at or 0), "payload": dict(row.payload or {})}
            for row in rows
        ]
    elif backend == "sqlite":
        from sqlalchemy import select

        from pallas.core.foundation.db.repository_pg.schema import BackgroundJobRow
        from pallas.core.foundation.db.sqlite_storage import get_sqlite_session

        async with get_sqlite_session() as session:
            rows = (
                await session.execute(
                    select(BackgroundJobRow.id, BackgroundJobRow.created_at, BackgroundJobRow.payload)
                    .where(BackgroundJobRow.kind == "sticker_vision.select", BackgroundJobRow.created_at >= day_start)
                    .order_by(BackgroundJobRow.created_at.desc())
                    .limit(max(1, int(aggregate_limit)))
                )
            ).all()
        records = [
            {"job_id": str(row.id), "created_at": float(row.created_at or 0), "payload": dict(row.payload or {})}
            for row in rows
        ]
    else:
        from pallas.core.foundation.db.modules import BackgroundJob

        cursor = (
            BackgroundJob
            .get_pymongo_collection()
            .find({"kind": "sticker_vision.select", "created_at": {"$gte": day_start}})
            .sort("created_at", -1)
            .limit(max(1, int(aggregate_limit)))
        )
        rows = await cursor.to_list(length=max(1, int(aggregate_limit)))
        records = [
            {
                "job_id": str(row.get("job_id") or ""),
                "created_at": float(row.get("created_at") or 0),
                "payload": dict(row.get("payload") or {}),
            }
            for row in rows
        ]
    return build_sticker_vision_stats(records, recent_limit=recent_limit)


async def choose_sticker_with_vision(
    candidates: list[tuple[str, bytes]],
    *,
    user_text: str,
    timeout_sec: float = 8.0,
    observation: dict[str, object] | None = None,
    llm_origin: bool = False,
    bot_id: int = 0,
    group_id: int = 0,
) -> str | None:
    details = observation if observation is not None else {}
    details["model_attempted"] = False
    details["candidate_count"] = len(candidates)
    if len(candidates) < 3:
        details["state"] = "skipped"
        details["error"] = "候选表情不足 3 张"
        return None
    from pallas.product.llm.availability import LlmChatExitGateError
    from pallas.product.llm.provider_client import LlmProviderError, complete_chat_message
    from pallas.product.llm.providers_store import resolve_endpoint_for_task
    from pallas.product.llm.vision_messages import openai_vision_user_content

    endpoint = resolve_endpoint_for_task("sticker_vision")
    if endpoint is None or "image" not in endpoint.capabilities:
        details["state"] = "skipped"
        details["error"] = "未配置支持图片的表情视觉模型"
        return None
    import base64

    from pallas.product.llm.task_metrics import record_bot_llm_task

    provider = str(getattr(endpoint, "provider_id", "") or "")
    details["provider"] = provider
    details["model"] = str(endpoint.model or "")
    details["started_at"] = time.time()
    started = time.monotonic()

    content = openai_vision_user_content(
        f"根据当前群聊选择最贴切的一张表情图。当前消息：{str(user_text or '')[:200]}。"
        '只输出 JSON：{"index":1}；不合适则 {"index":0}。',
        [f"data:image/jpeg;base64,{base64.b64encode(data).decode('ascii')}" for _key, data in candidates],
    )

    async def ensure_exit_gate() -> None:
        from pallas.product.llm.sticker_followup import llm_sticker_followup_gate_reason

        reason = await llm_sticker_followup_gate_reason(bot_id, group_id)
        if reason:
            raise LlmChatExitGateError(reason)

    completion_kwargs = {"exit_gate": ensure_exit_gate} if llm_origin else {}
    try:
        record_bot_llm_task("sticker_vision", "submit_ok")
        details["model_attempted"] = True
        result = await asyncio.wait_for(
            complete_chat_message(
                [
                    {"role": "system", "content": "你是表情图选择器。只输出 JSON。"},
                    {"role": "user", "content": content},
                ],
                model=endpoint.model,
                options={
                    "temperature": 0.1,
                    "num_predict": task_token_budget("sticker_vision"),
                },
                tools=None,
                base_url=endpoint.base_url,
                api_key=endpoint.api_key,
                request_method=endpoint.request_method,
                task="sticker_vision",
                provider_id=provider,
                **completion_kwargs,
            ),
            timeout=max(1.0, float(timeout_sec)),
        )
    except LlmChatExitGateError as exc:
        details["model_attempted"] = False
        details["state"] = "skipped"
        details["duration_ms"] = int((time.monotonic() - started) * 1000)
        details["finished_at"] = time.time()
        details["error"] = exc.reason
        return None
    except (LlmProviderError, TimeoutError) as exc:
        details["state"] = "failed"
        details["duration_ms"] = int((time.monotonic() - started) * 1000)
        details["finished_at"] = time.time()
        details["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
        logger.warning(
            format_business_event(
                "贴纸视觉选择",
                "失败",
                job_id=details.get("job_id"),
                provider=provider,
                model=endpoint.model,
                candidates=len(candidates),
                duration_ms=details["duration_ms"],
                error=type(exc).__name__,
            )
        )
        record_bot_llm_task("sticker_vision", "callback_fail")
        return None
    record_bot_llm_task("sticker_vision", "callback_ok")
    index = parse_sticker_vision_choice(str(result.get("content") or ""), candidate_count=len(candidates))
    details["duration_ms"] = int((time.monotonic() - started) * 1000)
    details["finished_at"] = time.time()
    details["state"] = "selected" if index is not None else "no_match"
    logger.info(
        format_business_event(
            "贴纸视觉选择",
            "已完成",
            job_id=details.get("job_id"),
            provider=provider,
            model=endpoint.model,
            candidates=len(candidates),
            state=details["state"],
            duration_ms=details["duration_ms"],
        )
    )
    return candidates[index][0] if index is not None else None


async def enqueue_sticker_vision_job(
    candidates: list[tuple[str, bytes]],
    *,
    user_text: str,
    timeout_sec: float,
    idempotency_key: str,
    bot_id: int,
    group_id: int,
    fallback_cq_code: str,
    cooldown_sec: int = 90,
    llm_origin: bool = False,
) -> str:
    """将图片选择交由 work 辅进程执行，返回可轮询的 job id。"""
    from pallas.product.llm.availability import LlmChatExitGateError, llm_plugin_disabled_for_scope
    from pallas.product.llm.sticker_label_jobs import StickerLabelSource, enqueue_sticker_label_candidate

    if llm_origin:
        from pallas.product.llm.sticker_followup import llm_sticker_followup_gate_reason

        reason = await llm_sticker_followup_gate_reason(bot_id, group_id)
        if reason:
            raise LlmChatExitGateError(reason)
    elif await llm_plugin_disabled_for_scope(bot_id, group_id):
        raise RuntimeError("llm_chat plugin disabled for scope")
    source = (
        StickerLabelSource.TEST_CANDIDATE
        if idempotency_key.startswith("sticker_vision.test:")
        else StickerLabelSource.FOLLOWUP_CANDIDATE
    )
    for cache_key, content in candidates:
        try:
            await enqueue_sticker_label_candidate(cache_key=cache_key, content=content, source=source)
        except Exception as exc:
            logger.debug("sticker label enqueue skipped: {}", exc)
    job = WorkJob.create(
        kind="sticker_vision.select",
        payload={},
        idempotency_key=idempotency_key,
    )
    payload = {
        "job_id": job.id,
        "candidate_cq_codes": [cq_code for cq_code, _data in candidates],
        "user_text": str(user_text or "")[:200],
        "timeout_sec": float(timeout_sec),
        "delivery": {
            "state": "pending",
            "bot_id": int(bot_id),
            "group_id": int(group_id),
            "fallback_cq_code": str(fallback_cq_code),
            "cooldown_sec": max(0, int(cooldown_sec)),
            "llm_origin": bool(llm_origin),
        },
        "vision_observation": {
            "job_id": job.id,
            "state": "queued",
            "enqueued_at": time.time(),
            "candidate_count": len(candidates),
        },
    }
    logger.debug(
        format_business_event(
            "贴纸视觉选择", "已入队", job_id=job.id, candidates=len(candidates), bot=bot_id, group=group_id
        )
    )
    job = replace(job, payload=payload)
    return (await build_work_job_store().enqueue(job)).id


async def handle_sticker_vision_select(payload: dict[str, object]) -> None:
    """work 进程从图片缓存加载候选，并把选择结果写回任务 payload。"""
    from pallas.core.shared.utils.media_cache import get_image

    job_id = str(payload.get("job_id") or "").strip()
    delivery = payload.get("delivery") if isinstance(payload.get("delivery"), dict) else {}
    llm_origin = bool(delivery.get("llm_origin", False))
    bot_id = int(delivery.get("bot_id") or 0)
    group_id = int(delivery.get("group_id") or 0)
    candidate_codes = [str(item) for item in list(payload.get("candidate_cq_codes") or []) if str(item).strip()]
    observation = dict(payload.get("vision_observation") or {})
    observation.update({"job_id": job_id, "candidate_count": len(candidate_codes), "model_attempted": False})

    async def skip_if_gate_closed() -> bool:
        if not llm_origin:
            return False
        from pallas.product.llm.sticker_followup import llm_sticker_followup_gate_reason

        reason = await llm_sticker_followup_gate_reason(bot_id, group_id)
        if not reason:
            return False
        observation.update({"state": "skipped", "finished_at": time.time(), "error": reason})
        await save_sticker_vision_result(job_id, dict(payload), None, observation=observation)
        return True

    if await skip_if_gate_closed():
        return
    candidates = [(cq_code, image) for cq_code in candidate_codes if (image := await get_image(cq_code))]
    candidates = prepare_sticker_vision_candidates(candidates)
    observation.update({
        "job_id": job_id,
        "state": "running",
        "started_at": time.time(),
        "candidate_count": len(candidates),
    })
    if await skip_if_gate_closed():
        return
    try:
        async with _VISION_SELECT_SEMAPHORE:
            selected = await choose_sticker_with_vision(
                candidates,
                user_text=str(payload.get("user_text") or ""),
                timeout_sec=float(payload.get("timeout_sec") or 8.0),
                observation=observation,
                llm_origin=llm_origin,
                bot_id=bot_id,
                group_id=group_id,
            )
    except Exception as exc:
        observation.update({
            "state": "failed",
            "finished_at": time.time(),
            "error": f"{type(exc).__name__}: {str(exc)[:200]}",
        })
        await save_sticker_vision_result(job_id, dict(payload), None, observation=observation)
        raise
    if await skip_if_gate_closed():
        return
    await save_sticker_vision_result(job_id, dict(payload), selected, observation=observation)


async def save_sticker_vision_result(
    job_id: str,
    payload: dict[str, object],
    selected_cq_code: str | None,
    *,
    observation: dict[str, object] | None = None,
) -> None:
    """将 work 结果和任务本身放在同一条持久化记录中，避免额外结果表。"""
    backend = _storage_backend()
    value = dict(payload)
    value["vision_result"] = {"selected_cq_code": selected_cq_code}
    if observation is not None:
        value["vision_observation"] = dict(observation)
    if backend == "postgresql":
        from sqlalchemy import update

        from pallas.core.foundation.db.repository_pg import BackgroundJobRow, get_session

        async with get_session() as session:
            await session.execute(update(BackgroundJobRow).where(BackgroundJobRow.id == job_id).values(payload=value))
            await session.commit()
        return
    if backend == "sqlite":
        from sqlalchemy import update

        from pallas.core.foundation.db.repository_pg.schema import BackgroundJobRow
        from pallas.core.foundation.db.sqlite_storage import get_sqlite_session

        async with get_sqlite_session() as session:
            await session.execute(update(BackgroundJobRow).where(BackgroundJobRow.id == job_id).values(payload=value))
            await session.commit()
        return
    from pallas.core.foundation.db.modules import BackgroundJob

    await BackgroundJob.get_pymongo_collection().update_one({"job_id": job_id}, {"$set": {"payload": value}})


async def save_sticker_vision_delivery(
    job_id: str,
    payload: dict[str, object],
    *,
    state: str,
    error: str = "",
) -> None:
    """记录主进程实际发图结果，领取后不让任务停留在模糊的 sending；终态 sent/failed 会删除该行。"""
    delivery = payload.get("delivery") if isinstance(payload.get("delivery"), dict) else {}
    value = dict(payload)
    value["delivery"] = {**delivery, "state": state, "finished_at": time.time(), "error": error[:240] or None}
    is_terminal = state in {"sent", "failed"}
    backend = _storage_backend()
    if backend == "postgresql":
        from sqlalchemy import delete, update

        from pallas.core.foundation.db.repository_pg import BackgroundJobRow, get_session

        async with get_session() as session:
            await session.execute(update(BackgroundJobRow).where(BackgroundJobRow.id == job_id).values(payload=value))
            if is_terminal:
                await session.execute(delete(BackgroundJobRow).where(BackgroundJobRow.id == job_id))
            await session.commit()
        return
    if backend == "sqlite":
        from sqlalchemy import delete, update

        from pallas.core.foundation.db.repository_pg.schema import BackgroundJobRow
        from pallas.core.foundation.db.sqlite_storage import get_sqlite_session

        async with get_sqlite_session() as session:
            if is_terminal:
                await session.execute(delete(BackgroundJobRow).where(BackgroundJobRow.id == job_id))
            else:
                await session.execute(
                    update(BackgroundJobRow).where(BackgroundJobRow.id == job_id).values(payload=value)
                )
            await session.commit()
        return
    from pallas.core.foundation.db.modules import BackgroundJob

    collection = BackgroundJob.get_pymongo_collection()
    await collection.update_one({"job_id": job_id}, {"$set": {"payload": value}})
    if is_terminal:
        await collection.delete_one({"job_id": job_id})


async def read_sticker_vision_result(job_id: str) -> tuple[bool, str | None]:
    """返回 ``(ready, selected_cq_code)``；未完成与失败回退均由调用方处理。"""
    backend = _storage_backend()
    if backend == "postgresql":
        from sqlalchemy import select

        from pallas.core.foundation.db.repository_pg import BackgroundJobRow, get_session

        async with get_session(read_only=True) as session:
            statement = select(BackgroundJobRow.payload).where(BackgroundJobRow.id == job_id)
            row = (await session.execute(statement)).scalar_one_or_none()
        payload = dict(row or {})
    elif backend == "sqlite":
        from sqlalchemy import select

        from pallas.core.foundation.db.repository_pg.schema import BackgroundJobRow
        from pallas.core.foundation.db.sqlite_storage import get_sqlite_session

        async with get_sqlite_session() as session:
            row = (
                await session.execute(select(BackgroundJobRow.payload).where(BackgroundJobRow.id == job_id))
            ).scalar_one_or_none()
        payload = dict(row or {})
    else:
        from pallas.core.foundation.db.modules import BackgroundJob

        row = await BackgroundJob.find_one(BackgroundJob.job_id == job_id)
        payload = dict(row.payload or {}) if row else {}
    result = payload.get("vision_result")
    if not isinstance(result, dict) or "selected_cq_code" not in result:
        return False, None
    selected = result.get("selected_cq_code")
    return True, str(selected) if selected else None


async def claim_sticker_vision_delivery(bot_ids: set[int]) -> dict[str, object] | None:
    """原子领取一条已完成的选图派发记录，避免多主进程重复发送。"""
    if not bot_ids:
        return None
    from pallas.core.platform.observability import SlowPathTimer, slow_path_threshold_ms

    backend = _storage_backend()
    timer = SlowPathTimer(
        "sticker_vision.claim_delivery",
        threshold_ms=slow_path_threshold_ms("PALLAS_SLOW_STICKER_CLAIM_MS", 300.0),
        log_level="debug",
    )

    if backend == "postgresql":
        from sqlalchemy import String, cast, func, literal, select, type_coerce, update
        from sqlalchemy.dialects import postgresql

        from pallas.core.foundation.db.repository_pg import BackgroundJobRow, get_session

        target = (
            select(BackgroundJobRow.id)
            .where(
                BackgroundJobRow.kind == "sticker_vision.select",
                BackgroundJobRow.status == "done",
                BackgroundJobRow.payload["delivery"]["state"].astext == "pending",
                cast(BackgroundJobRow.payload["delivery"]["bot_id"].astext, String).in_([
                    str(bot_id) for bot_id in bot_ids
                ]),
            )
            .order_by(BackgroundJobRow.finished_at)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        claim_value = func.jsonb_set(
            BackgroundJobRow.payload,
            cast(func.string_to_array(literal("delivery,state"), literal(",")), postgresql.ARRAY(postgresql.TEXT)),
            type_coerce(literal("sending"), postgresql.JSONB),
            literal(False),
        )
        claim_value = func.jsonb_set(
            claim_value,
            cast(func.string_to_array(literal("delivery,claimed_at"), literal(",")), postgresql.ARRAY(postgresql.TEXT)),
            type_coerce(func.to_jsonb(func.extract("epoch", func.now())), postgresql.JSONB),
            literal(False),
        )
        async with get_session() as session:
            claimed = (
                await session.execute(
                    update(BackgroundJobRow)
                    .where(BackgroundJobRow.id.in_(target))
                    .values(payload=claim_value)
                    .returning(BackgroundJobRow.payload)
                )
            ).scalar_one_or_none()
            await session.commit()
            timer.mark("query")
            payload = dict(claimed or {})
            delivery = payload.get("delivery")
            if isinstance(delivery, dict) and delivery.get("state") == "sending":
                delivery["claimed_at"] = time.time()
                timer.finish(bot_ids=len(bot_ids), rows=1)
                return payload
            timer.finish(bot_ids=len(bot_ids), rows=0)
            return None

    if backend == "sqlite":
        return await _claim_sticker_vision_delivery_sqlite(bot_ids, timer)

    from pallas.core.foundation.db.modules import BackgroundJob

    collection = BackgroundJob.get_pymongo_collection()
    row = await collection.find_one_and_update(
        {
            "kind": "sticker_vision.select",
            "status": "done",
            "payload.delivery.state": "pending",
            "payload.delivery.bot_id": {"$in": sorted(bot_ids)},
        },
        {"$set": {"payload.delivery.state": "sending", "payload.delivery.claimed_at": time.time()}},
        return_document=True,
    )
    timer.finish(bot_ids=len(bot_ids), rows=int(row is not None))
    return dict(row.get("payload") or {}) if row else None


async def _claim_sticker_vision_delivery_sqlite(bot_ids: set[int], timer) -> dict[str, object] | None:
    from sqlalchemy import String, cast, func, select, update

    from pallas.core.foundation.db.repository_pg.schema import BackgroundJobRow
    from pallas.core.foundation.db.sqlite_storage import get_sqlite_session

    target = (
        select(BackgroundJobRow.id)
        .where(
            BackgroundJobRow.kind == "sticker_vision.select",
            BackgroundJobRow.status == "done",
            BackgroundJobRow.payload["delivery"]["state"].as_string() == "pending",
            cast(BackgroundJobRow.payload["delivery"]["bot_id"].as_string(), String).in_([
                str(bot_id) for bot_id in bot_ids
            ]),
        )
        .order_by(BackgroundJobRow.finished_at)
        .limit(1)
    )
    claim_value = func.json_set(
        BackgroundJobRow.payload,
        "$.delivery.state",
        "sending",
        "$.delivery.claimed_at",
        time.time(),
    )
    async with get_sqlite_session() as session:
        claimed = (
            await session.execute(
                update(BackgroundJobRow)
                .where(BackgroundJobRow.id.in_(target))
                .values(payload=claim_value)
                .returning(BackgroundJobRow.payload)
            )
        ).scalar_one_or_none()
        await session.commit()
    timer.mark("query")
    payload = dict(claimed or {})
    delivery = payload.get("delivery")
    if isinstance(delivery, dict) and delivery.get("state") == "sending":
        timer.finish(bot_ids=len(bot_ids), rows=1)
        return payload
    timer.finish(bot_ids=len(bot_ids), rows=0)
    return None


async def dispatch_sticker_vision_delivery_once() -> bool:
    from nonebot import get_bots
    from nonebot.adapters.onebot.v11 import Message, MessageSegment

    payload = await claim_sticker_vision_delivery({int(key) for key in get_bots() if str(key).isdigit()})
    if payload is None:
        return False
    delivery = payload.get("delivery") if isinstance(payload.get("delivery"), dict) else {}
    bot = get_bots().get(str(int(delivery.get("bot_id") or 0)))
    result = payload.get("vision_result") if isinstance(payload.get("vision_result"), dict) else {}
    raw_image = str(result.get("selected_cq_code") or delivery.get("fallback_cq_code") or "")
    job_id = str(payload.get("job_id") or "")
    llm_origin = bool(delivery.get("llm_origin", False))
    if llm_origin:
        from pallas.product.llm.sticker_followup import llm_sticker_followup_gate_reason

        gate_reason = await llm_sticker_followup_gate_reason(
            int(delivery.get("bot_id") or 0), int(delivery.get("group_id") or 0)
        )
        if gate_reason:
            await save_sticker_vision_delivery(job_id, payload, state="failed", error=gate_reason)
            return True
    if bot is None or not raw_image:
        await save_sticker_vision_delivery(job_id, payload, state="failed", error="发送目标或图片不可用")
        return True
    from pallas.core.shared.utils.media_cache import get_image
    from pallas.product.llm.sticker_followup import note_repeater_image_sent, should_send_repeater_image
    from pallas.product.llm.sticker_labels import content_hash_for_bytes

    message = Message()
    content_hash = ""
    for segment in Message(raw_image):
        if segment.type != "image":
            message += segment
            continue
        cached = await get_image(str(segment))
        if not cached:
            await save_sticker_vision_delivery(job_id, payload, state="failed", error="图片缓存已失效")
            return True
        content_hash = content_hash_for_bytes(cached)
        if not should_send_repeater_image(
            int(delivery.get("group_id") or 0),
            raw_image,
            cooldown_sec=int(delivery.get("cooldown_sec") or 0),
        ):
            await save_sticker_vision_delivery(job_id, payload, state="failed", error="表情图发送条件已失效")
            return True
        message += MessageSegment.image(file=cached)
    if llm_origin:
        gate_reason = await llm_sticker_followup_gate_reason(
            int(delivery.get("bot_id") or 0), int(delivery.get("group_id") or 0)
        )
        if gate_reason:
            await save_sticker_vision_delivery(job_id, payload, state="failed", error=gate_reason)
            return True
    try:
        await bot.call_api("send_group_msg", group_id=int(delivery.get("group_id") or 0), message=message)
    except Exception as exc:
        await save_sticker_vision_delivery(job_id, payload, state="failed", error=f"{type(exc).__name__}: {exc}")
        logger.warning(format_business_event("贴纸视觉投递", "失败", job_id=job_id, error=type(exc).__name__))
        return True
    await save_sticker_vision_delivery(job_id, payload, state="sent")
    note_repeater_image_sent(int(delivery.get("group_id") or 0), raw_image, content_hash=content_hash)
    logger.info(format_business_event("贴纸视觉投递", "已完成", job_id=job_id, group=delivery.get("group_id")))
    return True


async def run_sticker_vision_delivery_dispatcher() -> None:
    while True:
        woke = await _wait_for_dispatch_wake()
        await dispatch_sticker_vision_delivery_once()
        DELIVERY_WAKE_EVENT.clear()
        if not woke:
            # 无 NOTIFY 唤醒（Mongo / 未收到通知）：降频轮询兜底，避免空转挤占事件循环。
            await asyncio.sleep(_DISPATCH_FALLBACK_SEC)


async def _wait_for_dispatch_wake() -> bool:
    """等待事件触发；返回是否被显式唤醒（True）或超时兜底（False）。"""
    try:
        await asyncio.wait_for(DELIVERY_WAKE_EVENT.wait(), timeout=_DISPATCH_FALLBACK_SEC)
        return True
    except TimeoutError:
        return False


async def _set_delivery_wake_event() -> None:
    DELIVERY_WAKE_EVENT.set()


def bind_sticker_vision_delivery_dispatcher() -> None:
    from nonebot import get_driver

    from pallas.core.platform.work_jobs import pg_notify

    driver = get_driver()

    @driver.on_startup
    async def _on_startup() -> None:
        global _DISPATCH_TASK, _LISTEN_TASK
        if _LISTEN_TASK is None or _LISTEN_TASK.done():
            _LISTEN_TASK = asyncio.create_task(pg_notify.listen_delivery_ready(_set_delivery_wake_event))
        if _DISPATCH_TASK is None or _DISPATCH_TASK.done():
            _DISPATCH_TASK = asyncio.create_task(run_sticker_vision_delivery_dispatcher())

    @driver.on_shutdown
    async def _on_shutdown() -> None:
        global _DISPATCH_TASK, _LISTEN_TASK
        for task_name in ("_LISTEN_TASK", "_DISPATCH_TASK"):
            task = globals().get(task_name)
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                globals()[task_name] = None

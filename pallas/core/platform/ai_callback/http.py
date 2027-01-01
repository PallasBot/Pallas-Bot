"""异步任务 HTTP 回调路由。"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from typing import Literal

from fastapi import File, Form, Header, HTTPException, Request, UploadFile
from nonebot import get_app, get_driver
from pydantic import BaseModel, Field

from pallas.core.platform.ai_callback import ai_bearer
from pallas.core.platform.ai_callback.boundary_guard import install_ai_boundary_guard
from pallas.core.platform.ai_callback.internal_auth import (
    INTERNAL_TOKEN_HEADER,
)
from pallas.core.platform.ai_callback.media_probe import consume_media_probe
from pallas.core.platform.ai_callback.media_reconcile import reconcile_media_tasks_periodically
from pallas.core.platform.ai_callback.media_task_ledger import record_media_task_progress
from pallas.core.platform.ai_callback.runner import run_ai_callback, validate_callback_payload
from pallas.core.platform.ai_callback.task_registration import (
    AiTaskRegistrationRequest,
    register_ai_task_from_aux,
    unregister_ai_task_from_aux,
)
from pallas.core.platform.ai_callback.task_types import MediaSubmitFailure  # noqa: TC001 - FastAPI resolves the alias

_http_registered = False


class MediaTaskProgressBody(BaseModel):
    stage: str = Field(min_length=1, max_length=64)
    status: Literal["started", "completed", "failed"] = "completed"
    detail: str | None = Field(default=None, max_length=200)
    event_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9:_-]{1,96}$")
    occurred_at: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    attempt: int | None = Field(default=None, ge=1, le=1000)
    failure_class: str | None = Field(default=None, max_length=64)
    failure_detail: str | None = Field(default=None, max_length=240)


def _require_ai_bearer(authorization: str | None) -> None:
    if not ai_bearer.resolve_ai_bearer_token():
        raise HTTPException(status_code=503, detail="ai_bearer_unconfigured")
    if not ai_bearer.verify_ai_bearer(authorization):
        raise HTTPException(status_code=401, detail="ai_bearer_required")


def register_ai_callback_http() -> None:
    global _http_registered
    if _http_registered:
        return

    app = get_app()
    install_ai_boundary_guard(app)

    @app.post("/pallas/api/internal/ai/tasks/{task_id}")
    async def register_ai_task_route(
        task_id: str,
        body: AiTaskRegistrationRequest,
        request: Request,
        x_pallas_internal_token: str | None = Header(default=None, alias=INTERNAL_TOKEN_HEADER),
    ):
        if body.task_id != task_id:
            raise HTTPException(status_code=400, detail="task_id_mismatch")
        client_host = request.client.host if request.client else None
        return await register_ai_task_from_aux(
            task_id,
            body.task_status,
            user_request=body.user_request,
            client_host=client_host,
            internal_token=x_pallas_internal_token,
        )

    @app.delete("/pallas/api/internal/ai/tasks/{task_id}")
    async def unregister_ai_task_route(
        task_id: str,
        request: Request,
        failure_class: MediaSubmitFailure | None = None,
        x_pallas_internal_token: str | None = Header(default=None, alias=INTERNAL_TOKEN_HEADER),
    ):
        client_host = request.client.host if request.client else None
        return await unregister_ai_task_from_aux(
            task_id,
            client_host=client_host,
            internal_token=x_pallas_internal_token,
            failure_class=failure_class,
        )

    @app.post("/pallas/api/internal/media-tasks/{request_id}/progress")
    async def media_task_progress_route(
        request_id: str,
        body: MediaTaskProgressBody,
        authorization: str | None = Header(default=None),
    ):
        _require_ai_bearer(authorization)
        recorded = await asyncio.to_thread(
            record_media_task_progress,
            request_id,
            stage=body.stage,
            status=body.status,
            detail=body.detail,
            event_id=body.event_id,
            occurred_at=body.occurred_at,
            attempt=body.attempt,
            failure_class=body.failure_class,
            failure_detail=body.failure_detail,
        )
        return {"message": "ok" if recorded else "ignored"}

    @app.post("/pallas/api/internal/media-probe/{probe_id}")
    async def media_probe_route(probe_id: str, authorization: str | None = Header(default=None)):
        _require_ai_bearer(authorization)
        if not consume_media_probe(probe_id):
            raise HTTPException(status_code=404, detail="probe_not_found")
        return {"ok": True, "probe_id": probe_id}

    @app.post("/callback/{task_id}")
    async def ai_callback_route(
        task_id: str,
        status: str = Form(...),
        text: str | None = Form(None),
        agent_trace: str | None = Form(None),
        song_id: str | None = Form(None),
        chunk_index: int | None = Form(None),
        key: int | None = Form(None),
        history_summary: str | None = Form(None),
        history_keep_messages: int | None = Form(None),
        failure_class: str | None = Form(None),
        failure_detail: str | None = Form(None),
        queue_wait_ms: str | None = Form(None),
        task_runtime_ms: str | None = Form(None),
        remote_task_id: str | None = Form(None),
        attempt: str | None = Form(None),
        file: UploadFile | None = File(None),  # noqa: B008
        authorization: str | None = Header(default=None),
    ):
        _require_ai_bearer(authorization)
        validate_callback_payload(
            status=status,
            text=text,
            agent_trace=agent_trace,
            song_id=song_id,
            chunk_index=chunk_index,
            key=key,
            history_summary=history_summary,
            history_keep_messages=history_keep_messages,
            file=file,
        )
        return await run_ai_callback(
            task_id,
            status=status,
            text=text,
            agent_trace=agent_trace,
            song_id=song_id,
            chunk_index=chunk_index,
            key=key,
            history_summary=history_summary,
            history_keep_messages=history_keep_messages,
            file=file,
            execution_summary={
                "failure_class": failure_class,
                "failure_detail": failure_detail,
                "queue_wait_ms": queue_wait_ms,
                "task_runtime_ms": task_runtime_ms,
                "remote_task_id": remote_task_id,
                "attempt": attempt,
            },
        )

    periodic: asyncio.Task[None] | None = None
    driver = get_driver()

    @driver.on_startup
    async def start_media_reconciliation() -> None:
        nonlocal periodic
        periodic = asyncio.create_task(reconcile_media_tasks_periodically(), name="media-task-reconciliation")

    @driver.on_shutdown
    async def stop_media_reconciliation() -> None:
        if periodic is not None:
            periodic.cancel()
            with suppress(asyncio.CancelledError):
                await periodic

    _http_registered = True

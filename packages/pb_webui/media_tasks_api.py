"""控制台媒体任务观测 API：查询唱歌、TTS、点歌与画画任务。"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field

from packages.pb_webui.console_openapi_models import _ApiOkResponse

if TYPE_CHECKING:
    from packages.pb_webui.config import Config

MediaTaskCapability = Literal["sing", "tts", "play", "request", "draw"]
MediaTaskStateFilter = Literal["all", "active", "succeeded", "failed", "cancelled", "timeout", "interrupted"]


class MediaTaskStage(BaseModel):
    event: str
    at: float
    detail: str | None = None
    status: str | None = None
    event_id: str | None = None
    occurred_at: float | None = None
    attempt: int | None = None
    failure_class: str | None = None
    failure_detail: str | None = None


class MediaTaskRow(BaseModel):
    model_config = ConfigDict(extra="allow")

    request_id: str
    capability: str
    state: str
    bot_id: int
    group_id: int
    user_id: int | None = None
    submitted_at: float
    callback_received_at: float | None = None
    callback_binding_expired: bool | None = None
    delivery_started_at: float | None = None
    delivery_finished_at: float | None = None
    finished_at: float | None = None
    updated_at: float
    failure_class: str | None = None
    error: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)
    stages: list[MediaTaskStage] = Field(default_factory=list)
    queue_wait_ms: int | None = None
    task_runtime_ms: int | None = None
    duration_ms: int | None = None
    callback_wait_ms: int | None = None
    delivery_ms: int | None = None


class DrawReferencePreview(BaseModel):
    name: str
    thumbnail: str


class MediaTaskBody(BaseModel):
    references: list[DrawReferencePreview] = Field(default_factory=list)
    input_text: str | None = None
    output_text: str | None = None
    expires_at: float


class MediaTaskDetail(MediaTaskRow):
    body: MediaTaskBody | None = None
    generated_image: bool = False


class MediaTaskListData(BaseModel):
    scope: dict[str, int | None]
    capability: str | None = None
    state: str
    submitted_from: float | None = None
    submitted_to: float | None = None
    q: str | None = None
    counts: dict[str, int]
    total: int
    count: int
    offset: int
    limit: int
    items: list[MediaTaskRow]


def register_media_tasks_router(router: APIRouter, *, x: str, plugin_config: Config) -> None:
    _ = plugin_config

    @router.get(
        f"{x}/llm/media-tasks",
        include_in_schema=True,
        response_model=_ApiOkResponse[MediaTaskListData],
    )
    async def media_tasks_list(
        bot_id: Annotated[int | None, Query(ge=1)] = None,
        group_id: Annotated[int | None, Query(ge=0)] = None,
        capability: Annotated[MediaTaskCapability | None, Query()] = None,
        state: Annotated[MediaTaskStateFilter, Query()] = "all",
        submitted_from: Annotated[float | None, Query(ge=0, allow_inf_nan=False)] = None,
        submitted_to: Annotated[float | None, Query(ge=0, allow_inf_nan=False)] = None,
        q: Annotated[str | None, Query(max_length=128)] = None,
        offset: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
    ) -> dict[str, Any]:
        from pallas.core.platform.ai_callback.media_task_ledger import (
            MediaTaskLedgerError,
            list_media_tasks,
        )

        if submitted_from is not None and submitted_to is not None and submitted_from >= submitted_to:
            raise HTTPException(status_code=422, detail="开始时间须早于结束时间")
        try:
            data = await asyncio.to_thread(
                list_media_tasks,
                bot_id=bot_id,
                group_id=group_id,
                capability=capability,
                state=state,
                submitted_from=submitted_from,
                submitted_to=submitted_to,
                q=q,
                offset=offset,
                limit=limit,
            )
        except MediaTaskLedgerError as exc:
            raise HTTPException(status_code=503, detail="媒体任务存储暂不可用") from exc
        return {"ok": True, "data": data}

    @router.get(
        f"{x}/llm/media-tasks/{{request_id}}",
        include_in_schema=True,
        response_model=_ApiOkResponse[MediaTaskDetail],
    )
    async def media_task_detail(
        request_id: str,
        response: Response,
        bot_id: Annotated[int | None, Query(ge=1)] = None,
        group_id: Annotated[int | None, Query(ge=0)] = None,
    ) -> dict[str, Any]:
        from pallas.core.platform.ai_callback.media_task_ledger import (
            MediaTaskLedgerError,
            get_media_task,
            read_media_task_body,
        )

        try:
            item = await asyncio.to_thread(
                get_media_task,
                request_id,
                bot_id=bot_id,
                group_id=group_id,
            )
        except MediaTaskLedgerError as exc:
            raise HTTPException(status_code=503, detail="媒体任务存储暂不可用") from exc
        if item is None:
            raise HTTPException(status_code=404, detail="任务不存在")
        # Text is separate from the persistent metadata ledger and only available for a scoped detail.
        response.headers["Cache-Control"] = "private, no-store"
        item["body"] = await asyncio.to_thread(read_media_task_body, item)
        from packages.pb_webui.draw_archive_api import task_entry

        if item["body"] is not None:
            try:
                item["generated_image"] = await asyncio.to_thread(task_entry, item) is not None
            except OSError:
                item["generated_image"] = False
        return {"ok": True, "data": item}

    @router.get(
        f"{x}/llm/media-tasks/{{request_id}}/draw-image",
        response_class=Response,
        responses={200: {"content": {"image/png": {}, "image/jpeg": {}, "image/webp": {}, "image/gif": {}}}},
    )
    async def media_task_draw_image(
        request_id: str,
        bot_id: Annotated[int | None, Query(ge=1)] = None,
        group_id: Annotated[int | None, Query(ge=0)] = None,
        download: bool = False,
        thumbnail: bool = False,
    ) -> Response:
        from packages.pb_webui.draw_archive_api import image_response, task_entry
        from pallas.core.platform.ai_callback.media_task_ledger import (
            MediaTaskLedgerError,
            get_media_task,
            read_media_task_body,
        )

        try:
            item = await asyncio.to_thread(get_media_task, request_id, bot_id=bot_id, group_id=group_id)
            entry = await asyncio.to_thread(task_entry, item) if item is not None else None
            result = await image_response(entry, download=download, thumbnail=thumbnail)
            # The diagnostic can be disabled or expire while reading the file.
            if item is None or await asyncio.to_thread(read_media_task_body, item) is None:
                raise HTTPException(status_code=404, detail="图片不存在或正文记录已过期")
            return result
        except (OSError, MediaTaskLedgerError) as exc:
            raise HTTPException(status_code=503, detail="绘图归档暂不可用") from exc

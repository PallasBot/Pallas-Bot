"""Deployment-wide opt-in for short-lived task message diagnostics."""

from __future__ import annotations

import asyncio
import sqlite3
from typing import TYPE_CHECKING

from fastapi import APIRouter, Header, HTTPException, Query, Response
from pydantic import BaseModel, StrictBool

from packages.pb_webui.console_openapi_models import _ApiOkResponse
from pallas.core.foundation.task_body_observation import (
    FAILED_DRAW_HOURS,
    MAX_RECORDS,
    RETENTION_HOURS,
    get_task_body_setting,
    set_task_body_enabled,
)

if TYPE_CHECKING:
    from collections.abc import Callable


class TaskBodySetting(BaseModel):
    enabled: bool
    retention_hours: int = RETENTION_HOURS
    failed_draw_hours: int = FAILED_DRAW_HOURS
    max_records: int = MAX_RECORDS


class TaskBodySettingUpdate(BaseModel):
    enabled: StrictBool


def register_task_body_router(router: APIRouter, *, x: str, check_write_token: Callable[..., None]) -> None:
    @router.get(f"{x}/llm/task-body-setting", response_model=_ApiOkResponse[TaskBodySetting])
    async def task_body_get(response: Response) -> dict:
        response.headers["Cache-Control"] = "private, no-store"
        try:
            enabled = await asyncio.to_thread(get_task_body_setting)
        except (OSError, sqlite3.Error) as exc:
            raise HTTPException(status_code=503, detail="任务正文设置暂不可用") from exc
        return {"ok": True, "data": TaskBodySetting(enabled=enabled).model_dump()}

    @router.put(f"{x}/llm/task-body-setting", response_model=_ApiOkResponse[TaskBodySetting])
    async def task_body_put(
        body: TaskBodySettingUpdate,
        response: Response,
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> dict:
        response.headers["Cache-Control"] = "private, no-store"
        check_write_token(x_pallas_token=x_pallas_token, token=token)
        try:
            enabled = await asyncio.to_thread(set_task_body_enabled, body.enabled)
        except (OSError, sqlite3.Error) as exc:
            raise HTTPException(status_code=503, detail="保存任务正文设置失败") from exc
        return {"ok": True, "data": TaskBodySetting(enabled=enabled).model_dump()}

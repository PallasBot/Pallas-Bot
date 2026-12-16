"""控制台黑话词条管理 API。"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from fastapi import APIRouter, Header, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from pallas.product.jargon import (
    JargonConflictError,
    JargonNotFoundError,
    JargonStoreError,
    create_jargon_entry,
    delete_jargon_entry,
    get_jargon_entry,
    list_jargon_entries,
    update_jargon_entry,
)

if TYPE_CHECKING:
    from .config import Config


class JargonCreateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    group_id: int = Field(gt=0, strict=True)
    term: str = Field(min_length=1, max_length=40)
    meaning: str = Field(min_length=1, max_length=240)
    status: str = Field(default="active", pattern="^(pending|active|rejected)$")
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    allow_update: bool = True


class JargonUpdateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    revision: int = Field(ge=1, strict=True)
    meaning: str | None = Field(default=None, min_length=1, max_length=240)
    status: str | None = Field(default=None, pattern="^(pending|active|rejected)$")
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    allow_update: bool | None = None


def register_jargon_router(
    router: APIRouter,
    *,
    x: str,
    plugin_config: Config,
    check_write_token,
) -> None:
    @router.get(f"{x}/jargon", include_in_schema=True)
    async def jargon_list(
        group_id: int | None = Query(default=None, ge=1),
        status: str = Query(default=""),
        query: str = Query(default="", max_length=100),
    ) -> JSONResponse:
        try:
            entries = await asyncio.to_thread(
                list_jargon_entries,
                group_id=group_id,
                status=status.strip(),
                query=query,
            )
        except JargonStoreError as exc:
            raise HTTPException(status_code=503, detail="黑话存储暂不可用") from exc
        return JSONResponse({
            "ok": True,
            "data": {
                "items": [entry.model_dump(mode="json") for entry in entries],
                "count": len(entries),
            },
        })

    @router.get(f"{x}/jargon/{{entry_id}}", include_in_schema=True)
    async def jargon_detail(entry_id: str) -> JSONResponse:
        try:
            entry = await asyncio.to_thread(get_jargon_entry, entry_id)
        except JargonStoreError as exc:
            raise HTTPException(status_code=503, detail="黑话存储暂不可用") from exc
        if entry is None:
            raise HTTPException(status_code=404, detail="黑话词条不存在")
        return JSONResponse({"ok": True, "data": entry.model_dump(mode="json")})

    @router.post(f"{x}/jargon", include_in_schema=True)
    async def jargon_create(
        body: JargonCreateBody,
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        try:
            entry = await asyncio.to_thread(
                create_jargon_entry,
                group_id=body.group_id,
                term=body.term,
                meaning=body.meaning,
                status=body.status,  # type: ignore[arg-type]
                confidence=body.confidence,
                allow_update=body.allow_update,
            )
        except JargonConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except JargonStoreError as exc:
            raise HTTPException(status_code=503, detail="黑话存储暂不可用") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse({"ok": True, "data": entry.model_dump(mode="json")})

    @router.put(f"{x}/jargon/{{entry_id}}", include_in_schema=True)
    async def jargon_update(
        entry_id: str,
        body: JargonUpdateBody,
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        try:
            entry = await asyncio.to_thread(
                update_jargon_entry,
                entry_id,
                revision=body.revision,
                meaning=body.meaning,
                status=body.status,  # type: ignore[arg-type]
                confidence=body.confidence,
                allow_update=body.allow_update,
            )
        except JargonNotFoundError as exc:
            raise HTTPException(status_code=404, detail="黑话词条不存在") from exc
        except JargonConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except JargonStoreError as exc:
            raise HTTPException(status_code=503, detail="黑话存储暂不可用") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse({"ok": True, "data": entry.model_dump(mode="json")})

    @router.delete(f"{x}/jargon/{{entry_id}}", include_in_schema=True)
    async def jargon_delete(
        entry_id: str,
        revision: int | None = Query(default=None, ge=1),
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        try:
            await asyncio.to_thread(delete_jargon_entry, entry_id, revision=revision)
        except JargonNotFoundError as exc:
            raise HTTPException(status_code=404, detail="黑话词条不存在") from exc
        except JargonConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except JargonStoreError as exc:
            raise HTTPException(status_code=503, detail="黑话存储暂不可用") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse({"ok": True, "data": {"deleted": True, "entry_id": entry_id}})

"""控制台相通组管理 API：按能力划分的跨群共享范围。"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from fastapi import APIRouter, Header, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from pallas.product.sharing_groups import (
    DEFAULT_SHARING_GROUP_COLOR,
    SHARING_GROUP_CAPABILITIES,
    SharingGroupConflictError,
    SharingGroupNotFoundError,
    SharingGroupStoreError,
    create_sharing_group,
    delete_sharing_group,
    get_sharing_group,
    list_sharing_groups,
    resolve_shared_group_ids,
    update_sharing_group,
)

if TYPE_CHECKING:
    from .config import Config


class SharingGroupBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=100)
    color: str = Field(default=DEFAULT_SHARING_GROUP_COLOR, pattern=r"^#[0-9a-fA-F]{6}$")
    note: str = Field(default="", max_length=4000)
    enabled: bool = True
    member_group_ids: list[int] = Field(default_factory=list)
    capabilities: dict[str, bool] = Field(default_factory=dict)


class SharingGroupUpdateBody(SharingGroupBody):
    revision: int = Field(ge=1, strict=True)


def register_sharing_groups_router(
    router: APIRouter,
    *,
    x: str,
    plugin_config: Config,
    check_write_token,
) -> None:
    @router.get(f"{x}/sharing-groups", include_in_schema=True)
    async def sharing_groups_list() -> JSONResponse:
        try:
            groups = await asyncio.to_thread(list_sharing_groups)
        except SharingGroupStoreError as exc:
            raise HTTPException(status_code=503, detail="相通组存储暂不可用") from exc
        return JSONResponse({
            "ok": True,
            "data": {
                "items": [group.model_dump(mode="json") for group in groups],
                "count": len(groups),
                "capabilities": [
                    {"id": capability, "label": label} for capability, label in SHARING_GROUP_CAPABILITIES.items()
                ],
            },
        })

    @router.get(f"{x}/sharing-groups/resolve", include_in_schema=True)
    async def sharing_groups_resolve(
        group_id: int = Query(..., ge=1),
        capability: str = Query(default="corpus"),
    ) -> JSONResponse:
        if capability not in SHARING_GROUP_CAPABILITIES:
            raise HTTPException(status_code=400, detail="未知的共享能力")
        members = await asyncio.to_thread(resolve_shared_group_ids, group_id, capability)
        return JSONResponse({
            "ok": True,
            "data": {
                "group_id": group_id,
                "capability": capability,
                "member_group_ids": sorted(members),
            },
        })

    @router.get(f"{x}/sharing-groups/{{group_id}}", include_in_schema=True)
    async def sharing_groups_detail(group_id: str) -> JSONResponse:
        try:
            group = await asyncio.to_thread(get_sharing_group, group_id)
        except SharingGroupStoreError as exc:
            raise HTTPException(status_code=503, detail="相通组存储暂不可用") from exc
        if group is None:
            raise HTTPException(status_code=404, detail="相通组不存在")
        return JSONResponse({"ok": True, "data": group.model_dump(mode="json")})

    @router.post(f"{x}/sharing-groups", include_in_schema=True)
    async def sharing_groups_create(
        body: SharingGroupBody,
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        try:
            group = await asyncio.to_thread(
                create_sharing_group,
                name=body.name,
                color=body.color,
                note=body.note,
                enabled=body.enabled,
                member_group_ids=body.member_group_ids,
                capabilities=body.capabilities,
            )
        except SharingGroupStoreError as exc:
            raise HTTPException(status_code=503, detail="相通组存储暂不可用") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse({"ok": True, "data": group.model_dump(mode="json")})

    @router.put(f"{x}/sharing-groups/{{group_id}}", include_in_schema=True)
    async def sharing_groups_update(
        group_id: str,
        body: SharingGroupUpdateBody,
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        try:
            group = await asyncio.to_thread(
                update_sharing_group,
                group_id,
                revision=body.revision,
                name=body.name,
                color=body.color,
                note=body.note,
                enabled=body.enabled,
                member_group_ids=body.member_group_ids,
                capabilities=body.capabilities,
            )
        except SharingGroupNotFoundError as exc:
            raise HTTPException(status_code=404, detail="相通组不存在") from exc
        except SharingGroupConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except SharingGroupStoreError as exc:
            raise HTTPException(status_code=503, detail="相通组存储暂不可用") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse({"ok": True, "data": group.model_dump(mode="json")})

    @router.delete(f"{x}/sharing-groups/{{group_id}}", include_in_schema=True)
    async def sharing_groups_delete(
        group_id: str,
        revision: int = Query(..., ge=1),
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        try:
            await asyncio.to_thread(delete_sharing_group, group_id, revision=revision)
        except SharingGroupNotFoundError as exc:
            raise HTTPException(status_code=404, detail="相通组不存在") from exc
        except SharingGroupConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except SharingGroupStoreError as exc:
            raise HTTPException(status_code=503, detail="相通组存储暂不可用") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse({"ok": True, "data": {"deleted": True, "group_id": group_id}})

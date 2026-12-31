"""数据包管理，仅挂载到鉴权路由。"""

import asyncio

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field


class Automatic(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    auto_update: bool


class Policy(Automatic):
    id: str
    enabled: bool
    interval_hours: int = Field(ge=1, le=720)


class Update(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str | None = Field(default=None, min_length=1)


class PackState(Policy):
    label: str
    source: str
    installed: bool
    version: str
    size_bytes: int
    running: bool
    last_check: int
    last_success: int
    error: str


class Inventory(Automatic):
    packs: list[PackState]


class Result(BaseModel):
    ok: bool
    data: Inventory


def register_data_packs(router: APIRouter, x: str) -> None:

    @router.get(f"{x}/data-packs")
    async def inventory() -> Result:
        from pallas.product.arknights_kb.packs import manager

        return Result(ok=True, data=await asyncio.to_thread(manager.status))

    @router.post(f"{x}/data-packs/config")
    async def configure(
        body: Policy | Automatic,
    ) -> dict[str, bool]:
        from pallas.product.arknights_kb.packs import manager

        try:
            await asyncio.to_thread(
                manager.configure, pack_id=getattr(body, "id", None), **body.model_dump(exclude={"id"})
            )
        except ValueError as exc:
            raise HTTPException(400, "未知数据包或配置无效") from exc
        return {"ok": True}

    @router.post(f"{x}/data-packs/update")
    async def update(body: Update) -> dict[str, bool]:
        from pallas.product.arknights_kb.packs import manager

        try:
            if not manager.schedule(body.id):
                raise HTTPException(409, "没有可更新的数据包，请检查启用状态或等待当前任务完成")
        except ValueError as exc:
            raise HTTPException(400, "未知数据包") from exc
        return {"ok": True}

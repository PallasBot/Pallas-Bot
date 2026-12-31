"""Authenticated gallery of the draw plugin's existing local files."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import re
import stat
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, Header, HTTPException, Query, Response
from PIL import Image, ImageOps
from pydantic import BaseModel, Field

from packages.pb_webui.console_openapi_models import _ApiOkResponse
from packages.pb_webui.extended_common import check_pallas_write_token
from pallas.core.foundation.paths import DATA_ROOT

if TYPE_CHECKING:
    from pathlib import Path

    from packages.pb_webui.config import Config

_NAME = re.compile(
    r"([0-9]{10,16})_([0-9]{1,20})_([0-9]{1,20})(?:_([0-9]{1,20})_([0-9a-f]{64}|none)_[0-9a-f]{32})?\.png"
)
_ID = re.compile(r"[0-9a-f]{64}")
_MAX_IMAGE_BYTES = 32 * 1024 * 1024
_PRIVATE = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
_IMAGE_LIMIT = asyncio.Semaphore(2)


class DrawArchiveItem(BaseModel):
    id: str
    created_at: float
    bot_id: str | None
    group_id: str
    user_id: str
    size: int


class DrawArchivePage(BaseModel):
    total: int
    total_bytes: int
    items: list[DrawArchiveItem]


class DrawArchiveDelete(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=48)


class DrawArchiveDeleteResult(BaseModel):
    removed: int


class DrawArchiveRestoreResult(BaseModel):
    restored: int


@dataclass(frozen=True)
class Entry:
    row: DrawArchiveItem
    path: Path
    info: os.stat_result
    task_key: str | None


def archive_directory() -> Path:
    return DATA_ROOT / "draw" / "draw_archive"


def trash_directory() -> Path:
    return archive_directory() / ".trash"


def archive_entries() -> list[Entry]:
    directory = archive_directory()
    # Refuse linked directories and non-regular files. Do not trust index.json:
    # historical copies may contain old, absolute paths from another host.
    if directory.is_symlink() or directory.parent.is_symlink() or DATA_ROOT.is_symlink() or not directory.is_dir():
        return []
    entries = []
    for path in directory.iterdir():
        match = _NAME.fullmatch(path.name)
        if match is None:
            continue
        created_at = int(match[1]) / 1000
        if created_at > time.time() + 300:
            continue
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
            continue
        identifier = hashlib.sha256(f"{path.name}:{info.st_ino}:{info.st_mtime_ns}:{info.st_size}".encode()).hexdigest()
        entries.append(
            Entry(
                row=DrawArchiveItem(
                    id=identifier,
                    created_at=created_at,
                    bot_id=match[4] if match[4] not in (None, "0") else None,
                    group_id=match[2],
                    user_id=match[3],
                    size=info.st_size,
                ),
                path=path,
                info=info,
                task_key=match[5],
            )
        )
    return sorted(entries, key=lambda entry: (entry.row.created_at, entry.row.id), reverse=True)


def find_entry(identifier: str) -> Entry | None:
    if not _ID.fullmatch(identifier):
        return None
    return next((entry for entry in archive_entries() if entry.row.id == identifier), None)


def task_entry(record: dict) -> Entry | None:
    if record.get("capability") != "draw" or record.get("state") != "succeeded":
        return None
    from pallas.core.platform.ai_callback.media_task_ledger import read_media_task_body

    if read_media_task_body(record) is None:
        return None
    identity = [record.get(key) for key in ("request_id", "bot_id", "group_id", "user_id", "submitted_at")]
    key = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
    return next((entry for entry in archive_entries() if entry.task_key == key), None)


def same_file(left: os.stat_result, right: os.stat_result) -> bool:
    return stat.S_ISREG(right.st_mode) and (left.st_dev, left.st_ino, left.st_size, left.st_mtime_ns) == (
        right.st_dev,
        right.st_ino,
        right.st_size,
        right.st_mtime_ns,
    )


def image_bytes(entry: Entry, *, thumbnail: bool = False) -> tuple[bytes, str] | None:
    if entry.info.st_size > _MAX_IMAGE_BYTES:
        return None
    try:
        fd = os.open(entry.path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
        with os.fdopen(fd, "rb") as stream:
            if not same_file(entry.info, os.fstat(stream.fileno())):
                return None
            payload = stream.read(_MAX_IMAGE_BYTES + 1)
            if len(payload) != entry.info.st_size or not same_file(entry.info, os.fstat(stream.fileno())):
                return None
        if payload.startswith(b"\x89PNG\r\n\x1a\n"):
            mime = "image/png"
        elif payload.startswith(b"\xff\xd8\xff"):
            mime = "image/jpeg"
        elif payload.startswith((b"GIF87a", b"GIF89a")):
            mime = "image/gif"
        elif payload.startswith(b"RIFF") and payload[8:12] == b"WEBP":
            mime = "image/webp"
        else:
            return None
        if not thumbnail:
            return payload, mime
        # Generate a small first frame on demand; no persistent second copy.
        with Image.open(io.BytesIO(payload), formats=("PNG", "JPEG", "GIF", "WEBP")) as image:
            if max(image.size) > 8192 or image.width * image.height > 16_000_000:
                return None
            with ImageOps.exif_transpose(image) as oriented, oriented.convert("RGBA") as rgba:
                rgba.thumbnail((384, 384), Image.Resampling.LANCZOS)
                rgba.info.clear()
                buffer = io.BytesIO()
                rgba.save(buffer, format="PNG")
                return buffer.getvalue(), "image/png"
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return None


async def image_response(entry: Entry | None, *, thumbnail: bool = False, download: bool = False) -> Response:
    if entry is None:
        raise HTTPException(status_code=404, detail="图片不存在或已清理")
    async with _IMAGE_LIMIT:
        result = await asyncio.to_thread(image_bytes, entry, thumbnail=thumbnail)
    if result is None:
        raise HTTPException(status_code=404, detail="图片已清理或格式不支持")
    payload, mime = result
    headers = dict(_PRIVATE)
    if download:
        ext = mime.split("/")[-1]
        headers["Content-Disposition"] = f'attachment; filename="draw-{entry.row.id[:12]}.{ext}"'
    return Response(content=payload, media_type=mime, headers=headers)


def delete_entries(ids: list[str]) -> int:
    wanted = set(ids)
    if any(not _ID.fullmatch(identifier) for identifier in wanted):
        raise HTTPException(status_code=422, detail="无效图片 ID")
    trash = trash_directory()
    trash.mkdir(parents=True, exist_ok=True)
    removed = 0
    for entry in archive_entries():
        if entry.row.id not in wanted:
            continue
        try:
            if same_file(entry.info, entry.path.lstat()):
                entry.path.replace(trash / f"{entry.row.id}--{entry.path.name}")
                removed += 1
        except FileNotFoundError:
            continue
    return removed


def restore_entries(ids: list[str]) -> int:
    wanted = set(ids)
    if any(not _ID.fullmatch(identifier) for identifier in wanted):
        raise HTTPException(status_code=422, detail="无效图片 ID")
    directory = archive_directory()
    restored = 0
    trash = trash_directory()
    if not trash.is_dir():
        return 0
    for path in trash.iterdir():
        if not path.is_file():
            continue
        identifier, separator, original_name = path.name.partition("--")
        if separator != "--" or identifier not in wanted or _NAME.fullmatch(original_name) is None:
            continue
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        actual_id = hashlib.sha256(
            f"{original_name}:{info.st_ino}:{info.st_mtime_ns}:{info.st_size}".encode()
        ).hexdigest()
        if actual_id != identifier or (directory / original_name).exists():
            continue
        path.replace(directory / original_name)
        restored += 1
    return restored


def register_draw_archive_router(router: APIRouter, *, x: str, plugin_config: Config) -> None:
    @router.get(f"{x}/draw-archive", response_model=_ApiOkResponse[DrawArchivePage])
    async def list_draw_archive(
        response: Response,
        bot_id: Annotated[str | None, Query(pattern=r"^[0-9]{1,20}$")] = None,
        group_id: Annotated[str | None, Query(pattern=r"^[0-9]{1,20}$")] = None,
        user_id: Annotated[str | None, Query(pattern=r"^[0-9]{1,20}$")] = None,
        created_from: Annotated[float | None, Query(ge=0, allow_inf_nan=False)] = None,
        created_to: Annotated[float | None, Query(ge=0, allow_inf_nan=False)] = None,
        offset: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=1, le=48)] = 12,
    ) -> dict:
        response.headers.update(_PRIVATE)
        if created_from is not None and created_to is not None and created_from >= created_to:
            raise HTTPException(status_code=422, detail="开始日期须早于结束日期")
        try:
            entries = await asyncio.to_thread(archive_entries)
        except OSError as exc:
            raise HTTPException(status_code=503, detail="绘图归档暂不可用") from exc
        rows = [
            entry.row
            for entry in entries
            if (bot_id is None or entry.row.bot_id == bot_id)
            and (group_id is None or entry.row.group_id == group_id)
            and (user_id is None or entry.row.user_id == user_id)
            and (created_from is None or entry.row.created_at >= created_from)
            and (created_to is None or entry.row.created_at < created_to)
        ]
        return {
            "ok": True,
            "data": {
                "total": len(rows),
                "total_bytes": sum(row.size for row in rows),
                "items": rows[offset : offset + limit],
            },
        }

    @router.get(
        f"{x}/draw-archive/{{identifier}}/image",
        response_class=Response,
        responses={200: {"content": {"image/png": {}, "image/jpeg": {}, "image/webp": {}, "image/gif": {}}}},
    )
    async def draw_archive_image(identifier: str, thumbnail: bool = False, download: bool = False) -> Response:
        return await image_response(
            await asyncio.to_thread(find_entry, identifier), thumbnail=thumbnail, download=download
        )

    @router.post(f"{x}/draw-archive/delete", response_model=_ApiOkResponse[DrawArchiveDeleteResult])
    async def delete_draw_archive(
        body: DrawArchiveDelete,
        response: Response,
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> dict:
        check_pallas_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        response.headers.update(_PRIVATE)
        try:
            removed = await asyncio.to_thread(delete_entries, body.ids)
        except OSError as exc:
            raise HTTPException(status_code=503, detail="清理归档失败，请刷新后重试") from exc
        return {"ok": True, "data": {"removed": removed}}

    @router.post(f"{x}/draw-archive/restore", response_model=_ApiOkResponse[DrawArchiveRestoreResult])
    async def restore_draw_archive(
        body: DrawArchiveDelete,
        response: Response,
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> dict:
        check_pallas_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        response.headers.update(_PRIVATE)
        try:
            restored = await asyncio.to_thread(restore_entries, body.ids)
        except OSError as exc:
            raise HTTPException(status_code=503, detail="恢复归档失败，请刷新后重试") from exc
        return {"ok": True, "data": {"restored": restored}}

"""Authenticated deployment-wide appearance settings and bounded wallpaper storage."""

# ruff: noqa: N815 -- wire names match the existing WebUI preference keys.
from __future__ import annotations

import io
import os
import re
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal
from uuid import uuid4

import anyio
from fastapi import APIRouter, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from nonebot.log import logger
from PIL import Image, ImageOps
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from pallas.core.foundation.fs_lock import interprocess_file_lock
from pallas.core.foundation.logging.throttle import log_rate_limited

from .data_dir import pb_webui_data_dir
from .misans import FontInstall, FontInstallState

if TYPE_CHECKING:
    from collections.abc import Callable

_MAX_BYTES = 20 * 1024 * 1024
_MAX_BODY = _MAX_BYTES + 64 * 1024
_MAX_PIXELS = 16_000_000
_FORMATS = ("PNG", "JPEG", "WEBP", "AVIF", "BMP", "GIF")
_REVISION = r"^[0-9a-f]{32}$"
_IMAGE_FILE = re.compile(r"^[0-9a-f]{32}\.webp$")
Revision = Annotated[str, Field(pattern=_REVISION)]
Integer = Annotated[int, Field(strict=True)]
_HEADERS = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
_upload_limiter = anyio.CapacityLimiter(2)


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class FontConsent(_StrictModel):
    accepted: Literal[True]


class UiPrefs(_StrictModel):
    theme: Literal["dark", "light", "system"] = "system"
    controlRadius: Integer = Field(default=10, ge=0, le=24)
    radius: Literal["tight", "default", "round"] = "default"
    surfaceStyle: Literal["solid", "glass", "liquid"] = "glass"
    density: Literal["comfortable", "compact"] = "comfortable"
    motionPreference: Literal["standard", "gentle", "off"] = "standard"
    accentPreset: Literal["sky", "indigo", "emerald", "rose", "amber", "violet", "custom"] = "violet"
    customAccent: str = Field(default="#A78BFA", pattern=r"^#[0-9A-Fa-f]{6}$")
    fontMode: Literal["misans", "system", "custom"] = "misans"
    customFontFamily: str = Field(default="", max_length=80, pattern=r"^[\p{L}\p{M}\p{N} ._+&'()\-]*$")
    uiPreset: Literal["gs", "shadcn"] = "shadcn"
    sidebarCollapsed: bool = False
    sidebarLayout: Literal["docked", "floating", "line"] = "docked"
    sidebarWidth: Literal["compact", "default", "wide"] = "default"
    workspaceSwitchMode: Literal["tabs", "dropdown", "bottom"] = "dropdown"
    glassBlur: Integer = Field(default=12, ge=0, le=60)
    cardGlassOpacity: float = Field(default=0.25, ge=0, le=1)
    shadowIntensity: float = Field(default=0.55, ge=0, le=2.5)
    showUpdateChangelog: bool = True
    tablePageSize: Integer = Field(default=12, ge=4, le=80)
    botGitHistoryLimit: Integer = Field(default=10, ge=5, le=50)

    @field_validator("customAccent")
    @classmethod
    def normalize_custom_accent(cls, color: str) -> str:
        return color.upper()

    @field_validator("customFontFamily")
    @classmethod
    def normalize_font_family(cls, family: str) -> str:
        return family.strip()


class WallpaperPrefs(_StrictModel):
    preset: Literal["none", "ice", "slate", "night"] = "none"
    fit: Literal["cover", "contain"] = "cover"
    blur: Integer = Field(default=0, ge=0, le=48)
    scrim: Integer = Field(default=80, ge=0, le=100)


class WallpaperImage(_StrictModel):
    revision: Revision
    mime: Literal["image/webp"] = "image/webp"
    size: Integer = Field(gt=0, le=_MAX_BYTES)


class WallpaperState(WallpaperPrefs):
    image: WallpaperImage | None = None


class UiState(_StrictModel):
    initialized: bool = False
    revision: Revision | None = None
    prefs: UiPrefs = Field(default_factory=UiPrefs)
    wallpaper: WallpaperState = Field(default_factory=WallpaperState)


class UiStateEnvelope(_StrictModel):
    ok: Literal[True] = True
    data: UiState


class UiRevision(_StrictModel):
    revision: Revision | None


class UiPatch(UiRevision):
    prefs: UiPrefs | None = None
    wallpaper: WallpaperPrefs | None = None


def _root() -> Path:
    root = pb_webui_data_dir(create=False) / "ui-preferences"
    if root.is_symlink():
        raise OSError("invalid preferences directory")
    return root


def _load(root: Path) -> UiState:
    path = root / "prefs.json"
    if path.is_symlink():
        raise OSError("invalid preferences file")
    try:
        with path.open("rb") as source:
            raw = source.read(64 * 1024 + 1)
    except FileNotFoundError:
        return UiState()
    if len(raw) > 64 * 1024:
        raise OSError("invalid preferences size")
    state = UiState.model_validate_json(raw)
    if not state.initialized or state.revision is None:
        raise OSError("invalid stored preferences")
    return state


def _write(path: Path, data: bytes) -> None:
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".ui-", delete=False) as f:
            temp = f.name
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        Path(temp).replace(path)
        # Persist the generation before replacing the pointer, and the pointer
        # before removing older generations (where directory fsync is supported).
        if hasattr(os, "O_DIRECTORY"):
            directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    finally:
        if temp is not None:
            try:
                Path(temp).unlink()
            except OSError:
                pass


def _cleanup(root: Path, image: WallpaperImage | None) -> None:
    keep = f"{image.revision}.webp" if image else None
    # Under the shared lock, only our own obsolete generations/staging files.
    try:
        for path in root.iterdir():
            if (path.name != keep and _IMAGE_FILE.fullmatch(path.name)) or path.name.startswith(".ui-"):
                try:
                    path.unlink()
                except OSError:
                    pass
    except OSError:
        pass


def _mutate(
    revision: str | None,
    patch: UiPatch | None = None,
    image_bytes: bytes | None = None,
    *,
    delete: bool = False,
) -> UiState:
    root = _root()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with interprocess_file_lock(root / ".lock"):
        state = _load(root)
        if revision != state.revision:
            raise HTTPException(409, detail="UI preferences revision conflict")
        # Clean previous crashed writes before occupying disk with the next generation.
        _cleanup(root, state.wallpaper.image)
        if patch and patch.prefs is not None:
            values = patch.prefs.model_dump(exclude_unset=True)
            # Legacy clients normalize an unknown preset to a built-in color
            # and omit customAccent. Preserve a saved custom selection; new
            # clients send both fields when intentionally changing the preset.
            if state.prefs.accentPreset == "custom" and "customAccent" not in values:
                values.pop("accentPreset", None)
            if "controlRadius" in values and "radius" not in values:
                px = values["controlRadius"]
                values["radius"] = "tight" if px <= 8 else "round" if px >= 16 else "default"
            elif "radius" in values and "controlRadius" not in values:
                values["controlRadius"] = {"tight": 6, "default": 10, "round": 16}[values["radius"]]
            font_mode = values.get("fontMode", state.prefs.fontMode)
            font_family = values.get("customFontFamily", state.prefs.customFontFamily)
            if font_mode == "custom" and not font_family:
                raise HTTPException(422, detail="Custom font family is required")
            state.prefs = state.prefs.model_copy(update=values)
        if patch and patch.wallpaper is not None:
            values = patch.wallpaper.model_dump(exclude_unset=True)
            if "preset" in values:
                values["image"] = None
            state.wallpaper = state.wallpaper.model_copy(update=values)
        if image_bytes is not None:
            image = WallpaperImage(revision=uuid4().hex, size=len(image_bytes))
            _write(root / f"{image.revision}.webp", image_bytes)
            state.wallpaper.image = image
            state.wallpaper.preset = "none"
        if delete:
            state.wallpaper.image = None
        state.initialized = True
        state.revision = uuid4().hex
        # Image generation is complete before the single atomic config pointer swap.
        # Failure leaves the prior revision and image intact.
        _write(root / "prefs.json", state.model_dump_json().encode())
        _cleanup(root, state.wallpaper.image)
        return state


def _normalize_image(data: bytes) -> bytes:
    if not data or len(data) > _MAX_BYTES:
        raise HTTPException(413, detail="Wallpaper size exceeds limit")
    try:
        with Image.open(io.BytesIO(data), formats=_FORMATS) as original:
            if original.width <= 0 or original.height <= 0 or original.width * original.height > _MAX_PIXELS:
                raise HTTPException(413, detail="Wallpaper pixel count exceeds limit")
            original.seek(0)
            # Explicit static first frame; EXIF orientation is applied, metadata is not retained.
            image = ImageOps.exif_transpose(original).convert("RGBA")
            output = io.BytesIO()
            image.save(output, format="WEBP", quality=88, method=4)
        normalized = output.getvalue()
        if not normalized or len(normalized) > _MAX_BYTES:
            raise HTTPException(413, detail="Normalized wallpaper exceeds limit")
        return normalized
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise HTTPException(413, detail="Wallpaper pixel count exceeds limit") from exc
    except (OSError, ValueError, SyntaxError) as exc:
        raise HTTPException(422, detail="Unsupported or invalid wallpaper") from exc


def _read_image(revision: str) -> bytes:
    root = _root()
    if not root.is_dir():
        raise HTTPException(404, detail="Wallpaper not found")
    with interprocess_file_lock(root / ".lock"):
        state = _load(root)
        image = state.wallpaper.image
        if image is None or image.revision != revision:
            raise HTTPException(404, detail="Wallpaper not found")
        path = root / f"{image.revision}.webp"
        if path.is_symlink() or not path.is_file():
            raise OSError("invalid wallpaper file")
        with path.open("rb") as source:
            data = source.read(_MAX_BYTES + 1)
        if len(data) != image.size:
            raise OSError("invalid wallpaper size")
        return data


async def _bounded_form(request: Request) -> tuple[str | None, bytes]:
    consumed = 0

    async def stream():
        nonlocal consumed
        async for chunk in request.stream():
            consumed += len(chunk)
            if consumed > _MAX_BODY:
                raise MultiPartException("Wallpaper request exceeds limit")
            yield chunk

    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "multipart/form-data":
        raise HTTPException(415, detail="Multipart wallpaper required")
    content_length = request.headers.get("content-length")
    if content_length and content_length.isdecimal() and int(content_length) > _MAX_BODY:
        raise HTTPException(413, detail="Wallpaper request exceeds limit")
    try:
        form = await MultiPartParser(request.headers, stream(), max_files=1, max_fields=1, max_part_size=128).parse()
    except MultiPartException as exc:
        status = 413 if consumed > _MAX_BODY else 422
        raise HTTPException(status, detail="Invalid wallpaper multipart request") from exc
    try:
        file = form.get("file")
        revision = form.get("revision")
        if not isinstance(file, UploadFile) or not isinstance(revision, str):
            raise HTTPException(422, detail="Wallpaper file and revision required")
        if revision and not re.fullmatch(_REVISION, revision):
            raise HTTPException(422, detail="Invalid revision")
        data = await file.read(_MAX_BYTES + 1)
        if len(data) > _MAX_BYTES:
            raise HTTPException(413, detail="Wallpaper size exceeds limit")
        return revision or None, data
    finally:
        await form.close()


async def _run(fn, *args):
    try:
        return await anyio.to_thread.run_sync(fn, *args)
    except (OSError, ValidationError, ValueError) as exc:
        log_rate_limited(logger, "warning", "console.ui_preferences.storage", "控制台外观偏好存储不可用")
        raise HTTPException(503, detail="UI preferences storage unavailable") from exc


def _response(state: UiState) -> JSONResponse:
    return JSONResponse(UiStateEnvelope(data=state).model_dump(), headers=_HEADERS)


def register_ui_preferences_router(router: APIRouter, *, x: str, check_write_token: Callable[..., None]) -> None:
    base = f"{x}/preferences"
    install = FontInstall()

    @router.get(f"{base}/misans")
    async def misans_status() -> FontInstallState:
        return install.snapshot(pb_webui_data_dir(create=False))

    @router.post(f"{base}/misans")
    async def misans_install(
        body: FontConsent,
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> FontInstallState:
        check_write_token(x_pallas_token=x_pallas_token, token=token)
        return install.start(pb_webui_data_dir(create=True))

    @router.get(f"{base}/ui", response_model=UiStateEnvelope)
    async def ui_preferences_get() -> JSONResponse:
        return _response(await _run(lambda: _load(_root())))

    @router.patch(f"{base}/ui", response_model=UiStateEnvelope)
    async def ui_preferences_patch(
        body: UiPatch,
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(x_pallas_token=x_pallas_token, token=token)
        return _response(await _run(_mutate, body.revision, body))

    @router.post(
        f"{base}/wallpaper",
        response_model=UiStateEnvelope,
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "multipart/form-data": {
                        "schema": {
                            "type": "object",
                            "required": ["file", "revision"],
                            "properties": {
                                "file": {"type": "string", "format": "binary"},
                                "revision": {"type": "string", "description": "Empty for uninitialized preferences"},
                            },
                        }
                    }
                },
            },
        },
    )
    async def wallpaper_upload(
        request: Request,
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(x_pallas_token=x_pallas_token, token=token)
        async with _upload_limiter:
            revision, data = await _bounded_form(request)
            normalized = await _run(_normalize_image, data)
            return _response(await _run(_mutate, revision, None, normalized))

    @router.delete(f"{base}/wallpaper", response_model=UiStateEnvelope)
    async def wallpaper_delete(
        body: UiRevision,
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_write_token(x_pallas_token=x_pallas_token, token=token)
        return _response(await _run(lambda: _mutate(body.revision, delete=True)))

    @router.get(
        f"{base}/wallpaper/image",
        response_class=Response,
        responses={200: {"content": {"image/webp": {"schema": {"type": "string", "format": "binary"}}}}},
    )
    async def wallpaper_image(revision: Revision) -> Response:
        return Response(await _run(_read_image, revision), media_type="image/webp", headers=_HEADERS)

"""Read-only administration of existing sticker labels and locally cached previews."""

from __future__ import annotations

import asyncio
import io
import re
from typing import TYPE_CHECKING

from PIL import Image, UnidentifiedImageError

from pallas.product.llm.sticker_label_jobs import STICKER_LABEL_MIN_CONFIDENCE, STICKER_LABEL_PROMPT_VERSION
from pallas.product.llm.sticker_labels import content_hash_for_bytes, needs_relabel

if TYPE_CHECKING:
    from pathlib import Path

    from pallas.product.llm.sticker_labels import StickerSemanticLabel

_CONTENT_HASH_RE = re.compile(r"[0-9a-f]{64}")
_MAX_PREVIEW_BYTES = 4 * 1024 * 1024
_MAX_PREVIEW_PIXELS = 4_000_000
_PREVIEW_SIDE = 192
_IMAGE_FORMATS = ("PNG", "JPEG", "GIF", "WEBP", "BMP")
_PREVIEW_WORKERS = asyncio.Semaphore(2)


def _cached_preview_path(content_hash: str) -> Path | None:
    from pallas.core.foundation.db.blob_store import image_blob_abs_path

    if not _CONTENT_HASH_RE.fullmatch(content_hash):
        return None
    raw_path = image_blob_abs_path(content_hash)
    try:
        # The configured cache root may be mounted via a symlink; do not follow links below it.
        root = raw_path.parents[1].resolve(strict=True)
        path = root / raw_path.parent.name / raw_path.name
        if path.resolve(strict=True) != path or not path.is_file():
            return None
        if 0 < path.stat().st_size <= _MAX_PREVIEW_BYTES:
            return path
    except (OSError, RuntimeError):
        pass
    return None


def _catalog_item(label: StickerSemanticLabel) -> dict[str, object]:
    return {
        "content_hash": label.content_hash,
        "kind": "sticker" if label.is_sticker else "not_sticker",
        "description": label.caption if label.is_sticker else "",
        "emotions": list(label.emotions) if label.is_sticker else [],
        "actions": list(label.actions) if label.is_sticker else [],
        "tones": list(label.tones) if label.is_sticker else [],
        "usage": list(label.usage) if label.is_sticker else [],
        "avoid": list(label.avoid) if label.is_sticker else [],
        "confidence": label.confidence,
        "updated_at": label.labeled_at,
        "needs_review": label.is_sticker
        and needs_relabel(
            label,
            prompt_version=STICKER_LABEL_PROMPT_VERSION,
            min_confidence=STICKER_LABEL_MIN_CONFIDENCE,
        ),
        "has_preview": label.is_sticker and _cached_preview_path(label.content_hash) is not None,
    }


async def list_sticker_catalog(
    *, status: str = "review", query: str = "", limit: int = 24, offset: int = 0
) -> dict[str, object]:
    from pallas.core.foundation.db import make_sticker_label_repository

    rows = await make_sticker_label_repository().list_labels(
        status=status,
        query=query.strip(),
        limit=limit + 1,
        offset=offset,
        min_confidence=STICKER_LABEL_MIN_CONFIDENCE,
        current_prompt_version=STICKER_LABEL_PROMPT_VERSION,
    )
    return {
        "items": await asyncio.to_thread(lambda: [_catalog_item(row) for row in rows[:limit]]),
        "has_more": len(rows) > limit,
    }


def _render_sticker_preview(content_hash: str) -> bytes | None:
    path = _cached_preview_path(content_hash)
    if path is None:
        return None
    try:
        with path.open("rb") as source:
            content = source.read(_MAX_PREVIEW_BYTES + 1)
        if len(content) > _MAX_PREVIEW_BYTES or content_hash_for_bytes(content) != content_hash:
            return None
        with Image.open(io.BytesIO(content), formats=_IMAGE_FORMATS) as image:
            if image.width * image.height > _MAX_PREVIEW_PIXELS:
                return None
            frame = image.convert("RGBA")
            frame.thumbnail((_PREVIEW_SIDE, _PREVIEW_SIDE))
            # Create a clean raster: no source EXIF, profiles, paths or animation.
            raster = Image.new("RGBA", frame.size)
            raster.paste(frame)
            output = io.BytesIO()
            raster.save(output, format="PNG")
            return output.getvalue()
    except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError):
        return None


async def get_sticker_catalog_preview(content_hash: str) -> bytes | None:
    from pallas.core.foundation.db import make_sticker_label_repository

    if not _CONTENT_HASH_RE.fullmatch(content_hash):
        return None
    label = await make_sticker_label_repository().get(content_hash)
    if label is None or not label.is_sticker:
        return None
    async with _PREVIEW_WORKERS:
        return await asyncio.to_thread(_render_sticker_preview, content_hash)

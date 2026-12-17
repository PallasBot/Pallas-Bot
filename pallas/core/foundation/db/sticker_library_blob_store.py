"""持久表情库图片文件存储：元数据在数据库，二进制落 data/sticker_library/blobs。"""

from __future__ import annotations

import os
import threading
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING

from pallas.core.foundation.paths import DATA_ROOT

if TYPE_CHECKING:
    from collections.abc import Iterator

STICKER_LIBRARY_ROOT_NAME = "sticker_library"
STICKER_LIBRARY_BLOBS_OBJECT = "sticker_library_blobs"


def sticker_library_root() -> Path:
    override = str(os.environ.get("PALLAS_STICKER_LIBRARY_DIR") or "").strip()
    if override:
        return Path(override)
    return DATA_ROOT / STICKER_LIBRARY_ROOT_NAME


def sticker_library_blob_path(content_hash: str) -> Path:
    return sticker_library_root() / "blobs" / content_hash[:2] / f"{content_hash}.img"


def write_sticker_library_blob(content_hash: str, data: bytes) -> int:
    if not content_hash:
        raise ValueError("sticker library blob content_hash is required")
    path = sticker_library_blob_path(content_hash)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file() and path.stat().st_size == len(data):
        return len(data)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_bytes(data)
        tmp.replace(path)
    finally:
        with suppress(OSError):
            tmp.unlink(missing_ok=True)
    return len(data)


def read_sticker_library_blob(content_hash: str) -> bytes | None:
    path = sticker_library_blob_path(content_hash)
    if not path.is_file():
        return None
    return path.read_bytes()


def delete_sticker_library_blob(content_hash: str) -> None:
    with suppress(OSError):
        sticker_library_blob_path(content_hash).unlink(missing_ok=True)


def iter_sticker_library_blob_files() -> Iterator[tuple[str, int]]:
    root = sticker_library_root() / "blobs"
    if not root.is_dir():
        return
    for sub in root.iterdir():
        if not sub.is_dir() or len(sub.name) != 2:
            continue
        for path in sub.iterdir():
            if path.is_file() and path.name.endswith(".img"):
                yield path.name[: -len(".img")], path.stat().st_size

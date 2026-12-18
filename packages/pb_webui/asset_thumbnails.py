"""有界插件视觉资源缩略图缓存；所有磁盘与解码操作在工作线程执行。"""

from __future__ import annotations

import hashlib
import io
import re
import shutil
import stat
import tempfile
import threading
from pathlib import Path
from typing import TYPE_CHECKING

import anyio
from fastapi.responses import Response
from PIL import Image, ImageOps

from pallas.core.foundation.fs_lock import try_interprocess_file_lock

if TYPE_CHECKING:
    from fastapi import Request

# 仅列表和紧凑卡片使用固定两档，避免任意尺寸导致缓存膨胀。
_SIZES = {"128": 128, "384": 384}
_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}
_FORMATS = {"PNG", "JPEG", "WEBP"}
_MAX_SOURCE_BYTES = 16 * 1024 * 1024
_MAX_SOURCE_PIXELS = 16_000_000
_MAX_SOURCE_EDGE = 8192
_MAX_THUMB_BYTES = 1024 * 1024
_MAX_CACHE_BYTES = 48 * 1024 * 1024
_MAX_CACHE_ENTRIES = 256
_CACHE_NAME = re.compile(r"[0-9a-f]{64}\.png\Z")
_TEMP_NAME = re.compile(r"thumb-[a-zA-Z0-9_]+\.tmp\Z")
_MIN_FREE_DISK_BYTES = 8 * 1024 * 1024
_PNG_HEADER = b"\x89PNG\r\n\x1a\n"


def requested_thumbnail_size(request: Request) -> int | None:
    sizes = request.query_params.getlist("pb_thumb")
    return _SIZES.get(sizes[0]) if len(sizes) == 1 else None


def _source_identity(source: Path) -> tuple[int, int, int, int] | None:
    try:
        result = source.stat()
    except OSError:
        return None
    if not stat.S_ISREG(result.st_mode) or not 0 < result.st_size <= _MAX_SOURCE_BYTES:
        return None
    return result.st_dev, result.st_ino, result.st_mtime_ns, result.st_size


def _render(source: Path, size: int) -> bytes | None:
    try:
        with Image.open(source, formats=tuple(_FORMATS)) as image:
            width, height = image.size
            if (
                not width
                or not height
                or max(width, height) > _MAX_SOURCE_EDGE
                or width * height > _MAX_SOURCE_PIXELS
                or getattr(image, "is_animated", False)
            ):
                return None
            # EXIF 方向先校正，保留透明度，去掉原图元数据，不放大小图。
            with ImageOps.exif_transpose(image) as oriented, oriented.convert("RGBA") as rgba:
                rgba.thumbnail((size, size), Image.Resampling.LANCZOS)
                rgba.info.clear()
                with io.BytesIO() as buffer:
                    rgba.save(buffer, format="PNG")
                    payload = buffer.getvalue()
                    return payload if len(payload) <= _MAX_THUMB_BYTES else None
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return None


class AssetThumbnailCache:
    """缓存目录不挂载到 Web；写盘失败时直接返回已生成的小图。"""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.limiter = anyio.CapacityLimiter(2)
        self._disk_lock = threading.Lock()

    def _read(self, target: Path) -> bytes | None:
        try:
            if self.directory.is_symlink():
                return None
            info = target.lstat()
            if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= _MAX_THUMB_BYTES:
                return None
            with target.open("rb") as stream:
                payload = stream.read(_MAX_THUMB_BYTES + 1)
            if (
                payload.startswith(_PNG_HEADER)
                and payload.endswith(b"\x00\x00\x00\x00IEND\xaeB`\x82")
                and len(payload) <= _MAX_THUMB_BYTES
            ):
                return payload
        except OSError:
            pass
        return None

    def _save(self, target: Path, payload: bytes) -> None:
        """先淘汰旧缓存才写新文件；跨进程抢不到锁时直接以内存响应。"""
        with self._disk_lock:
            try:
                self.directory.mkdir(parents=True, exist_ok=True)
                if self.directory.is_symlink():
                    return
                with try_interprocess_file_lock(self.directory / ".cache.lock") as acquired:
                    if acquired:
                        self._save_locked(target, payload)
            except OSError:
                # 存储不足、只读挂载或并发清理不影响当前图片响应。
                pass

    def _save_locked(self, target: Path, payload: bytes) -> None:
        if self._read(target) is not None:
            return
        entries = []
        for path in self.directory.iterdir():
            if _TEMP_NAME.fullmatch(path.name):
                # 持跨进程锁时仅可能为写入者异常退出留下的临时文件。
                if stat.S_ISREG(path.lstat().st_mode):
                    path.unlink()
                continue
            if not _CACHE_NAME.fullmatch(path.name):
                continue
            info = path.lstat()
            if stat.S_ISREG(info.st_mode):
                entries.append((info.st_mtime_ns, info.st_size, path))
        entries.sort()
        count = len(entries)
        total = sum(entry[1] for entry in entries)
        for _, length, path in entries:
            if count + 1 <= _MAX_CACHE_ENTRIES and total + len(payload) <= _MAX_CACHE_BYTES:
                break
            path.unlink()
            count -= 1
            total -= length
        if (
            count + 1 > _MAX_CACHE_ENTRIES
            or total + len(payload) > _MAX_CACHE_BYTES
            or shutil.disk_usage(self.directory).free < _MIN_FREE_DISK_BYTES + len(payload)
        ):
            return

        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=self.directory, prefix="thumb-", suffix=".tmp", delete=False
            ) as handle:
                temporary = Path(handle.name)
                handle.write(payload)
            temporary.replace(target)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def get(self, source: Path, size: int) -> tuple[bytes, str] | None:
        if size not in _SIZES.values() or source.suffix.lower() not in _SUFFIXES:
            return None
        identity = _source_identity(source)
        if identity is None:
            return None
        key = hashlib.sha256(f"png-v1:{source}:{identity}:{size}".encode()).hexdigest()
        target = self.directory / f"{key}.png"
        with self._disk_lock:
            payload = self._read(target)
        if payload is None:
            payload = _render(source, size)
            if payload is None or _source_identity(source) != identity:
                return None
            self._save(target, payload)
        if _source_identity(source) != identity:
            return None
        return payload, key

    async def response(self, request: Request, source: Path, size: int) -> Response | None:
        result = await anyio.to_thread.run_sync(self.get, source, size, limiter=self.limiter)
        if result is None:
            return None
        payload, key = result
        etag = f'"{key}"'
        headers = {"ETag": etag, "Cache-Control": "public, no-cache"}
        tags = request.headers.get("if-none-match", "")
        if tags.strip() == "*" or etag in {tag.strip().removeprefix("W/") for tag in tags.split(",")}:
            return Response(status_code=304, headers=headers)
        if request.method == "HEAD":
            headers["Content-Length"] = str(len(payload))
            payload = b""
        return Response(payload, media_type="image/png", headers=headers)

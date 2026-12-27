"""控制台使用的小米原版 MiSans 可变字体。"""

import asyncio
import io
import re
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from zipfile import ZipFile

import httpx
from nonebot import logger
from pydantic import BaseModel

from pallas.core.shared.utils.stream_download import (
    DEFAULT_STREAM_DOWNLOAD_TIMEOUT,
    StreamDownloadProgress,
    sync_stream_download_to_file,
)
from pallas.core.shared.utils.update_network import update_httpx_options
from pallas.core.shared.utils.update_preflight import require_space, verify_digest

OFFICIAL = "https://hyperos.mi.com/font-download"
FONT_SHA = "0ddef90648998900175cfdca9a6f087a2544c182f130b0ad4f7e94a03a115e79"
LICENSE_SHA = "4a93a27cd2bd81b3b5ecfd0a853144a876fa26938a93a68443c67d74172fcb86"
FONT_NAME = f"MiSans-VF-{FONT_SHA[:12]}.ttf"
FONT_MEMBER = "MiSans/可变字体/MiSansVF.ttf"
MAX_FONT_BYTES = 24 * 1024 * 1024
MAX_ARCHIVE_BYTES = 256 * 1024 * 1024
ZIP_TAIL_BYTES = 128 * 1024
MAX_TRANSFER_BYTES = MAX_FONT_BYTES + 2 * 1024 * 1024
DOWNLOAD_BYTES_ESTIMATE = 15_000_000


class OfficialFontZip(io.RawIOBase):
    """小米 ZIP 的有界只读 Range 视图；拒绝忽略 Range 的整包响应。"""

    def __init__(self, client: httpx.Client, on_progress: Callable[[StreamDownloadProgress], None] | None) -> None:
        super().__init__()
        self.client = client
        self.on_progress = on_progress
        self.position = 0
        self.size = 0
        self.etag = ""
        self.received = 0
        self.next_progress = 1024 * 1024
        self.tail = self.fetch(f"bytes=-{ZIP_TAIL_BYTES}", ZIP_TAIL_BYTES)

    def fetch(self, byte_range: str, limit: int, *, start: int | None = None) -> bytes:
        if limit > MAX_TRANSFER_BYTES - self.received:
            raise ValueError("MiSans 分段下载超过大小限制")
        headers = {"Range": byte_range, "Accept-Encoding": "identity"}
        if self.etag:
            headers["If-Range"] = self.etag
        with self.client.stream("GET", f"{OFFICIAL}/MiSans.zip", headers=headers) as response:
            if response.status_code != 206:
                raise ValueError("小米官方下载源不支持字体分段下载")
            match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("content-range", ""))
            if not match or response.headers.get("content-encoding", "identity") != "identity":
                raise ValueError("MiSans 分段响应无效")
            first, last, total = map(int, match.groups())
            etag = response.headers.get("etag", "")
            expected_first = max(0, total - limit) if start is None else start
            expected_last = total - 1 if start is None else start + limit - 1
            if (
                not 0 < total <= MAX_ARCHIVE_BYTES
                or first != expected_first
                or last != expected_last
                or not 0 <= first <= last < total
                or (self.size and total != self.size)
                or (self.etag and etag != self.etag)
            ):
                raise ValueError("MiSans 分段响应与请求不一致")
            self.size = total
            self.etag = etag if etag and not etag.startswith("W/") else ""
            length = last - first + 1
            body = bytearray()
            for chunk in response.iter_bytes(chunk_size=256 * 1024):
                if len(body) + len(chunk) > length:
                    raise ValueError("MiSans 分段响应超过预期长度")
                body.extend(chunk)
                self.received += len(chunk)
                if self.on_progress and self.received >= self.next_progress:
                    self.on_progress({"event": "unknown_step", "received": self.received})
                    self.next_progress = self.received + 1024 * 1024
            if len(body) != length:
                raise ValueError("MiSans 分段响应不完整")
            return bytes(body)

    def seekable(self) -> bool:
        return True

    def readable(self) -> bool:
        return True

    def tell(self) -> int:
        return self.position

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        position = offset + (self.position if whence == io.SEEK_CUR else self.size if whence == io.SEEK_END else 0)
        if position < 0:
            raise OSError("无效的 ZIP 偏移")
        self.position = position
        return position

    def read(self, size: int = -1) -> bytes:
        start = self.position
        remaining = max(0, self.size - start)
        length = remaining if size < 0 else min(size, remaining)
        if not length:
            return b""
        tail_start = self.size - len(self.tail)
        if start >= tail_start:
            data = self.tail[start - tail_start : start - tail_start + length]
        else:
            data = self.fetch(f"bytes={start}-{start + length - 1}", length, start=start)
        self.position += len(data)
        return data


def download_misans_face(face: Path, on_progress: Callable[[StreamDownloadProgress], None] | None) -> None:
    with (
        httpx.Client(
            **update_httpx_options(), follow_redirects=False, timeout=DEFAULT_STREAM_DOWNLOAD_TIMEOUT
        ) as client,
        OfficialFontZip(client, on_progress) as remote,
        ZipFile(remote, metadata_encoding="utf-8") as bundle,
    ):
        info = bundle.getinfo(FONT_MEMBER)
        if not 0 < info.file_size <= MAX_FONT_BYTES or not 0 < info.compress_size <= MAX_FONT_BYTES:
            raise ValueError("MiSans 字体超过大小限制")
        require_space(face.parent, info.file_size)
        face.write_bytes(bundle.read(info))
        if on_progress:
            on_progress({"event": "complete", "received": remote.received, "total": remote.received})


def available(data_dir: Path) -> bool:
    directory = data_dir / "fonts/misans"
    return (directory / FONT_NAME).is_file() and (directory / "LICENSE.pdf").is_file()


def ensure_misans(data_dir: Path, on_progress: Callable[[StreamDownloadProgress], None] | None = None) -> None:
    directory = data_dir / "fonts/misans"
    font = directory / FONT_NAME
    license_pdf = directory / "LICENSE.pdf"
    if available(data_dir):
        return
    directory.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=directory) as temp:
        terms = Path(temp) / license_pdf.name
        face = Path(temp) / FONT_NAME
        sync_stream_download_to_file(
            f"{OFFICIAL}/MiSans字体知识产权许可协议.pdf",
            terms,
            max_bytes=1024 * 1024,
            update_network=True,
            follow_redirects=False,
        )
        verify_digest(terms, f"sha256:{LICENSE_SHA}")
        download_misans_face(face, on_progress)
        verify_digest(face, f"sha256:{FONT_SHA}")
        terms.replace(license_pdf)
        face.replace(font)


class FontInstallState(BaseModel):
    status: Literal["idle", "running", "failed", "ready"]
    percent: int | None = None
    received: int = 0
    download_bytes_estimate: int = DOWNLOAD_BYTES_ESTIMATE


class FontInstall:
    def __init__(self) -> None:
        self.task: asyncio.Task[None] | None = None
        self.state = FontInstallState(status="idle")

    def snapshot(self, directory: Path) -> FontInstallState:
        if available(directory):
            return FontInstallState(status="ready")
        return self.state

    def start(self, directory: Path) -> FontInstallState:
        if available(directory) or (self.task and not self.task.done()):
            return self.snapshot(directory)
        self.state = FontInstallState(status="running")
        self.task = asyncio.create_task(self.run(directory))
        return self.state

    def progress(self, event: StreamDownloadProgress) -> None:
        self.state = FontInstallState(
            status="running", percent=event.get("milestone_percent"), received=event["received"]
        )

    async def run(self, directory: Path) -> None:
        try:
            await asyncio.to_thread(ensure_misans, directory, self.progress)
        except Exception as exc:
            logger.warning("控制台 MiSans 安装失败，原因 [{}]", exc)
            self.state = FontInstallState(status="failed")
        else:
            self.state = FontInstallState(status="idle")

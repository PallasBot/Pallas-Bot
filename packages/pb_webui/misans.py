"""控制台使用的小米原版 MiSans 可变字体。"""

import asyncio
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from zipfile import ZipFile

from nonebot import logger
from pydantic import BaseModel

from pallas.core.shared.utils.stream_download import StreamDownloadProgress, sync_stream_download_to_file
from pallas.core.shared.utils.update_preflight import verify_digest

OFFICIAL = "https://hyperos.mi.com/font-download"
FONT_SHA = "0ddef90648998900175cfdca9a6f087a2544c182f130b0ad4f7e94a03a115e79"
LICENSE_SHA = "4a93a27cd2bd81b3b5ecfd0a853144a876fa26938a93a68443c67d74172fcb86"
FONT_NAME = f"MiSans-VF-{FONT_SHA[:12]}.ttf"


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
        archive = Path(temp) / "MiSans.zip"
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
        sync_stream_download_to_file(
            f"{OFFICIAL}/MiSans.zip",
            archive,
            max_bytes=256 * 1024 * 1024,
            update_network=True,
            follow_redirects=False,
            on_progress=on_progress,
            progress_percent_step=5,
        )
        with ZipFile(archive, metadata_encoding="utf-8") as bundle:
            info = bundle.getinfo("MiSans/可变字体/MiSansVF.ttf")
            if info.file_size > 24 * 1024 * 1024:
                raise ValueError("MiSans 字体超过大小限制")
            face.write_bytes(bundle.read(info))
        verify_digest(face, f"sha256:{FONT_SHA}")
        terms.replace(license_pdf)
        face.replace(font)


class FontInstallState(BaseModel):
    status: Literal["idle", "running", "failed", "ready"]
    percent: int | None = None
    received: int = 0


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

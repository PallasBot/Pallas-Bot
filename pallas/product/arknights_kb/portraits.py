"""画画立绘只维护版本索引，首次使用各角色时下载。"""

import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from PIL import Image

from pallas.core.foundation.fs_lock import atomic_write_text, interprocess_file_lock
from pallas.core.foundation.paths import DATA_ROOT
from pallas.core.platform.data_packs import read_state
from pallas.core.shared.utils.stream_download import sync_stream_download_to_file

from . import endfield

ROOT = DATA_ROOT / "pallas_data_packs/portraits"
INDEX = ROOT / "index.json"
REPO = "yuanyan3060/ArknightsGameResource"


def update() -> str:
    with TemporaryDirectory() as tmp:
        dest = Path(tmp) / "commit.json"
        sync_stream_download_to_file(
            f"https://api.github.com/repos/{REPO}/commits/main", dest, max_bytes=8 << 20, update_network=True
        )
        sha = read_state(dest)["sha"]
        version = endfield.fetch(Path(tmp), "manifest.json")["latest"]
        if not re.fullmatch("[a-f0-9]{40}", sha) or not re.fullmatch(r"[\d.@-]+", version):
            raise ValueError("立绘版本无效")
        atomic_write_text(INDEX, json.dumps({"arknights": sha, "endfield": version}))
        return f"{sha[:8]} / {version}"


def reference(cid: str) -> bytes | None:
    if not re.fullmatch(r"(?:char|chr)_[0-9]+_[A-Za-z0-9_]+", cid):
        return None
    game = "arknights" if cid.startswith("char_") else "endfield"
    path = ROOT / f"{cid}.png"
    cfg = read_state(ROOT.parent / "config.json").get("draw_portraits", {})
    if not cfg.get("enabled"):
        return path.read_bytes() if path.is_file() else None
    ROOT.mkdir(parents=True, exist_ok=True)
    with interprocess_file_lock(ROOT / f"{cid}.lock"):
        version = read_state(INDEX).get(game, "main")
        marker = ROOT / f"{cid}.json"
        if path.is_file() and read_state(marker).get("version") == version:
            return path.read_bytes()
        if game == "arknights":
            url = f"https://raw.githubusercontent.com/{REPO}/{version}/skin/{cid}_1b.png"
        else:
            url = (
                endfield.BASE
                + f"public/images/assets/beyond/dynamicassets/gameplay/ui/sprites/characterportrait/{cid}.png"
            )
        try:
            with TemporaryDirectory(dir=ROOT) as tmp:
                dest = Path(tmp) / "image.png"
                sync_stream_download_to_file(
                    url, dest, max_bytes=15 << 20, timeout=httpx.Timeout(12), update_network=True
                )
                with Image.open(dest, formats=["PNG"]) as image:
                    if image.width * image.height > 32_000_000:
                        raise ValueError("立绘尺寸过大")
                    image.verify()
                dest.replace(path)
                atomic_write_text(marker, json.dumps({"version": version}))
        except (OSError, ValueError, httpx.HTTPError, SyntaxError):
            if not path.is_file():
                return None
        return path.read_bytes()

"""终末地角色目录，按上游同一版本配对中文文本和角色表。"""

import hashlib
import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory

from pallas.core.foundation.fs_lock import atomic_write_text
from pallas.core.foundation.paths import DATA_ROOT
from pallas.core.platform.data_packs import read_state
from pallas.core.shared.utils.stream_download import sync_stream_download_to_file

CATALOG = DATA_ROOT / "pallas_data_packs/endfield/characters.json"
BASE = "https://data.akedata.wiki/"


def fetch(directory: Path, path: str, meta: dict | None = None) -> dict:
    dest = directory / path.split("/")[-1]
    sync_stream_download_to_file(BASE + path, dest, max_bytes=64 << 20, update_network=True)
    data = dest.read_bytes()
    if meta is not None and (
        len(data) != meta["size"] or hashlib.md5(data, usedforsecurity=False).hexdigest() != meta["md5"]
    ):
        raise ValueError("终末地数据校验失败")
    return json.loads(data)


def characters(tables: dict, texts: dict) -> list[dict]:
    rows = []
    for cid, row in tables.items():
        if not re.fullmatch(r"chr_\d+_\w+", cid):
            continue
        name = row["name"].get("text") or texts.get(str(row["name"]["id"]))
        if name:
            rows.append({
                "id": cid,
                "name": name,
                "game": "endfield",
                "profession": row.get("profession"),
                "weapon": row.get("weaponType"),
                "element": row.get("charTypeId"),
            })
    if not rows:
        raise ValueError("终末地角色表为空")
    return rows


def update() -> str:
    with TemporaryDirectory() as tmp:
        folder = Path(tmp)
        version = fetch(folder, "manifest.json")["latest"]
        local = read_state(CATALOG)
        if local.get("version") == version and local.get("characters"):
            return version
        info = fetch(folder, "asset-sync-index.json")["tableCfgData"]["versions"][version]
        root = info["root"]
        if not re.fullmatch(r"public/\d+(?:\.\d+)*/[\d-]+/TableCfg", root):
            raise ValueError("终末地版本路径无效")
        tables, texts = [
            fetch(folder, f"{root}/{name}", info["files"][name])
            for name in ("CharacterTable.json", "I18nTextTable_CN.json")
        ]
        payload = {"version": version, "characters": characters(tables, texts)}
        atomic_write_text(CATALOG, json.dumps(payload, ensure_ascii=False))
        return version

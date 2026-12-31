"""供插件读取已安装的角色目录与按需立绘。"""

from functools import lru_cache
from pathlib import Path

from pallas.core.domain.arknights.packs import active_dir
from pallas.core.platform.data_packs import read_state
from pallas.product.arknights_kb.endfield import CATALOG
from pallas.product.arknights_kb.portraits import reference as character_reference

__all__ = ["character_catalog", "character_reference"]


@lru_cache(maxsize=4)
def catalog_rows(path: Path, mtime: int) -> tuple[dict, ...]:
    payload = read_state(path)
    if path == CATALOG:
        return tuple(payload["characters"])
    return tuple(
        {
            "id": row["id"],
            "name": row["name"],
            "game": "arknights",
            "nation": row.get("nation_cn"),
            "profession": row.get("profession_cn"),
        }
        for row in payload["operators"]
    )


def character_catalog() -> tuple[dict, ...]:
    result = []
    for path in (active_dir() / "operators.json", CATALOG):
        try:
            result.extend(catalog_rows(path, path.stat().st_mtime_ns))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return tuple(result)

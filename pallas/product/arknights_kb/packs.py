"""Bot 数据包注册表，独立 MCP 进程只读已发布的快照。"""

import sys
from pathlib import Path

from pallas.core.foundation.paths import DATA_ROOT
from pallas.core.platform.data_packs import Manager, Pack, read_state

from . import endfield, portraits, prts_runtime
from .config import get_arknights_kb_config

ROOT = DATA_ROOT / "pallas_data_packs"


def size(folder: Path) -> int:
    return sum(p.stat().st_size for p in folder.rglob("*") if p.is_file() and not p.is_symlink())


def operators_status() -> tuple[bool, int, str]:
    from pallas.core.domain.arknights.packs import active_dir

    folder = active_dir()
    paths = [folder / file for file in ("operators.json", "operators_6star.json", "enemies_handbook.json")]
    return all(path.is_file() for path in paths), sum(path.stat().st_size for path in paths if path.is_file()), ""


def operators() -> str:
    from pallas.core.domain.arknights.packs import update_operators

    version = update_operators()
    if "pallas_plugin_duel" in sys.modules or "duel" in sys.modules:
        from pallas.core.plugin_coord.duel import reload_operators_cache

        reload_operators_cache()
    return version


def avatars() -> str:
    from pallas.core.domain.arknights.packs import update_avatars

    return update_avatars()


def corpus_status() -> tuple[bool, int, str]:
    state = prts_runtime.corpus_status()
    return state["installed"], size(prts_runtime.CORPUS_DIR), state["release_id"]


def endfield_status() -> tuple[bool, int, str]:
    catalog = read_state(endfield.CATALOG)
    return bool(catalog.get("characters")), size(endfield.CATALOG.parent), catalog.get("version", "")


def avatar_status() -> tuple[bool, int, str]:
    from pallas.core.domain.arknights.duel_sync import AVATARS_DIR

    total = size(ROOT / "avatars") + size(AVATARS_DIR)
    return bool(total), total, ""


def kb_auto() -> bool:
    cfg = get_arknights_kb_config()
    return cfg.arknights_kb_enabled and cfg.arknights_kb_auto_sync


def corpus_enabled() -> bool:
    return (
        get_arknights_kb_config().prts_corpus_enabled and (prts_runtime.CORPUS_DIR / "releases/current.json").is_file()
    )


manager = Manager(
    ROOT,
    [
        Pack(
            "arknights_operators",
            "明日方舟干员、六星与敌人",
            "ArknightsGameData · 知识库、MCP、决斗、画画",
            operators,
            operators_status,
            True,
            kb_auto,
        ),
        Pack(
            "prts",
            "PRTS 语料",
            "PRTS · 按知识库配置同步，含可选终末地语料",
            lambda: prts_runtime.update_corpus()["release_id"],
            corpus_status,
            corpus_enabled,
            kb_auto,
        ),
        Pack("duel_avatars", "决斗头像", "ArknightsGameResource · 补齐缺失的六星头像", avatars, avatar_status, False),
        Pack("endfield", "终末地角色目录", "AKEDatabase · 画画", endfield.update, endfield_status, False),
        Pack(
            "draw_portraits",
            "画画立绘索引",
            "ArknightsGameResource、AKEDatabase · 启用后按角色下载立绘",
            portraits.update,
            lambda: (portraits.INDEX.is_file(), size(portraits.ROOT), ""),
            False,
        ),
    ],
)

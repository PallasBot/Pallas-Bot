"""控制台显式准备方舟资料。"""

import asyncio

from nonebot import logger

from .config import get_arknights_kb_config
from .prts_corpus import parse_pack_ids
from .prts_runtime import corpus_store, update_corpus
from .readiness import kb_status_snapshot
from .sync_runtime import sync_kb_data_async

task: asyncio.Task[None] | None = None
stage = "idle"


def status() -> dict:
    cfg = get_arknights_kb_config()
    kb = kb_status_snapshot()
    packs = []
    corpus_ready = True
    if cfg.arknights_kb_enabled and cfg.prts_corpus_enabled:
        selected = parse_pack_ids(cfg.prts_corpus_packs, include_endfield=cfg.prts_corpus_include_endfield)
        packs = corpus_store().status(pack_ids=selected, require_search_index=True)["packs"]
        corpus_ready = bool(selected) and len(packs) == len(selected)
    return {
        "enabled": cfg.arknights_kb_enabled,
        "ready": cfg.arknights_kb_enabled and kb["ready"] and corpus_ready,
        "stage": stage,
        "operators": kb.get("operators_count", 0),
        "enemies": kb.get("enemies_count", 0),
        "packs": len(packs),
        "documents": sum(pack["documents"] for pack in packs),
    }


async def run() -> None:
    global stage
    try:
        await sync_kb_data_async()
        cfg = get_arknights_kb_config()
        if cfg.arknights_kb_enabled and cfg.prts_corpus_enabled:
            stage = "corpus"
            await asyncio.to_thread(update_corpus)
        stage = "checking"
        ready = (await asyncio.to_thread(status))["ready"]
        stage = "idle" if ready else "failed"
    except Exception as exc:
        logger.warning("方舟知识库准备失败：{}", exc)
        stage = "failed"


def schedule() -> asyncio.Task[None] | None:
    global task, stage
    if not get_arknights_kb_config().arknights_kb_enabled:
        return None
    if task is None or task.done():
        loop = asyncio.get_running_loop()
        stage = "structured"
        task = loop.create_task(run(), name="arknights_prepare")
    return task

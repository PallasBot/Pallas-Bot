"""记忆条目 embedding 回填：模型切换或历史缺失时补写真实向量。"""

from __future__ import annotations

import asyncio
from typing import Any

from sqlalchemy import func, or_, select

from pallas.product.llm.config import LlmConfig, get_llm_config
from pallas.product.llm.knowledge.embedding_client import (
    fetch_embeddings_sync,
    resolved_embedding_model_name,
)
from pallas.product.llm.knowledge.vector_backend import vector_retrieve_mode
from pallas.product.llm.memory.embedding_cache import (
    MemoryEmbeddingSnapshot,
    write_memory_embedding_mongo,
    write_memory_embedding_sql,
)
from pallas.product.llm.memory.retrieve import memory_embedding_text
from pallas.product.llm.session_backend import llm_product_storage_ready
from pallas.product.llm.session_models import normalize_group_scope

_BACKFILL_TIMEOUT_SEC = 30.0


def _use_mongodb_backend() -> bool:
    from pallas.core.foundation.db.runtime import require_supported_db_backend

    return require_supported_db_backend() == "mongodb"


def _use_sqlalchemy_backend() -> bool:
    from pallas.core.foundation.db.runtime import require_supported_db_backend

    return require_supported_db_backend() in {"postgresql", "sqlite"}


def _embedding_text(keywords: object, content: object) -> str:
    return memory_embedding_text(keywords=str(keywords or ""), content=str(content or "")).strip()


async def _embed_texts(texts: list[str], *, cfg: LlmConfig) -> list[list[float]] | None:
    if not texts:
        return []
    return await asyncio.to_thread(
        fetch_embeddings_sync,
        texts,
        cfg=cfg,
        timeout_sec=_BACKFILL_TIMEOUT_SEC,
        fallback_stub=False,
    )


async def backfill_local_memories() -> None:
    from pallas.product.llm.knowledge.embed_ipc import ready_model
    from pallas.product.llm.knowledge.embedding_provider import resolve_embedding_provider_name

    cfg = get_llm_config()
    if not cfg.llm_memory_rag_enabled or resolve_embedding_provider_name(cfg) != "local":
        return
    if cfg.llm_vector_retrieve == "keyword" or ready_model() != resolved_embedding_model_name(cfg):
        return
    # 首次下载期间的超时会暂时禁用语义检索；模型就绪后再试一次。
    if vector_retrieve_mode(cfg) == "keyword":
        if not await _embed_texts(["ping"], cfg=cfg):
            return
    await backfill_memory_embeddings(cfg=cfg, limit=16, batch_size=8)


async def backfill_memory_embeddings(
    *,
    bot_id: int | None = None,
    group_id: int | None = None,
    limit: int = 128,
    batch_size: int = 24,
    cfg: LlmConfig | None = None,
) -> dict[str, Any]:
    """为缺失或模型不一致的群记忆补写 embedding，按批请求向量服务。"""
    c = cfg or get_llm_config()
    expected_model = resolved_embedding_model_name(c).strip()
    if not llm_product_storage_ready():
        return {"available": False, "model": expected_model, "updated": 0, "remaining": 0, "reason": "记忆存储不可用"}
    if not expected_model or expected_model == "stub" or vector_retrieve_mode(c) == "keyword":
        return {
            "available": False,
            "model": expected_model,
            "updated": 0,
            "remaining": 0,
            "reason": "当前未启用语义检索，无需回填向量",
        }
    limit = max(1, min(int(limit), 500))
    batch_size = max(1, min(int(batch_size), 32))
    if _use_mongodb_backend():
        return await _backfill_mongo(
            bot_id=bot_id,
            group_id=group_id,
            expected_model=expected_model,
            limit=limit,
            batch_size=batch_size,
            cfg=c,
        )
    if _use_sqlalchemy_backend():
        return await _backfill_sql(
            bot_id=bot_id,
            group_id=group_id,
            expected_model=expected_model,
            limit=limit,
            batch_size=batch_size,
            cfg=c,
        )
    return {"available": False, "model": expected_model, "updated": 0, "remaining": 0, "reason": "不支持的存储后端"}


async def count_memory_embeddings_needing_backfill(
    *,
    bot_id: int | None = None,
    group_id: int | None = None,
    expected_model: str | None = None,
    cfg: LlmConfig | None = None,
) -> int:
    c = cfg or get_llm_config()
    model = (expected_model or resolved_embedding_model_name(c)).strip()
    if not llm_product_storage_ready() or not model:
        return 0
    if _use_mongodb_backend():
        from pallas.core.foundation.db.modules import LlmMemoryEntry

        query = _mongo_query(bot_id=bot_id, group_id=group_id, expected_model=model)
        return int(await LlmMemoryEntry.find(query).count())
    if not _use_sqlalchemy_backend():
        return 0
    from pallas.core.foundation.db.repository_pg import LlmMemoryEntryRow
    from pallas.product.llm.sql_session import get_llm_sql_session

    filters = _sql_scope_filters(LlmMemoryEntryRow, bot_id=bot_id, group_id=group_id)
    async with get_llm_sql_session(read_only=True) as session:
        return int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(LlmMemoryEntryRow)
                    .where(*filters, _sql_needs_embedding(LlmMemoryEntryRow, model))
                )
            ).scalar_one()
            or 0
        )


def _sql_scope_filters(row_cls: Any, *, bot_id: int | None, group_id: int | None) -> list[Any]:
    filters: list[Any] = []
    if bot_id is not None and int(bot_id) > 0:
        filters.append(row_cls.bot_id == int(bot_id))
    if group_id is not None:
        filters.append(row_cls.group_id == normalize_group_scope(group_id))
    return filters


def _sql_needs_embedding(row_cls: Any, expected_model: str) -> Any:
    return or_(
        row_cls.embedding_json.is_(None),
        row_cls.embedding_json == "",
        row_cls.embedding_model.is_(None),
        row_cls.embedding_model != expected_model,
    )


def _mongo_query(*, bot_id: int | None, group_id: int | None, expected_model: str) -> dict[str, Any]:
    query: dict[str, Any] = {}
    if bot_id is not None and int(bot_id) > 0:
        query["bot_id"] = int(bot_id)
    if group_id is not None:
        query["group_id"] = normalize_group_scope(group_id)
    query["$or"] = [
        {"embedding_json": None},
        {"embedding_json": ""},
        {"embedding_model": None},
        {"embedding_model": {"$ne": expected_model}},
    ]
    return query


async def _backfill_sql(
    *,
    bot_id: int | None,
    group_id: int | None,
    expected_model: str,
    limit: int,
    batch_size: int,
    cfg: LlmConfig,
) -> dict[str, Any]:
    from pallas.core.foundation.db.repository_pg import LlmMemoryEntryRow
    from pallas.product.llm.sql_session import get_llm_sql_session

    filters = _sql_scope_filters(LlmMemoryEntryRow, bot_id=bot_id, group_id=group_id)
    needs = _sql_needs_embedding(LlmMemoryEntryRow, expected_model)
    async with get_llm_sql_session(read_only=True) as session:
        rows = (
            (
                await session.execute(
                    select(LlmMemoryEntryRow)
                    .where(*filters, needs)
                    .order_by(LlmMemoryEntryRow.updated_at.desc(), LlmMemoryEntryRow.id.desc())
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
    snapshots = {int(row.id): MemoryEmbeddingSnapshot.from_row(row) for row in rows}
    pending_rows = [
        (row_id, text)
        for row_id, snapshot in snapshots.items()
        if (text := _embedding_text(snapshot.keywords, snapshot.content))
    ]
    computed: dict[int, list[float]] = {}
    error = ""
    for start in range(0, len(pending_rows), batch_size):
        chunk = pending_rows[start : start + batch_size]
        vectors = await _embed_texts([text for _row_id, text in chunk], cfg=cfg)
        if vectors is None or len(vectors) != len(chunk):
            error = "向量服务请求失败或超时"
            break
        for (row_id, _text), vector in zip(chunk, vectors, strict=True):
            computed[row_id] = vector
    written = 0
    if computed:
        async with get_llm_sql_session() as session:
            for row_id, vector in computed.items():
                written += await write_memory_embedding_sql(session, row_id, snapshots[row_id], vector, expected_model)
            await session.commit()
    remaining = await count_memory_embeddings_needing_backfill(
        bot_id=bot_id,
        group_id=group_id,
        expected_model=expected_model,
        cfg=cfg,
    )
    return {
        "available": True,
        "model": expected_model,
        "updated": written,
        "scanned": len(pending_rows),
        "remaining": remaining,
        **({"error": error} if error else {}),
    }


async def _backfill_mongo(
    *,
    bot_id: int | None,
    group_id: int | None,
    expected_model: str,
    limit: int,
    batch_size: int,
    cfg: LlmConfig,
) -> dict[str, Any]:
    from beanie import SortDirection

    from pallas.core.foundation.db.modules import LlmMemoryEntry

    query = _mongo_query(bot_id=bot_id, group_id=group_id, expected_model=expected_model)
    rows = (
        await LlmMemoryEntry
        .find(query)
        .sort([("updated_at", SortDirection.DESCENDING), ("entry_id", SortDirection.DESCENDING)])
        .limit(limit)
        .to_list()
    )
    snapshots = {int(row.entry_id): MemoryEmbeddingSnapshot.from_row(row) for row in rows}
    pending_rows = [
        (row_id, text)
        for row_id, snapshot in snapshots.items()
        if (text := _embedding_text(snapshot.keywords, snapshot.content))
    ]
    computed: dict[int, list[float]] = {}
    error = ""
    for start in range(0, len(pending_rows), batch_size):
        chunk = pending_rows[start : start + batch_size]
        vectors = await _embed_texts([text for _row_id, text in chunk], cfg=cfg)
        if vectors is None or len(vectors) != len(chunk):
            error = "向量服务请求失败或超时"
            break
        for (row_id, _text), vector in zip(chunk, vectors, strict=True):
            computed[row_id] = vector
    written = 0
    for row_id, vector in computed.items():
        written += await write_memory_embedding_mongo(row_id, snapshots[row_id], vector, expected_model)
    remaining = int(await LlmMemoryEntry.find(query).count())
    return {
        "available": True,
        "model": expected_model,
        "updated": written,
        "scanned": len(pending_rows),
        "remaining": remaining,
        **({"error": error} if error else {}),
    }

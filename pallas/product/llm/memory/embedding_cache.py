"""Atomically save a vector only if its source text and prior cache still match."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import update

from pallas.core.foundation.db.repository_pg import LlmMemoryEntryRow
from pallas.product.llm.memory.retrieve import dump_embedding_json

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pallas.core.foundation.db.modules import LlmMemoryEntry


@dataclass(frozen=True, slots=True)
class MemoryEmbeddingSnapshot:
    content: str
    keywords: str
    embedding_json: str | None
    embedding_model: str | None

    @classmethod
    def from_row(cls, row: LlmMemoryEntryRow | LlmMemoryEntry) -> MemoryEmbeddingSnapshot:
        return cls(row.content, row.keywords, row.embedding_json, row.embedding_model)


async def write_memory_embedding_sql(
    session: AsyncSession,
    entry_id: int,
    original: MemoryEmbeddingSnapshot,
    vector: list[float],
    model: str,
) -> bool:
    row = LlmMemoryEntryRow
    result = await session.execute(
        update(row)
        .where(
            row.id == entry_id,
            row.content == original.content,
            row.keywords == original.keywords,
            row.embedding_json == original.embedding_json,
            row.embedding_model == original.embedding_model,
        )
        .values(embedding_json=dump_embedding_json(vector), embedding_model=model)
        .returning(row.id)
    )
    return result.scalar_one_or_none() is not None


async def write_memory_embedding_mongo(
    entry_id: int,
    original: MemoryEmbeddingSnapshot,
    vector: list[float],
    model: str,
) -> bool:
    from pallas.core.foundation.db.modules import LlmMemoryEntry

    result = await LlmMemoryEntry.get_pymongo_collection().update_one(
        {
            "entry_id": entry_id,
            "content": original.content,
            # Missing legacy keywords deserialize to the empty string.
            "keywords": original.keywords or {"$in": ["", None]},
            "embedding_json": original.embedding_json,
            "embedding_model": original.embedding_model,
        },
        {"$set": {"embedding_json": dump_embedding_json(vector), "embedding_model": model}},
    )
    return bool(result.modified_count)

from __future__ import annotations

import asyncio
import re
import time
from typing import Any

from beanie import SortDirection
from nonebot import logger
from pymongo.errors import DuplicateKeyError

from pallas.core.foundation.db.modules import LlmMemoryEntry
from pallas.product.llm.config import LlmConfig, get_llm_config
from pallas.product.llm.memory.policy import classify_memory_candidate, normalize_episode_note
from pallas.product.llm.memory.store import (
    canonicalize_memory_content,
    derive_memory_keywords,
    derive_memory_metadata,
    memory_entries_semantically_match,
)
from pallas.product.llm.mongo_id import allocate_mongo_int_id
from pallas.product.llm.session_models import normalize_group_scope
from pallas.product.persona.prompt_guard import sanitize_prompt_block, sanitize_prompt_literal

_MEMORY_ID_INSERT_RETRIES = 8


async def _peek_max_memory_entry_id() -> int:
    rows = await LlmMemoryEntry.find_all().sort([("entry_id", SortDirection.DESCENDING)]).limit(1).to_list()
    if not rows:
        return 0
    return int(rows[0].entry_id or 0)


async def next_memory_entry_id() -> int:
    return await allocate_mongo_int_id("llm_memory_entry", peek_max=_peek_max_memory_entry_id)


async def find_reusable_memory_entry_mongo(
    *,
    bot_id: int,
    group_id: int,
    safe_content: str,
    keywords: str,
    subject_user_id: int | None = None,
) -> LlmMemoryEntry | None:
    exact = await LlmMemoryEntry.find_one({
        "subject_user_id": subject_user_id,
        "bot_id": bot_id,
        "group_id": group_id,
        "content": safe_content,
    })
    if exact is not None:
        return exact
    if subject_user_id is not None:
        return None

    rows = (
        await LlmMemoryEntry
        .find({"bot_id": bot_id, "group_id": group_id, "subject_user_id": None})
        .sort([("updated_at", SortDirection.DESCENDING), ("entry_id", SortDirection.DESCENDING)])
        .limit(32)
        .to_list()
    )
    for row in rows:
        if memory_entries_semantically_match(str(row.content or ""), safe_content):
            return row
        row_keywords = str(row.keywords or "")
        row_content = canonicalize_memory_content(str(row.content or ""))
        if keywords and row_keywords and row_keywords == keywords and row_content:
            return row
    return None


async def trim_group_memory_entries_mongo(
    *,
    bot_id: int,
    group_id: int,
    max_entries: int,
) -> None:
    if max_entries <= 0:
        return
    query = {"bot_id": bot_id, "group_id": group_id}
    count = await LlmMemoryEntry.find(query).count()
    overflow = int(count) - max_entries
    if overflow <= 0:
        return
    stale = (
        await LlmMemoryEntry
        .find(query)
        .sort([("updated_at", SortDirection.ASCENDING), ("entry_id", SortDirection.ASCENDING)])
        .limit(overflow)
        .to_list()
    )
    for row in stale:
        await row.delete()


async def save_memory_entry_mongo(
    bot_id: int,
    group_id: int | None,
    content: str,
    *,
    source: str = "teach",
    subject_user_id: int | None = None,
    importance: float | None = None,
    confidence: float | None = None,
    expires_at: int = 0,
    visibility: str | None = None,
    cfg: LlmConfig | None = None,
) -> bool:
    c = cfg or get_llm_config()
    safe_content = sanitize_prompt_block(content, max_len=c.llm_memory_content_max_len)
    from pallas.product.llm.secret_guard import redact_secrets

    safe_content, _secret_hit = redact_secrets(safe_content)
    normalized_source = (source or "").strip()
    if normalized_source in ("teach", "auto_episode", "auto_episode_summary", ""):
        kind = classify_memory_candidate(safe_content, personal=subject_user_id is not None)
        if normalized_source == "":
            normalized_source = "teach"
        safe_content = normalize_episode_note(safe_content, max_len=c.llm_memory_content_max_len)
        if normalized_source in ("auto_episode", "auto_episode_summary") and not kind:
            return False
    if not safe_content:
        return False
    from pallas.product.message_scrub.vulgar_lexicon import memory_guidance_block_reason

    block_hit = memory_guidance_block_reason(safe_content)
    if block_hit:
        from pallas.core.foundation.logging import log_rate_limited

        log_rate_limited(
            logger,
            "warning",
            "llm.memory.teach_blocked",
            "记忆写入被教学注入审查拦截：命中下流词 [{}]，来源 [{}]，内容 [{}]",
            block_hit,
            normalized_source,
            safe_content[:64],
        )
        return False
    scope_gid = normalize_group_scope(group_id)
    metadata = derive_memory_metadata(
        group_id=group_id,
        source=normalized_source,
        importance=importance,
        confidence=confidence,
        expires_at=expires_at,
        visibility=visibility,
    )
    now = int(time.time())
    keywords = derive_memory_keywords(safe_content)
    embedding_json: str | None = None
    embedding_model: str | None = None
    from pallas.product.llm.knowledge.vector_backend import vector_retrieve_mode

    if vector_retrieve_mode(c) != "keyword":
        from pallas.product.llm.knowledge.embedding_client import (
            EMBEDDING_QUERY_TIMEOUT_SEC,
            fetch_embeddings_sync,
            resolved_embedding_model_name,
        )
        from pallas.product.llm.memory.retrieve import dump_embedding_json, memory_embedding_text

        text = memory_embedding_text(keywords=keywords, content=safe_content)
        vectors = (
            await asyncio.to_thread(
                fetch_embeddings_sync, [text], timeout_sec=EMBEDDING_QUERY_TIMEOUT_SEC, fallback_stub=False
            )
            if text.strip()
            else None
        )
        if vectors and len(vectors) == 1:
            embedding_json = dump_embedding_json(vectors[0])
            embedding_model = resolved_embedding_model_name(c)

    safe_source = sanitize_prompt_literal(normalized_source, max_len=64) or "teach"
    existing = await find_reusable_memory_entry_mongo(
        bot_id=int(bot_id),
        group_id=scope_gid,
        safe_content=safe_content,
        keywords=keywords,
        subject_user_id=subject_user_id,
    )
    if existing is not None:
        existing.keywords = keywords
        existing.content = safe_content
        existing.source = safe_source
        existing.importance = float(metadata["importance"])
        existing.confidence = float(metadata["confidence"])
        existing.expires_at = int(metadata["expires_at"])
        existing.visibility = str(metadata["visibility"])
        existing.updated_at = now
        if embedding_json is not None:
            existing.embedding_json = embedding_json
            existing.embedding_model = embedding_model
        await existing.save()
    else:
        inserted = False
        for _ in range(_MEMORY_ID_INSERT_RETRIES):
            try:
                await LlmMemoryEntry(
                    subject_user_id=subject_user_id,
                    entry_id=await next_memory_entry_id(),
                    bot_id=int(bot_id),
                    group_id=scope_gid,
                    keywords=keywords,
                    content=safe_content,
                    source=safe_source,
                    importance=float(metadata["importance"]),
                    confidence=float(metadata["confidence"]),
                    expires_at=int(metadata["expires_at"]),
                    visibility=str(metadata["visibility"]),
                    embedding_json=embedding_json,
                    embedding_model=embedding_model,
                    created_at=now,
                    updated_at=now,
                ).insert()
                inserted = True
                break
            except DuplicateKeyError:
                continue
        if not inserted:
            logger.warning("llm memory insert failed after duplicate entry_id retries")
            return False
    await trim_group_memory_entries_mongo(
        bot_id=int(bot_id),
        group_id=scope_gid,
        max_entries=c.llm_memory_max_per_group,
    )
    return True


async def retrieve_memory_hits_mongo(
    bot_id: int,
    group_id: int | None,
    query_text: str,
    *,
    cfg: LlmConfig | None = None,
    user_id: int | None = None,
    suppress_auto_group_event_noise: bool = False,
) -> list[dict[str, Any]]:
    c = cfg or get_llm_config()
    from pallas.product.llm.memory.scope import readable_memory_group_ids, shared_memory_group_ids

    group_ids = readable_memory_group_ids(group_id)
    top_k = max(1, min(int(c.llm_memory_rag_top_k), 8))
    max_per_group = max(1, int(getattr(c, "llm_memory_max_per_group", 200) or 200))
    candidate_limit = max(50, min(2000, max_per_group * max(1, len(group_ids))))
    rows = (
        await LlmMemoryEntry
        .find({
            "bot_id": int(bot_id),
            "group_id": {"$in": list(group_ids)},
        })
        .sort([("updated_at", SortDirection.DESCENDING), ("entry_id", SortDirection.DESCENDING)])
        .limit(candidate_limit)
        .to_list()
    )
    from pallas.product.llm.knowledge.embedding_client import resolved_embedding_model_name
    from pallas.product.llm.memory.embedding_cache import MemoryEmbeddingSnapshot, write_memory_embedding_mongo
    from pallas.product.llm.memory.retrieve import (
        effective_memory_rag_min_score,
        filter_memory_candidates_for_scope,
        rank_memory_candidates,
    )

    snapshots = {int(row.entry_id): MemoryEmbeddingSnapshot.from_row(row) for row in rows}
    candidates = [
        {
            "id": int(row.entry_id),
            "content": str(row.content or "").strip(),
            "keywords": str(row.keywords or "").strip(),
            "source": str(row.source or "").strip() or "memory",
            "subject_user_id": getattr(row, "subject_user_id", None),
            "bot_id": int(row.bot_id),
            "group_id": int(row.group_id or 0),
            "importance": float(getattr(row, "importance", 0.5) or 0.5),
            "confidence": float(getattr(row, "confidence", 0.5) or 0.5),
            "expires_at": int(getattr(row, "expires_at", 0) or 0),
            "visibility": str(getattr(row, "visibility", "") or ""),
            "created_at": int(row.created_at or 0),
            "updated_at": int(row.updated_at or 0),
            "embedding_json": row.embedding_json,
            "embedding_model": row.embedding_model,
        }
        for row in rows
    ]
    candidates = filter_memory_candidates_for_scope(
        candidates,
        user_id=user_id,
        bot_id=int(bot_id),
        group_id=group_id,
        now=int(time.time()),
        shared_group_ids=shared_memory_group_ids(group_id),
    )
    # rank 内会请求 embedding，同步执行会阻塞事件循环，移到线程
    scored = await asyncio.to_thread(
        rank_memory_candidates,
        query_text,
        candidates,
        embedding_model=resolved_embedding_model_name(c),
        suppress_auto_group_event_noise=suppress_auto_group_event_noise,
    )
    from pallas.product.llm.memory.store import apply_memory_lifecycle_overlay

    if scored:
        scored = await asyncio.to_thread(apply_memory_lifecycle_overlay, scored, cfg=c)
    dirty = [item for item in scored if item.get("embedding_dirty") and item.get("id") and item.get("embedding")]
    if dirty:
        try:
            for item in dirty:
                entry_id = int(item["id"])
                await write_memory_embedding_mongo(
                    entry_id,
                    snapshots[entry_id],
                    list(item["embedding"]),
                    str(item.get("embedding_model") or resolved_embedding_model_name(c)),
                )
        except Exception as exc:
            logger.warning("Memory embedding cache persistence failed: [{}]", exc)
    min_score = effective_memory_rag_min_score(c)
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for item in scored:
        content = str(item.get("content") or "").strip()
        if not content or content in seen:
            continue
        if int(item.get("score") or 0) < min_score:
            continue
        seen.add(content)
        out.append(item)
        if len(out) >= top_k:
            break
    await touch_memory_hit_timestamps_mongo(
        [int(item["id"]) for item in out if str(item.get("id") or "").isdigit()],
        cfg=c,
    )
    return out


async def touch_memory_hit_timestamps_mongo(
    entry_ids: list[int],
    *,
    cfg: LlmConfig | None = None,
) -> None:
    if not entry_ids:
        return
    c = cfg or get_llm_config()
    if not getattr(c, "llm_memory_hit_boost_enabled", True):
        return
    boost_sec = max(0, int(getattr(c, "llm_memory_hit_boost_sec", 3600) or 0))
    now = int(time.time())
    try:
        for entry_id in entry_ids:
            row = await LlmMemoryEntry.find_one({"entry_id": int(entry_id)})
            if row is None:
                continue
            if boost_sec > 0 and (now - int(row.updated_at or 0)) < boost_sec:
                continue
            row.updated_at = now
            await row.save()
    except Exception as exc:  # noqa: BLE001
        logger.debug("Memory hit timestamp touch skipped in mongo: {}", exc)


async def list_memory_entries_mongo(
    bot_id: int,
    group_id: int | None,
    *,
    source: str = "",
    query: str = "",
    limit: int = 50,
    offset: int = 0,
) -> list[dict[str, Any]]:
    max_limit = max(1, min(int(limit), 200))
    start = max(0, int(offset))
    filt: dict[str, Any] = {"bot_id": int(bot_id)}
    if source:
        from pallas.product.llm.memory.retrieve import source_names

        filt["source"] = {"$in": source_names(source)}
    needle = str(query or "").strip()
    if needle:
        match = {"$regex": re.escape(needle), "$options": "i"}
        filt["$or"] = [{"content": match}, {"keywords": match}]
    if group_id is not None:
        filt["group_id"] = normalize_group_scope(group_id)
    rows = (
        await LlmMemoryEntry
        .find(filt)
        .sort([("updated_at", SortDirection.DESCENDING), ("entry_id", SortDirection.DESCENDING)])
        .skip(start)
        .limit(max_limit)
        .to_list()
    )
    items: list[dict[str, Any]] = []
    for row in rows:
        content = str(row.content or "").strip()
        keywords = str(row.keywords or "").strip()
        items.append({
            "id": int(row.entry_id),
            "bot_id": int(row.bot_id),
            "group_id": int(row.group_id),
            "keywords": keywords,
            "content": content,
            "source": str(row.source or "").strip() or "teach",
            "importance": float(getattr(row, "importance", 0.5) or 0.5),
            "confidence": float(getattr(row, "confidence", 0.5) or 0.5),
            "expires_at": int(getattr(row, "expires_at", 0) or 0),
            "visibility": str(getattr(row, "visibility", "") or "")
            or ("private" if int(row.group_id or 0) == 0 else "group"),
            "created_at": int(row.created_at or 0),
            "updated_at": int(row.updated_at or 0),
        })
    return items


def memory_entry_dict_mongo(row: LlmMemoryEntry) -> dict[str, Any]:
    return {
        "id": int(row.entry_id),
        "bot_id": int(row.bot_id),
        "group_id": int(row.group_id),
        "keywords": str(row.keywords or "").strip(),
        "content": str(row.content or "").strip(),
        "source": str(row.source or "").strip() or "teach",
        "importance": float(getattr(row, "importance", 0.5) or 0.5),
        "confidence": float(getattr(row, "confidence", 0.5) or 0.5),
        "expires_at": int(getattr(row, "expires_at", 0) or 0),
        "visibility": str(getattr(row, "visibility", "") or "")
        or ("private" if int(row.group_id or 0) == 0 else "group"),
        "created_at": int(row.created_at or 0),
        "updated_at": int(row.updated_at or 0),
    }


async def find_memory_entry_id_mongo(bot_id: int, group_id: int, content: str) -> int | None:
    row = await LlmMemoryEntry.find_one(
        {"bot_id": int(bot_id), "group_id": int(group_id), "content": content, "subject_user_id": None},
        sort=[("entry_id", SortDirection.DESCENDING)],
    )
    return int(row.entry_id) if row is not None else None


async def recent_personal_plans_mongo(since: int) -> list[dict[str, Any]]:
    rows = await (
        LlmMemoryEntry
        .find({"source": "auto_episode", "subject_user_id": {"$gt": 0}, "created_at": {"$gte": since}})
        .sort([("created_at", SortDirection.DESCENDING)])
        .limit(2000)
        .to_list()
    )
    return [dict(memory_entry_dict_mongo(row), subject_user_id=row.subject_user_id) for row in rows]


async def get_memory_entry_mongo(
    entry_id: int, *, bot_id: int | None = None, subject_user_id: int | None = None
) -> dict[str, Any] | None:
    row = await LlmMemoryEntry.find_one({"entry_id": int(entry_id)})
    if row is None:
        return None
    if subject_user_id is not None and row.subject_user_id != subject_user_id:
        return None
    if bot_id is not None and int(row.bot_id or 0) != int(bot_id):
        return None
    return memory_entry_dict_mongo(row)


async def append_personal_progress_mongo(
    entry_id: int, match: dict[str, Any], values: dict[str, Any], since: int
) -> bool:
    now = values["updated_at"]
    result = await LlmMemoryEntry.find_one({
        **match,
        "entry_id": entry_id,
        "created_at": {"$gte": since, "$lte": now},
        "$or": [{"expires_at": 0}, {"expires_at": {"$gt": now}}],
    }).update({"$set": values})
    return bool(result and result.modified_count)


async def update_memory_entry_content_mongo(
    entry_id: int,
    content: str,
    *,
    bot_id: int | None = None,
    cfg: LlmConfig | None = None,
) -> dict[str, Any] | None:
    c = cfg or get_llm_config()
    row = await LlmMemoryEntry.find_one({"entry_id": int(entry_id)})
    if row is None:
        return None
    if bot_id is not None and int(row.bot_id or 0) != int(bot_id):
        return None
    from pallas.product.llm.memory.store import normalize_memory_entry_content

    safe_content = normalize_memory_entry_content(content, str(row.source or ""), cfg=c)
    if not safe_content:
        raise ValueError("content required")
    from pallas.product.message_scrub.vulgar_lexicon import memory_guidance_block_reason

    if memory_guidance_block_reason(safe_content):
        raise ValueError("memory content blocked")
    if row.content != safe_content:
        row.subject_user_id = None
    row.content = safe_content
    row.keywords = derive_memory_keywords(safe_content)
    row.embedding_json = None
    row.embedding_model = None
    row.updated_at = int(time.time())
    await row.save()
    return memory_entry_dict_mongo(row)


async def delete_memory_entry_mongo(entry_id: int, *, bot_id: int | None = None) -> bool:
    row = await LlmMemoryEntry.find_one({"entry_id": int(entry_id)})
    if row is None:
        return False
    if bot_id is not None and int(row.bot_id or 0) != int(bot_id):
        return False
    await row.delete()
    return True


async def clear_memory_entries_mongo(
    *,
    bot_id: int,
    group_id: int | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    filt: dict[str, Any] = {"bot_id": int(bot_id)}
    if group_id is not None:
        filt["group_id"] = normalize_group_scope(group_id)
    count = await LlmMemoryEntry.find(filt).count()
    if dry_run:
        return {
            "deleted": int(count),
            "dry_run": True,
            "bot_id": int(bot_id),
            "group_id": normalize_group_scope(group_id) if group_id is not None else None,
        }
    await LlmMemoryEntry.find(filt).delete()
    return {
        "deleted": int(count),
        "dry_run": False,
        "bot_id": int(bot_id),
        "group_id": normalize_group_scope(group_id) if group_id is not None else None,
    }

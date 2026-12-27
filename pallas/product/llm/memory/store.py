"""群梗/教导记忆：PG / Mongo 存储与检索。"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from nonebot import logger
from sqlalchemy import delete, func, select, update

from pallas.core.foundation.db.repository_pg import LlmMemoryEntryRow
from pallas.product.llm.config import LlmConfig, get_llm_config
from pallas.product.llm.memory.policy import classify_memory_candidate, normalize_episode_note
from pallas.product.llm.session_backend import llm_product_storage_ready
from pallas.product.llm.session_store import normalize_group_scope
from pallas.product.llm.sql_session import get_llm_sql_session as get_session
from pallas.product.persona.prompt_guard import sanitize_prompt_block, sanitize_prompt_literal


def is_llm_memory_store_available() -> bool:
    cfg = get_llm_config()
    return cfg.llm_memory_rag_enabled and llm_product_storage_ready()


def _use_mongodb_backend() -> bool:
    from pallas.core.foundation.db.runtime import require_supported_db_backend

    return require_supported_db_backend() == "mongodb"


def _use_sqlalchemy_backend() -> bool:
    from pallas.core.foundation.db.runtime import require_supported_db_backend

    return require_supported_db_backend() in {"postgresql", "sqlite"}


def _use_postgresql_backend() -> bool:
    from pallas.core.foundation.db.runtime import require_supported_db_backend

    return require_supported_db_backend() == "postgresql"


def derive_memory_keywords(content: str, *, max_len: int = 120) -> str:
    from pallas.product.llm.memory.retrieve import tokenize_for_memory

    tokens = sorted(tokenize_for_memory(content), key=len, reverse=True)
    picked: list[str] = []
    total = 0
    for token in tokens:
        if token in picked:
            continue
        if total + len(token) + (1 if picked else 0) > max_len:
            break
        picked.append(token)
        total += len(token) + (1 if picked else 0)
    return ",".join(picked[:12])


def canonicalize_memory_content(content: str) -> str:
    text = (content or "").strip()
    return text.rstrip("。！？!?；;，,、")


def derive_memory_metadata(
    *,
    group_id: int | None,
    source: str,
    importance: float | None = None,
    confidence: float | None = None,
    expires_at: int = 0,
    visibility: str | None = None,
) -> dict[str, float | int | str]:
    from pallas.product.llm.memory.retrieve import canonical_memory_source

    source_defaults = {
        "teach": (0.8, 0.9),
        "auto_episode": (0.3, 0.4),
        "auto_episode_summary": (0.5, 0.6),
        "auto_ip_knowledge": (0.6, 0.7),
    }
    default_importance, default_confidence = source_defaults.get(canonical_memory_source(source), (0.5, 0.5))

    def bounded(value: float | None, default: float) -> float:
        try:
            return max(0.0, min(float(value if value is not None else default), 1.0))
        except (TypeError, ValueError):
            return default

    scope_gid = normalize_group_scope(group_id)
    normalized_visibility = str(visibility or ("private" if scope_gid == 0 else "group")).strip().lower()
    if normalized_visibility not in {"private", "group", "bot_global"}:
        normalized_visibility = "private" if scope_gid == 0 else "group"
    try:
        normalized_expiry = max(0, int(expires_at or 0))
    except (TypeError, ValueError):
        normalized_expiry = 0
    return {
        "importance": bounded(importance, default_importance),
        "confidence": bounded(confidence, default_confidence),
        "expires_at": normalized_expiry,
        "visibility": normalized_visibility,
    }


def memory_lifecycle_overlay(entry_id: int) -> dict[str, Any]:
    from pallas.product.llm.memory.ops import memory_lifecycle_overlay as get_overlay

    return get_overlay(entry_id)


def apply_memory_lifecycle_overlay(
    candidates: list[dict[str, Any]],
    *,
    cfg: LlmConfig | None = None,
) -> list[dict[str, Any]]:
    from pallas.product.llm.config import get_llm_config
    from pallas.product.llm.memory.ops import _lifecycle_state, lifecycle_overlay_from_state
    from pallas.product.llm.memory.retrieve import memory_time_decay_factor

    if not candidates:
        return []
    state = _lifecycle_state()
    active_cfg = cfg or get_llm_config()
    half_life = float(getattr(active_cfg, "llm_memory_decay_half_life_days", 0.0) or 0.0)
    min_importance = float(getattr(active_cfg, "llm_memory_decay_min_importance", 0.6) or 0.6)
    now = time.time()
    updated: list[dict[str, Any]] = []
    for item in candidates:
        entry_id = item.get("id")
        overlay = lifecycle_overlay_from_state(state, entry_id) if entry_id is not None else {}
        if overlay.get("frozen"):
            continue
        result = dict(item)
        decay_base = item.get("updated_at") or item.get("created_at") or 0
        decay = memory_time_decay_factor(
            decay_base,
            half_life_days=half_life,
            min_importance=min_importance,
            importance=item.get("importance"),
            now=now,
        )
        result["score"] = round(float(result.get("score") or 0) * float(overlay.get("weight") or 1.0) * decay)
        updated.append(result)
    return sorted(updated, key=lambda candidate: float(candidate.get("score") or 0), reverse=True)


def memory_entries_semantically_match(left: str, right: str) -> bool:
    lhs = canonicalize_memory_content(left)
    rhs = canonicalize_memory_content(right)
    return bool(lhs and rhs and lhs == rhs)


async def find_reusable_memory_entry(
    session,
    *,
    bot_id: int,
    group_id: int,
    safe_content: str,
    keywords: str,
    subject_user_id: int | None = None,
) -> LlmMemoryEntryRow | None:
    exact = (
        await session.execute(
            select(LlmMemoryEntryRow)
            .where(
                LlmMemoryEntryRow.bot_id == bot_id,
                LlmMemoryEntryRow.group_id == group_id,
                LlmMemoryEntryRow.content == safe_content,
                LlmMemoryEntryRow.subject_user_id == subject_user_id,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if exact is not None:
        return exact
    if subject_user_id is not None:
        return None

    rows = (
        (
            await session.execute(
                select(LlmMemoryEntryRow)
                .where(
                    LlmMemoryEntryRow.bot_id == bot_id,
                    LlmMemoryEntryRow.group_id == group_id,
                    LlmMemoryEntryRow.subject_user_id.is_(None),
                )
                .order_by(LlmMemoryEntryRow.updated_at.desc(), LlmMemoryEntryRow.id.desc())
                .limit(32)
            )
        )
        .scalars()
        .all()
    )
    for row in rows:
        if memory_entries_semantically_match(str(row.content or ""), safe_content):
            return row
        row_keywords = str(row.keywords or "")
        row_content = canonicalize_memory_content(str(row.content or ""))
        if keywords and row_keywords and row_keywords == keywords and row_content:
            return row
    return None


async def save_memory_entry(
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
    if not is_llm_memory_store_available():
        return False
    if _use_mongodb_backend():
        from pallas.product.llm.memory.store_mongo import save_memory_entry_mongo

        return await save_memory_entry_mongo(
            bot_id,
            group_id,
            content,
            source=source,
            subject_user_id=subject_user_id,
            importance=importance,
            confidence=confidence,
            expires_at=expires_at,
            visibility=visibility,
            cfg=cfg,
        )
    if not _use_sqlalchemy_backend():
        return False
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
    async with get_session() as session:
        safe_source = sanitize_prompt_literal(normalized_source, max_len=64) or "teach"
        existing = await find_reusable_memory_entry(
            session,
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
        else:
            session.add(
                LlmMemoryEntryRow(
                    subject_user_id=subject_user_id,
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
                )
            )
            await session.flush()
        await trim_group_memory_entries(
            session,
            bot_id=int(bot_id),
            group_id=scope_gid,
            max_entries=c.llm_memory_max_per_group,
        )
        await session.commit()
    return True


async def trim_group_memory_entries(
    session,
    *,
    bot_id: int,
    group_id: int,
    max_entries: int,
) -> None:
    if max_entries <= 0:
        return
    count = (
        await session.execute(
            select(func.count())
            .select_from(LlmMemoryEntryRow)
            .where(
                LlmMemoryEntryRow.bot_id == bot_id,
                LlmMemoryEntryRow.group_id == group_id,
            )
        )
    ).scalar_one()
    overflow = int(count) - max_entries
    if overflow <= 0:
        return
    stale_ids = (
        (
            await session.execute(
                select(LlmMemoryEntryRow.id)
                .where(
                    LlmMemoryEntryRow.bot_id == bot_id,
                    LlmMemoryEntryRow.group_id == group_id,
                )
                .order_by(LlmMemoryEntryRow.updated_at.asc(), LlmMemoryEntryRow.id.asc())
                .limit(overflow)
            )
        )
        .scalars()
        .all()
    )
    if stale_ids:
        await session.execute(delete(LlmMemoryEntryRow).where(LlmMemoryEntryRow.id.in_(stale_ids)))


async def retrieve_memory_entries(
    bot_id: int,
    group_id: int | None,
    query_text: str,
    *,
    cfg: LlmConfig | None = None,
) -> list[str]:
    hits = await retrieve_memory_hits(
        bot_id,
        group_id,
        query_text,
        cfg=cfg,
    )
    return [str(item.get("content") or "").strip() for item in hits]


async def touch_memory_hit_timestamps(
    entry_ids: list[object],
    *,
    cfg: LlmConfig | None = None,
) -> None:
    """检索命中后刷新 updated_at（冷却内不重复），使半衰期衰减以最近命中为基准。"""
    ids = [int(item) for item in entry_ids if str(item or "").isdigit() and int(item) > 0]
    if not ids:
        return
    if _use_mongodb_backend():
        from pallas.product.llm.memory.store_mongo import touch_memory_hit_timestamps_mongo

        await touch_memory_hit_timestamps_mongo(ids, cfg=cfg)
        return
    c = cfg or get_llm_config()
    if not getattr(c, "llm_memory_hit_boost_enabled", True):
        return
    boost_sec = max(0, int(getattr(c, "llm_memory_hit_boost_sec", 3600) or 0))
    now = int(time.time())
    try:
        async with get_session() as session:
            for entry_id in ids:
                row = await session.get(LlmMemoryEntryRow, entry_id)
                if row is None:
                    continue
                # 冷却内（boost_sec 秒内已强化过）跳过，避免高频对话反复刷新
                if boost_sec > 0 and (now - int(row.updated_at or 0)) < boost_sec:
                    continue
                row.updated_at = now
            await session.commit()
    except Exception as exc:
        logger.debug("Memory hit timestamp touch skipped: {}", exc)


async def retrieve_memory_hits(
    bot_id: int,
    group_id: int | None,
    query_text: str,
    *,
    cfg: LlmConfig | None = None,
    user_id: int | None = None,
    suppress_auto_group_event_noise: bool = False,
) -> list[dict[str, Any]]:
    if not is_llm_memory_store_available():
        return []
    if _use_mongodb_backend():
        from pallas.product.llm.memory.store_mongo import retrieve_memory_hits_mongo

        return await retrieve_memory_hits_mongo(
            bot_id,
            group_id,
            query_text,
            cfg=cfg,
            user_id=user_id,
            suppress_auto_group_event_noise=suppress_auto_group_event_noise,
        )
    if not _use_sqlalchemy_backend():
        return []
    c = cfg or get_llm_config()
    from pallas.product.llm.memory.scope import readable_memory_group_ids, shared_memory_group_ids

    group_ids = readable_memory_group_ids(group_id)
    top_k = max(1, min(int(c.llm_memory_rag_top_k), 8))
    max_per_group = max(1, int(getattr(c, "llm_memory_max_per_group", 200) or 200))
    candidate_limit = max(50, min(2000, max_per_group * max(1, len(group_ids))))
    async with get_session(read_only=True) as session:
        rows = (
            (
                await session.execute(
                    select(LlmMemoryEntryRow)
                    .where(
                        LlmMemoryEntryRow.bot_id == int(bot_id),
                        LlmMemoryEntryRow.group_id.in_(list(group_ids)),
                    )
                    .order_by(LlmMemoryEntryRow.updated_at.desc(), LlmMemoryEntryRow.id.desc())
                    .limit(candidate_limit)
                )
            )
            .scalars()
            .all()
        )
    from pallas.product.llm.knowledge.embedding_client import resolved_embedding_model_name
    from pallas.product.llm.memory.embedding_cache import MemoryEmbeddingSnapshot, write_memory_embedding_sql
    from pallas.product.llm.memory.retrieve import (
        effective_memory_rag_min_score,
        filter_memory_candidates_for_scope,
        rank_memory_candidates,
    )

    snapshots = {int(row.id): MemoryEmbeddingSnapshot.from_row(row) for row in rows}
    candidates = [
        {
            "id": int(row.id),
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
            "embedding_json": getattr(row, "embedding_json", None),
            "embedding_model": getattr(row, "embedding_model", None),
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
    if scored:
        scored = await asyncio.to_thread(apply_memory_lifecycle_overlay, scored, cfg=c)
    dirty = [item for item in scored if item.get("embedding_dirty") and item.get("id") and item.get("embedding")]
    if dirty:
        try:
            async with get_session() as session:
                for item in dirty:
                    entry_id = int(item["id"])
                    await write_memory_embedding_sql(
                        session,
                        entry_id,
                        snapshots[entry_id],
                        list(item["embedding"]),
                        str(item.get("embedding_model") or resolved_embedding_model_name(c)),
                    )
                await session.commit()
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
    await touch_memory_hit_timestamps([item.get("id") for item in out], cfg=c)
    return out


async def list_memory_entries(
    bot_id: int,
    group_id: int | None,
    *,
    source: str = "",
    query: str = "",
    limit: int = 50,
    offset: int = 0,
) -> list[dict[str, Any]]:
    if not is_llm_memory_store_available():
        return []
    if _use_mongodb_backend():
        from pallas.product.llm.memory.store_mongo import list_memory_entries_mongo

        return await list_memory_entries_mongo(bot_id, group_id, query=query, limit=limit, offset=offset, source=source)
    if not _use_sqlalchemy_backend():
        return []
    max_limit = max(1, min(int(limit), 200))
    start = max(0, int(offset))
    async with get_session(read_only=True) as session:
        stmt = select(LlmMemoryEntryRow).where(LlmMemoryEntryRow.bot_id == int(bot_id))
        # group_id 未传：按 Bot 全量（与控制台「全部范围」一致）；传入则限定该群
        if source:
            from pallas.product.llm.memory.retrieve import source_names

            stmt = stmt.where(LlmMemoryEntryRow.source.in_(source_names(source)))
        if group_id is not None:
            stmt = stmt.where(LlmMemoryEntryRow.group_id == normalize_group_scope(group_id))
        needle = str(query or "").strip()
        if needle:
            stmt = stmt.where(
                LlmMemoryEntryRow.content.icontains(needle, autoescape=True)
                | LlmMemoryEntryRow.keywords.icontains(needle, autoescape=True)
            )
        stmt = stmt.order_by(LlmMemoryEntryRow.updated_at.desc(), LlmMemoryEntryRow.id.desc())
        rows = (await session.execute(stmt.offset(start).limit(max_limit))).scalars().all()
    items: list[dict[str, Any]] = []
    for row in rows:
        content = str(row.content or "").strip()
        keywords = str(row.keywords or "").strip()
        items.append({
            "id": int(row.id),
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


def memory_entry_dict_from_row(row: LlmMemoryEntryRow) -> dict[str, Any]:
    return {
        "id": int(row.id),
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


def normalize_memory_entry_content(content: str, source: str, *, cfg: LlmConfig) -> str:
    safe_content = sanitize_prompt_block(content, max_len=cfg.llm_memory_content_max_len)
    normalized_source = str(source or "").strip()
    if normalized_source in ("teach", "auto_episode", "auto_episode_summary", "episode_note", ""):
        safe_content = normalize_episode_note(safe_content, max_len=cfg.llm_memory_content_max_len)
    return safe_content.strip()


async def find_memory_entry_id(bot_id: int, group_id: int | None, content: str) -> int | None:
    if not is_llm_memory_store_available():
        return None
    c = get_llm_config()
    safe_content = sanitize_prompt_block(content, max_len=c.llm_memory_content_max_len).strip()
    if not safe_content:
        return None
    scope_gid = normalize_group_scope(group_id)
    if _use_mongodb_backend():
        from pallas.product.llm.memory.store_mongo import find_memory_entry_id_mongo

        return await find_memory_entry_id_mongo(int(bot_id), scope_gid, safe_content)
    if not _use_sqlalchemy_backend():
        return None
    async with get_session(read_only=True) as session:
        row_id = (
            await session.execute(
                select(LlmMemoryEntryRow.id)
                .where(
                    LlmMemoryEntryRow.bot_id == int(bot_id),
                    LlmMemoryEntryRow.group_id == scope_gid,
                    LlmMemoryEntryRow.content == safe_content,
                    LlmMemoryEntryRow.subject_user_id.is_(None),
                )
                .order_by(LlmMemoryEntryRow.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
    return int(row_id) if row_id is not None else None


async def recent_personal_plans(since: int) -> list[dict[str, Any]]:
    """随行为结算批量读取，群聊消息热路径不查库。"""
    if not is_llm_memory_store_available():
        return []
    if _use_mongodb_backend():
        from pallas.product.llm.memory.store_mongo import recent_personal_plans_mongo

        return await recent_personal_plans_mongo(since)
    row = LlmMemoryEntryRow
    stmt = (
        select(row)
        .where(row.source == "auto_episode", row.subject_user_id > 0, row.created_at >= since)
        .order_by(row.created_at.desc())
        .limit(2000)
    )
    async with get_session(read_only=True) as session:
        rows = (await session.execute(stmt)).scalars().all()
        return [dict(memory_entry_dict_from_row(item), subject_user_id=item.subject_user_id) for item in rows]


async def get_memory_entry(
    entry_id: int, *, bot_id: int | None = None, subject_user_id: int | None = None
) -> dict[str, Any] | None:
    if not is_llm_memory_store_available() or int(entry_id) <= 0:
        return None
    if _use_mongodb_backend():
        from pallas.product.llm.memory.store_mongo import get_memory_entry_mongo

        return await get_memory_entry_mongo(int(entry_id), bot_id=bot_id, subject_user_id=subject_user_id)
    if not _use_sqlalchemy_backend():
        return None
    async with get_session(read_only=True) as session:
        row = await session.get(LlmMemoryEntryRow, int(entry_id))
    if row is None:
        return None
    if subject_user_id is not None and row.subject_user_id != subject_user_id:
        return None
    if bot_id is not None and int(row.bot_id or 0) != int(bot_id):
        return None
    return memory_entry_dict_from_row(row)


async def append_personal_progress(scope: tuple[int, int, int], entry_id: int, original: str, text: str) -> bool:
    from pallas.product.llm.kernel.memory_governance import can_read_persistent_memory
    from pallas.product.llm.memory.auto_episode import extend_episode
    from pallas.product.llm.memory.followup_guard import FOLLOWUP_MAX_AGE_SEC

    cfg = get_llm_config()
    if not all(scope) or not cfg.llm_memory_auto_episode_enabled or not can_read_persistent_memory(cfg):
        return False
    if not is_llm_memory_store_available() or memory_lifecycle_overlay(entry_id).get("frozen"):
        return False
    content = extend_episode(original, text, cfg.llm_memory_content_max_len)
    if not content:
        return False
    bot, group, user = scope
    now = int(time.time())
    match = {
        "bot_id": bot,
        "group_id": group,
        "subject_user_id": user,
        "source": "auto_episode",
        "visibility": "group",
        "content": original,
    }
    values = {
        "content": content,
        "keywords": derive_memory_keywords(content),
        "embedding_json": None,
        "embedding_model": None,
        "updated_at": now,
    }
    since = now - FOLLOWUP_MAX_AGE_SEC
    if _use_mongodb_backend():
        from pallas.product.llm.memory.store_mongo import append_personal_progress_mongo

        return await append_personal_progress_mongo(entry_id, match, values, since)
    row = LlmMemoryEntryRow
    stmt = (
        update(row)
        .filter_by(id=entry_id, **match)
        .where(row.created_at.between(since, now), (row.expires_at == 0) | (row.expires_at > now))
        .values(**values)
    )
    async with get_session() as session:
        result = await session.execute(stmt)
        await session.commit()
        return result.rowcount == 1


async def update_memory_entry_content(
    entry_id: int,
    content: str,
    *,
    bot_id: int | None = None,
    cfg: LlmConfig | None = None,
) -> dict[str, Any] | None:
    if not is_llm_memory_store_available():
        return None
    c = cfg or get_llm_config()
    if _use_mongodb_backend():
        from pallas.product.llm.memory.store_mongo import update_memory_entry_content_mongo

        return await update_memory_entry_content_mongo(int(entry_id), content, bot_id=bot_id, cfg=c)
    if not _use_sqlalchemy_backend():
        return None
    async with get_session() as session:
        row = await session.get(LlmMemoryEntryRow, int(entry_id))
        if row is None:
            return None
        if bot_id is not None and int(row.bot_id or 0) != int(bot_id):
            return None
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
        await session.flush()
        await session.commit()
        return memory_entry_dict_from_row(row)


async def delete_memory_entry(entry_id: int, *, bot_id: int | None = None) -> bool:
    if not is_llm_memory_store_available():
        return False
    if _use_mongodb_backend():
        from pallas.product.llm.memory.store_mongo import delete_memory_entry_mongo

        return await delete_memory_entry_mongo(entry_id, bot_id=bot_id)
    if not _use_sqlalchemy_backend():
        return False
    async with get_session() as session:
        row = (
            await session.execute(
                select(LlmMemoryEntryRow).where(
                    LlmMemoryEntryRow.id == int(entry_id),
                )
            )
        ).scalar_one_or_none()
        if row is None:
            return False
        if bot_id is not None and int(row.bot_id or 0) != int(bot_id):
            return False
        await session.delete(row)
        await session.commit()
    return True

"""记忆图谱业务：Episode 投影、关系备注物化、统计与检索。"""

from __future__ import annotations

import time
from typing import Any

from pallas.product.llm.memory.graph.scope import make_scope_key, resolve_scope
from pallas.product.llm.memory.graph.store import (
    episode_linked_edges,
    is_memory_graph_store_available,
    list_categories,
    list_edges,
    list_entities,
    list_scopes,
    soft_delete_edge,
    upsert_edge,
    upsert_entity,
)
from pallas.product.llm.memory.ops import list_memory_entity_summaries_async
from pallas.product.llm.memory.relationship_store import is_relationship_store_available
from pallas.product.llm.memory.store import is_llm_memory_store_available, list_memory_entries
from pallas.product.persona.prompt_guard import sanitize_prompt_literal


async def list_episodes(
    *,
    bot_id: int,
    source: str = "",
    group_id: int | None = None,
    query: str = "",
    limit: int = 50,
    offset: int = 0,
) -> list[dict[str, Any]]:
    if not is_llm_memory_store_available():
        return []
    from pallas.product.llm.memory.retrieve import canonical_memory_source

    entries = await list_memory_entries(bot_id, group_id, query=query, limit=limit, offset=offset, source=source)
    out: list[dict[str, Any]] = []
    for entry in entries:
        gid = int(entry.get("group_id") or 0)
        out.append({
            "id": str(int(entry.get("id") or 0)),
            "scope_key": make_scope_key(bot_id=bot_id, group_id=gid),
            "bot_id": int(bot_id),
            "group_id": gid,
            "content": str(entry.get("content") or ""),
            "keywords": str(entry.get("keywords") or ""),
            "source": canonical_memory_source(entry.get("source") or "teach"),
            "speaker_ids": [],
            "expires_at": int(entry.get("expires_at") or 0),
            "created_at": int(entry.get("created_at") or 0),
            "updated_at": int(entry.get("updated_at") or 0),
            "valid_at": int(entry.get("updated_at") or entry.get("created_at") or 0),
        })
    return out


async def materialize_relationship_notes(
    *,
    bot_id: int,
    group_id: int | None = None,
) -> dict[str, int]:
    """把关系备注投影为 person 实体与边（幂等 upsert）。"""
    if not is_memory_graph_store_available() or not is_relationship_store_available():
        return {"entities": 0, "edges": 0}
    notes = await _fallback_list_relationship_notes(bot_id, group_id)

    bot_entity = await upsert_entity(
        bot_id=bot_id,
        group_id=group_id,
        name="牛牛",
        summary="当前 Bot",
        kind="bot",
        source="projected",
    )
    entity_n = 1 if bot_entity else 0
    edge_n = 0
    bot_entity_id = int(bot_entity["entity_id"]) if bot_entity else 0
    for note in notes:
        uid = int(note.get("user_id") or 0)
        content = str(note.get("content") or "").strip()
        note_gid = int(note.get("group_id") or 0)
        use_gid = group_id if group_id is not None else note_gid
        if uid <= 0 or not content or bot_entity_id <= 0:
            continue
        person = await upsert_entity(
            bot_id=bot_id,
            group_id=use_gid,
            name=f"用户{uid}",
            summary=content[:120],
            kind="person",
            user_id=uid,
            source="projected",
        )
        if not person:
            continue
        entity_n += 1
        edge = await upsert_edge(
            bot_id=bot_id,
            group_id=use_gid,
            fact=content,
            source_entity_id=bot_entity_id,
            target_entity_id=int(person["entity_id"]),
            relation_type="relationship",
            weight=float(note.get("weight") or 1.0),
            source="projected",
            replace_conflicting=True,
        )
        if edge:
            edge_n += 1
    return {"entities": entity_n, "edges": edge_n}


async def _fallback_list_relationship_notes(bot_id: int, group_id: int | None) -> list[dict[str, Any]]:
    from pallas.core.foundation.db.runtime import require_supported_db_backend

    if require_supported_db_backend() == "mongodb":
        from pallas.core.foundation.db.modules import LlmRelationshipNote

        filt: dict[str, Any] = {"bot_id": int(bot_id)}
        if group_id is not None:
            from pallas.product.llm.session_models import normalize_group_scope

            filt["group_id"] = normalize_group_scope(group_id)
        docs = await LlmRelationshipNote.find(filt).limit(200).to_list()
        return [
            {
                "id": int(d.note_id),
                "bot_id": int(d.bot_id),
                "group_id": int(d.group_id),
                "user_id": int(d.user_id),
                "content": str(d.content or ""),
                "weight": float(d.weight or 1.0),
            }
            for d in docs
        ]
    from sqlalchemy import select

    from pallas.core.foundation.db.repository_pg import LlmRelationshipNoteRow
    from pallas.product.llm.session_models import normalize_group_scope
    from pallas.product.llm.sql_session import get_llm_sql_session

    async with get_llm_sql_session(read_only=True) as session:
        stmt = select(LlmRelationshipNoteRow).where(LlmRelationshipNoteRow.bot_id == int(bot_id))
        if group_id is not None:
            stmt = stmt.where(LlmRelationshipNoteRow.group_id == normalize_group_scope(group_id))
        rows = (await session.execute(stmt.limit(200))).scalars().all()
    return [
        {
            "id": int(r.id),
            "bot_id": int(r.bot_id),
            "group_id": int(r.group_id),
            "user_id": int(r.user_id),
            "content": str(r.content or ""),
            "weight": float(r.weight or 1.0),
        }
        for r in rows
    ]


async def materialize_keyword_entities(
    *,
    bot_id: int,
    group_id: int | None = None,
    limit: int = 40,
) -> int:
    summaries = await list_memory_entity_summaries_async(bot_id=bot_id, group_id=group_id, limit=limit)
    n = 0
    for item in summaries:
        name = sanitize_prompt_literal(str(item.get("name") or ""), max_len=32)
        if not name:
            continue
        ent = await upsert_entity(
            bot_id=bot_id,
            group_id=group_id,
            name=name,
            summary=f"提及 {int(item.get('mention_count') or 0)} 次",
            kind="concept",
            tags=[name],
            source="projected",
        )
        if ent:
            n += 1
    return n


async def build_graph_stats(
    *,
    bot_id: int,
    group_id: int | None = None,
    scope_key: str | None = None,
    materialize: bool = True,
) -> dict[str, Any]:
    sk, bid, gid = resolve_scope(bot_id=bot_id, group_id=group_id, scope_key=scope_key)
    if materialize:
        await materialize_relationship_notes(bot_id=bid, group_id=gid or None)
        await materialize_keyword_entities(bot_id=bid, group_id=gid or None, limit=30)
    episodes = await list_episodes(bot_id=bid, group_id=gid or None, limit=200)
    entities = await list_entities(bot_id=bid, group_id=gid or None, limit=200)
    edges = await list_edges(bot_id=bid, group_id=gid or None, limit=500)
    categories = await list_categories(bot_id=bid, group_id=gid or None, limit=500)
    speaker_n = sum(1 for e in entities if e.get("kind") == "person")
    return {
        "scope_key": sk,
        "episode_count": len(episodes),
        "entity_count": len(entities),
        "speaker_entity_count": speaker_n,
        "edge_count": len(edges),
        "active_edge_count": sum(1 for e in edges if e.get("invalid_at") is None),
        "category_count": len(categories),
        "scope_keys": [s["scope_key"] for s in await list_scopes(bot_id=bid, limit=50)],
    }


async def build_graph_payload(
    *,
    bot_id: int,
    group_id: int | None = None,
    scope_key: str | None = None,
    materialize: bool = True,
    limit: int = 200,
) -> dict[str, Any]:
    sk, bid, gid = resolve_scope(bot_id=bot_id, group_id=group_id, scope_key=scope_key)
    if materialize:
        await materialize_relationship_notes(bot_id=bid, group_id=gid or None)
        await materialize_keyword_entities(bot_id=bid, group_id=gid or None, limit=40)
    entities = await list_entities(bot_id=bid, group_id=gid or None, limit=limit)
    edges = await list_edges(bot_id=bid, group_id=gid or None, limit=limit)
    categories = await list_categories(bot_id=bid, group_id=gid or None, limit=limit)
    name_by_id = {str(e["id"]): str(e["name"]) for e in entities}
    nodes = [
        {
            "id": str(e["id"]),
            "label": str(e["name"]),
            "kind": str(e.get("kind") or "concept"),
            "summary": str(e.get("summary") or ""),
            "is_speaker": bool(e.get("is_speaker")),
        }
        for e in entities
    ]
    for cat in categories:
        cat_id = f"cat:{cat['category_id']}"
        nodes.append({
            "id": cat_id,
            "label": str(cat.get("name") or ""),
            "kind": "category",
            "summary": str(cat.get("summary") or ""),
            "is_speaker": False,
            "layer": int(cat.get("layer") or 1),
        })
        name_by_id[cat_id] = str(cat.get("name") or "")
    links = [
        {
            "id": str(edge["id"]),
            "source": str(edge["source_entity_id"]),
            "target": str(edge["target_entity_id"]),
            "fact": str(edge.get("fact") or ""),
            "weight": float(edge.get("weight") or 1.0),
            "source_name": name_by_id.get(str(edge["source_entity_id"]), ""),
            "target_name": name_by_id.get(str(edge["target_entity_id"]), ""),
        }
        for edge in edges
    ]
    for cat in categories:
        cat_id = f"cat:{cat['category_id']}"
        for mid in cat.get("member_entity_ids") or []:
            ent_id = str(mid).strip()
            if not ent_id:
                continue
            links.append({
                "id": f"catlink:{cat['category_id']}:{ent_id}",
                "source": ent_id,
                "target": cat_id,
                "fact": "member_of",
                "weight": 1.0,
                "source_name": name_by_id.get(ent_id, ""),
                "target_name": name_by_id.get(cat_id, ""),
            })
        parent_id = cat.get("parent_id")
        if parent_id is not None:
            parent_node = f"cat:{int(parent_id)}"
            links.append({
                "id": f"catlink:{cat['category_id']}:parent:{parent_id}",
                "source": cat_id,
                "target": parent_node,
                "fact": "child_of",
                "weight": 1.0,
                "source_name": name_by_id.get(cat_id, ""),
                "target_name": name_by_id.get(parent_node, ""),
            })
    return {
        "scope_key": sk,
        "nodes": nodes,
        "edges": links,
        "total_nodes": len(nodes),
        "total_edges": len(links),
    }


async def preview_episode_graph_impact(
    *,
    bot_id: int,
    group_id: int | None,
    episode_id: str,
) -> dict[str, Any]:
    if not is_memory_graph_store_available():
        return {"available": False, "matched": 0, "detached": 0, "invalidated": 0, "edges": []}
    try:
        data = await episode_linked_edges(
            bot_id=bot_id,
            group_id=group_id,
            episode_id=episode_id,
            apply=False,
        )
        return {"available": True, **data}
    except Exception:  # noqa: BLE001
        return {"available": False, "matched": 0, "detached": 0, "invalidated": 0, "edges": []}


async def detach_episode_from_graph(
    *,
    bot_id: int,
    group_id: int | None,
    episode_id: str,
) -> dict[str, Any]:
    if not is_memory_graph_store_available():
        return {"available": False, "matched": 0, "detached": 0, "invalidated": 0, "edges": []}
    try:
        data = await episode_linked_edges(
            bot_id=bot_id,
            group_id=group_id,
            episode_id=episode_id,
            apply=True,
        )
        return {"available": True, **data}
    except Exception:  # noqa: BLE001
        return {"available": False, "matched": 0, "detached": 0, "invalidated": 0, "edges": []}


async def _edge_episode_sources_expired(edge: dict[str, Any], *, bot_id: int, now: int) -> bool:
    episode_ids = [str(item).strip() for item in (edge.get("episode_ids") or []) if str(item).strip()]
    if not episode_ids or any(not item.isdigit() for item in episode_ids):
        return False
    from pallas.product.llm.memory.store import get_memory_entry, is_llm_memory_store_available

    if not is_llm_memory_store_available():
        return False
    for episode_id in episode_ids:
        entry = await get_memory_entry(int(episode_id), bot_id=bot_id)
        if entry is None:
            continue
        expires_at = int(entry.get("expires_at") or 0)
        if expires_at <= 0 or expires_at > now:
            return False
    return True


async def retrieve_memory_graph_hits(
    *,
    bot_id: int,
    group_id: int | None,
    query_text: str,
    limit: int = 2,
    cfg: Any | None = None,
) -> list[dict[str, Any]]:
    """按关键词从当前群及 memory 互通组的作用域图谱中召回可用关系边。"""
    query = str(query_text or "").strip()
    if not query or not is_memory_graph_store_available():
        return []
    from pallas.product.llm.config import get_llm_config
    from pallas.product.llm.memory.retrieve import memory_relevance_score, memory_time_decay_factor
    from pallas.product.llm.memory.scope import readable_memory_group_ids

    active_cfg = cfg or get_llm_config()
    half_life = float(getattr(active_cfg, "llm_memory_decay_half_life_days", 0.0) or 0.0)
    min_importance = float(getattr(active_cfg, "llm_memory_decay_min_importance", 0.6) or 0.6)
    now = int(time.time())
    max_limit = max(1, min(int(limit), 5))
    group_ids = readable_memory_group_ids(group_id, include_global=False)
    candidates: list[dict[str, Any]] = []
    for scope_gid in group_ids:
        edges = await list_edges(bot_id=bot_id, group_id=scope_gid, limit=200)
        if not edges:
            continue
        entities = await list_entities(bot_id=bot_id, group_id=scope_gid, limit=200)
        entity_meta: dict[str, dict[str, object]] = {}
        for entity in entities:
            entity_id = str(entity.get("id") or entity.get("entity_id") or "")
            if not entity_id:
                continue
            tags = [str(tag).strip() for tag in entity.get("tags") or [] if str(tag).strip()][:8]
            aliases = [str(alias).strip() for alias in entity.get("aliases") or [] if str(alias).strip()][:8]
            entity_meta[entity_id] = {
                "name": str(entity.get("name") or "").strip(),
                "summary": str(entity.get("summary") or "").strip(),
                "tags": tags,
                "aliases": aliases,
            }
        for edge in edges:
            fact = str(edge.get("fact") or "").strip()
            if not fact:
                continue
            source_id = str(edge.get("source_entity_id") or "")
            target_id = str(edge.get("target_entity_id") or "")
            source_meta = entity_meta.get(source_id, {})
            target_meta = entity_meta.get(target_id, {})
            source_name = str(source_meta.get("name") or "")
            target_name = str(target_meta.get("name") or "")
            entity_text = " ".join(
                part
                for meta in (source_meta, target_meta)
                for part in (
                    str(meta.get("summary") or ""),
                    " ".join(str(tag) for tag in meta.get("tags") or []),
                    " ".join(str(alias) for alias in meta.get("aliases") or []),
                )
                if part
            )
            keywords = ",".join(part for part in (source_name, target_name, fact, entity_text) if part)
            base_score = memory_relevance_score(query, keywords=keywords, content=f"{fact} {entity_text}".strip())
            if base_score <= 0:
                continue
            if await _edge_episode_sources_expired(edge, bot_id=bot_id, now=now):
                edge_id = int(edge.get("edge_id") or 0)
                if edge_id > 0:
                    await soft_delete_edge(edge_id, bot_id=bot_id)
                continue
            mention_count = int(edge.get("mention_count") or 1)
            weight = float(edge.get("weight") or 1.0)
            confidence = max(0.0, min(1.0, weight))
            decay = memory_time_decay_factor(
                int(edge.get("updated_at") or 0),
                half_life_days=half_life,
                min_importance=min_importance,
                importance=confidence,
                now=now,
            )
            mention_bonus = min(6, max(0, mention_count - 1))
            score = round((base_score + mention_bonus) * (0.75 + 0.25 * confidence) * decay)
            if score <= 0:
                continue
            content = (
                f"{fact}（{source_name}→{target_name}）"
                if source_name and target_name and source_name != target_name
                else fact
            )
            candidates.append({
                "content": content,
                "score": int(score),
                "confidence": confidence,
                "source": "memory_graph",
                "bot_id": int(bot_id),
                "group_id": int(scope_gid),
                "visibility": "group" if int(scope_gid) > 0 else "private",
                "graph_edge_id": edge.get("edge_id"),
                "mention_count": mention_count,
                "weight": weight,
                "updated_at": int(edge.get("updated_at") or 0),
            })
    candidates.sort(
        key=lambda item: (
            int(item.get("score") or 0),
            int(item.get("mention_count") or 1),
            float(item.get("weight") or 1.0),
            int(item.get("updated_at") or 0),
        ),
        reverse=True,
    )
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in candidates:
        content = str(item.get("content") or "").strip()
        if not content or content in seen:
            continue
        seen.add(content)
        out.append(item)
        if len(out) >= max_limit:
            break
    return out


async def invalidate_edges_for_fact(
    *,
    bot_id: int,
    group_id: int | None,
    content: str,
    limit: int = 500,
) -> int:
    """人物事实更正/遗忘后，失效当前 scope 中引用旧事实的图谱边。"""
    needle = "".join(str(content or "").casefold().split())
    if len(needle) < 2 or not is_memory_graph_store_available():
        return 0
    edges = await list_edges(bot_id=bot_id, group_id=group_id, limit=limit)
    invalidated = 0
    for edge in edges:
        fact = "".join(str(edge.get("fact") or "").casefold().split())
        if not fact:
            continue
        if needle in fact or (len(fact) >= 4 and fact in needle):
            edge_id = int(edge.get("edge_id") or 0)
            if edge_id > 0 and await soft_delete_edge(edge_id, bot_id=bot_id):
                invalidated += 1
    return invalidated


async def search_memory_graph(
    *,
    bot_id: int,
    group_id: int | None = None,
    query: str,
    limit: int = 30,
) -> dict[str, Any]:
    needle = str(query or "").strip()
    if not needle:
        return {"query": "", "episodes": [], "entities": [], "categories": [], "edges": [], "count": 0}
    max_limit = max(1, min(int(limit), 50))
    episodes = await list_episodes(bot_id=bot_id, group_id=group_id, query=needle, limit=max_limit)
    entities = await list_entities(bot_id=bot_id, group_id=group_id, query=needle, limit=max_limit)
    categories = await list_categories(bot_id=bot_id, group_id=group_id, query=needle, limit=max_limit)
    edges = await list_edges(bot_id=bot_id, group_id=group_id, limit=200)
    cf = needle.casefold()
    edge_hits = [e for e in edges if cf in str(e.get("fact") or "").casefold()][:max_limit]
    return {
        "query": needle,
        "episodes": episodes,
        "entities": entities,
        "categories": categories,
        "edges": edge_hits,
        "count": len(episodes) + len(entities) + len(categories) + len(edge_hits),
    }

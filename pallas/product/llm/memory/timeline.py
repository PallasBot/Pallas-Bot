"""记忆变更与当前状态的统一时间线。"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Any

from nonebot import logger

from pallas.core.foundation.fs_lock import atomic_write_text, interprocess_file_lock


def _event_path():
    from pallas.product.llm.memory.ops import _data_dir

    return _data_dir() / "memory_events.json"


def _read_events() -> list[dict[str, Any]]:
    path = _event_path()
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("Memory event JSON could not be read from path [{}]: [{}]", path, exc)
        return []
    items = raw.get("items") if isinstance(raw, dict) else None
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _write_events(items: list[dict[str, Any]]) -> None:
    path = _event_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps({"items": items[:600]}, ensure_ascii=False, indent=2) + "\n")


def record_memory_event(
    *,
    bot_id: int,
    group_id: int | None,
    category: str,
    action: str,
    title: str,
    summary: str = "",
    metadata: dict[str, Any] | None = None,
    timestamp: int | None = None,
) -> None:
    if int(bot_id) <= 0 or not title.strip():
        return
    path = _event_path()
    event = {
        "id": f"event:{uuid.uuid4().hex}",
        "source": "audit",
        "category": str(category or "memory"),
        "action": str(action or "updated"),
        "bot_id": int(bot_id),
        "group_id": int(group_id or 0),
        "title": str(title).strip()[:240],
        "summary": str(summary or "").strip()[:600],
        "time": int(timestamp or time.time()),
        "metadata": dict(metadata or {}),
    }
    try:
        with interprocess_file_lock(path.with_suffix(".lock")):
            items = _read_events()
            items.insert(0, event)
            _write_events(items)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Memory timeline event could not be saved for category [{}]: [{}]", category, exc)


def _matches(event: dict[str, Any], *, bot_id: int, group_id: int | None, category: str, query: str) -> bool:
    if int(event.get("bot_id") or 0) != int(bot_id):
        return False
    if group_id is not None and int(event.get("group_id") or 0) not in {0, int(group_id)}:
        return False
    if category and str(event.get("category") or "") != category:
        return False
    needle = str(query or "").strip().casefold()
    if needle:
        haystack = f"{event.get('title') or ''} {event.get('summary') or ''} {event.get('action') or ''}".casefold()
        if needle not in haystack:
            return False
    return True


def _source_label(source: object) -> str:
    from pallas.product.llm.memory.retrieve import canonical_memory_source

    return canonical_memory_source(source or "")


def _memory_events(entries: list[dict[str, Any]], *, bot_id: int) -> list[dict[str, Any]]:
    out = []
    for entry in entries:
        updated = int(entry.get("updated_at") or entry.get("created_at") or 0)
        created = int(entry.get("created_at") or 0)
        content = str(entry.get("content") or "").strip()
        if not content:
            continue
        out.append({
            "id": f"memory:{int(entry.get('id') or 0)}:{updated}",
            "source": "state",
            "category": "memory",
            "action": "updated" if created and updated > created + 1 else "created",
            "bot_id": int(entry.get("bot_id") or bot_id),
            "group_id": int(entry.get("group_id") or 0),
            "title": content[:160],
            "summary": content,
            "time": updated or created,
            "metadata": {
                "entry_id": int(entry.get("id") or 0),
                "source": _source_label(entry.get("source")),
                "keywords": str(entry.get("keywords") or ""),
                "confidence": float(entry.get("confidence") or 0.5),
                "importance": float(entry.get("importance") or 0.5),
            },
        })
    return out


def _observation_events(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for row in rows:
        status = str(row.get("status") or "pending")
        if status == "forgotten":
            continue
        updated = int(row.get("updated") or row.get("created") or 0)
        out.append({
            "id": f"observation:{row.get('id')}:{updated}",
            "source": "state",
            "category": "observation",
            "action": status,
            "bot_id": 0,
            "group_id": 0,
            "title": str(row.get("content") or "")[:160],
            "summary": str(row.get("content") or ""),
            "time": updated,
            "metadata": {
                "observation_id": str(row.get("id") or ""),
                "kind": str(row.get("kind") or ""),
                "user_id": int(row.get("user") or 0),
                "count": int(row.get("count") or 0),
                "confidence": float(row.get("confidence") or 0),
                "evidence": row.get("evidence") or [],
            },
        })
    return out


def _person_events(items: list[Any], *, bot_id: int) -> list[dict[str, Any]]:
    out = []
    for fact in items:
        status = str(getattr(fact, "status", "active") or "active")
        if status == "forgotten":
            continue
        out.append({
            "id": f"person:{getattr(fact, 'fact_id', '')}:{int(getattr(fact, 'updated_at', 0) or 0)}",
            "source": "state",
            "category": "person",
            "action": status,
            "bot_id": int(getattr(fact, "bot_id", bot_id) or bot_id),
            "group_id": int(getattr(fact, "group_id", 0) or 0),
            "title": str(getattr(fact, "content", "") or "")[:160],
            "summary": str(getattr(fact, "content", "") or ""),
            "time": int(getattr(fact, "updated_at", 0) or getattr(fact, "created_at", 0) or 0),
            "metadata": {
                "fact_id": str(getattr(fact, "fact_id", "") or ""),
                "user_id": int(getattr(fact, "user_id", 0) or 0),
                "source": str(getattr(fact, "source", "") or "manual"),
                "scope": str(getattr(fact, "scope", "") or "group"),
            },
        })
    return out


def _relationship_events(notes: list[dict[str, Any]], *, bot_id: int) -> list[dict[str, Any]]:
    out = []
    for note in notes:
        content = str(note.get("content") or "").strip()
        if not content:
            continue
        updated = int(note.get("updated_at") or note.get("created_at") or 0)
        out.append({
            "id": f"relationship:{int(note.get('id') or 0)}:{updated}",
            "source": "state",
            "category": "relationship",
            "action": "updated",
            "bot_id": int(note.get("bot_id") or bot_id),
            "group_id": int(note.get("group_id") or 0),
            "title": content[:160],
            "summary": content,
            "time": updated,
            "metadata": {
                "note_id": int(note.get("id") or 0),
                "user_id": int(note.get("user_id") or 0),
                "source": str(note.get("source") or "auto"),
                "affinity": float(note.get("affinity") or 0),
            },
        })
    return out


def _summary_events(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for row in rows:
        body = str(row.get("summary") or "").strip()
        if not body:
            continue
        out.append({
            "id": f"summary:{row.get('message_id') or ''}:{int(row.get('created_at') or 0)}",
            "source": "state",
            "category": "summary",
            "action": "summarized",
            "bot_id": int(row.get("bot_id") or 0),
            "group_id": int(row.get("group_id") or 0),
            "title": body[:160],
            "summary": body,
            "time": int(row.get("created_at") or 0),
            "metadata": {
                "user_id": int(row.get("user_id") or 0),
                "message_id": str(row.get("message_id") or ""),
            },
        })
    return out


def _preference_events(items: list[dict[str, Any]], *, bot_id: int) -> list[dict[str, Any]]:
    out = []
    for item in items:
        rule = str(item.get("rule") or "").strip()
        if not rule:
            continue
        updated = int(item.get("updated_at") or item.get("created_at") or 0)
        out.append({
            "id": f"preference:{item.get('id') or ''}:{updated}",
            "source": "state",
            "category": "preference",
            "action": "updated",
            "bot_id": int(item.get("bot_id") or bot_id),
            "group_id": int(item.get("group_id") or 0),
            "title": rule[:160],
            "summary": rule,
            "time": updated,
            "metadata": {
                "preference_id": str(item.get("id") or ""),
                "polarity": str(item.get("polarity") or "do"),
                "is_active": bool(item.get("is_active", True)),
                "context": str(item.get("context") or ""),
            },
        })
    return out


async def _collect_state_events(*, bot_id: int, group_id: int | None) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    from pallas.product.llm.memory import ops, person_facts, relationship_store
    from pallas.product.llm.memory.mid_term import list_mid_term_summaries
    from pallas.product.llm.memory.observation import records
    from pallas.product.llm.memory.store import list_memory_entries

    try:
        entries = await list_memory_entries(int(bot_id), group_id, limit=200)
        events.extend(_memory_events(entries, bot_id=int(bot_id)))
    except Exception as exc:  # noqa: BLE001
        logger.debug("Memory timeline entry read failed: [{}]", exc)
    try:
        facts = await asyncio.to_thread(
            person_facts.list_person_facts,
            bot_id=int(bot_id),
            group_id=group_id,
            status=None,
            limit=500,
        )
        events.extend(_person_events(facts, bot_id=int(bot_id)))
    except Exception as exc:  # noqa: BLE001
        logger.debug("Memory timeline person read failed: [{}]", exc)
    if group_id is not None:
        try:
            rows = await asyncio.to_thread(records, (int(bot_id), int(group_id)))
            for row in _observation_events(rows):
                row["bot_id"] = int(bot_id)
                row["group_id"] = int(group_id)
                events.append(row)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Memory timeline observation read failed: [{}]", exc)
    try:
        if relationship_store.is_relationship_store_available():
            notes = await relationship_store.list_relationship_notes(int(bot_id), group_id, limit=200)
            events.extend(_relationship_events(notes, bot_id=int(bot_id)))
    except Exception as exc:  # noqa: BLE001
        logger.debug("Memory timeline relationship read failed: [{}]", exc)
    try:
        summaries = await list_mid_term_summaries(bot_id=int(bot_id), group_id=group_id, limit=50)
        events.extend(_summary_events(summaries))
    except Exception as exc:  # noqa: BLE001
        logger.debug("Memory timeline summary read failed: [{}]", exc)
    try:
        prefs = ops.list_memory_preferences(bot_id=int(bot_id), group_id=None, limit=100)
        if group_id is not None:
            prefs = [item for item in prefs if int(item.get("group_id") or 0) in {0, int(group_id)}]
        events.extend(_preference_events(prefs, bot_id=int(bot_id)))
    except Exception as exc:  # noqa: BLE001
        logger.debug("Memory timeline preference read failed: [{}]", exc)
    return events


async def build_memory_timeline(
    *,
    bot_id: int,
    group_id: int | None = None,
    category: str = "",
    query: str = "",
    limit: int = 100,
    changes_only: bool = False,
) -> dict[str, Any]:
    events = [] if changes_only else await _collect_state_events(bot_id=bot_id, group_id=group_id)
    events.extend(_read_events())

    filtered = [
        event
        for event in events
        if _matches(event, bot_id=int(bot_id), group_id=group_id, category=category, query=query)
    ]
    filtered.sort(key=lambda item: int(item.get("time") or 0), reverse=True)
    max_limit = max(1, min(int(limit), 300))
    items = filtered[:max_limit]
    return {
        "items": items,
        "count": len(items),
        "limit": max_limit,
        **({"changes_only": True} if changes_only else {}),
    }

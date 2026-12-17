"""记忆条目回收站：删除前归档，可恢复或彻底清除。"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

from nonebot import logger

from pallas.core.foundation.fs_lock import atomic_write_text, interprocess_file_lock

_MAX_ITEMS = 2000


def _trash_path():
    from pallas.product.llm.memory.ops import _data_dir

    return _data_dir() / "memory_trash.json"


def _read_items() -> list[dict[str, Any]]:
    path = _trash_path()
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("Memory trash JSON could not be read from path [{}]: [{}]", path, exc)
        return []
    items = raw.get("items") if isinstance(raw, dict) else None
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _write_items(items: list[dict[str, Any]]) -> None:
    path = _trash_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps({"items": items[:_MAX_ITEMS]}, ensure_ascii=False, indent=2) + "\n")


def archive_memory_entries(entries: list[dict[str, Any]], *, reason: str = "delete") -> None:
    if not entries:
        return
    path = _trash_path()
    with interprocess_file_lock(path.with_suffix(".lock")):
        items = _read_items()
        now = int(time.time())
        for entry in entries:
            items.insert(
                0,
                {
                    "trash_id": uuid.uuid4().hex,
                    "kind": "memory_entry",
                    "reason": reason,
                    "deleted_at": now,
                    "entry": {
                        "id": entry.get("id"),
                        "bot_id": int(entry.get("bot_id") or 0),
                        "group_id": int(entry.get("group_id") or 0),
                        "content": str(entry.get("content") or ""),
                        "source": str(entry.get("source") or "teach"),
                        "keywords": str(entry.get("keywords") or ""),
                        "importance": float(entry.get("importance") or 0.5),
                        "confidence": float(entry.get("confidence") or 0.5),
                        "expires_at": int(entry.get("expires_at") or 0),
                        "visibility": str(entry.get("visibility") or ""),
                    },
                },
            )
        _write_items(items)


def list_memory_trash(bot_id: int, group_id: int | None = None) -> list[dict[str, Any]]:
    items = []
    for item in _read_items():
        entry = item.get("entry") if isinstance(item.get("entry"), dict) else {}
        if int(entry.get("bot_id") or 0) != int(bot_id):
            continue
        if group_id is not None and int(entry.get("group_id") or 0) != int(group_id):
            continue
        items.append(item)
    return items


def purge_memory_trash(trash_id: str, *, bot_id: int | None = None) -> bool:
    path = _trash_path()
    with interprocess_file_lock(path.with_suffix(".lock")):
        items = _read_items()
        kept: list[dict[str, Any]] = []
        removed = False
        for item in items:
            entry = item.get("entry") if isinstance(item.get("entry"), dict) else {}
            if (
                not removed
                and str(item.get("trash_id") or "") == trash_id
                and (bot_id is None or int(entry.get("bot_id") or 0) == int(bot_id))
            ):
                removed = True
                continue
            kept.append(item)
        if removed:
            _write_items(kept)
        return removed


async def restore_memory_trash(trash_id: str, *, bot_id: int | None = None) -> dict[str, Any] | None:
    path = _trash_path()
    with interprocess_file_lock(path.with_suffix(".lock")):
        items = _read_items()
        target = next(
            (
                item
                for item in items
                if str(item.get("trash_id") or "") == trash_id
                and (bot_id is None or int((item.get("entry") or {}).get("bot_id") or 0) == int(bot_id))
            ),
            None,
        )
        if target is not None:
            _write_items([item for item in items if item is not target])
    if target is None:
        return None
    entry = target.get("entry") if isinstance(target.get("entry"), dict) else {}
    from pallas.product.llm.memory.store import save_memory_entry

    ok = await save_memory_entry(
        int(entry.get("bot_id") or 0),
        int(entry.get("group_id") or 0) or None,
        str(entry.get("content") or ""),
        source=str(entry.get("source") or "teach"),
        importance=float(entry.get("importance") or 0.5),
        confidence=float(entry.get("confidence") or 0.5),
        expires_at=int(entry.get("expires_at") or 0),
        visibility=str(entry.get("visibility") or "") or None,
    )
    if not ok:
        archive_memory_entries([entry], reason="restore_failed")
        return None
    return {"trash_id": trash_id, "restored": True, "entry": entry}

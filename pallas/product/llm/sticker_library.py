"""持久表情库：元数据入库，图片二进制落本地文件。"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from nonebot import logger

from pallas.core.foundation.db.sticker_library_blob_store import (
    delete_sticker_library_blob,
    read_sticker_library_blob,
    write_sticker_library_blob,
)
from pallas.product.llm.sticker_labels import StickerSemanticLabel, content_hash_for_bytes
from pallas.product.llm.sticker_selector import (
    StickerCandidate,
    rank_sticker_candidates,
    select_sticker_candidate,
)

if TYPE_CHECKING:
    from collections.abc import Collection

_CONTENT_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
MAX_STICKER_BYTES = 2 * 1024 * 1024


def sticker_library_repository():
    from pallas.core.foundation.db import make_sticker_library_repository

    return make_sticker_library_repository()


def _default_max_items() -> int:
    try:
        from pallas.product.llm.config import get_llm_config

        return max(20, int(getattr(get_llm_config(), "llm_sticker_library_max_items", 300) or 300))
    except Exception:
        return 300


def _label_json(label: StickerSemanticLabel | None) -> dict[str, Any] | None:
    return label.model_dump(mode="json") if label is not None else None


def record_label(record: dict[str, Any] | None) -> StickerSemanticLabel | None:
    raw = (record or {}).get("label_json")
    if not isinstance(raw, dict):
        return None
    try:
        return StickerSemanticLabel.model_validate(raw)
    except Exception:
        return None


def _eviction_records(records: list[dict[str, Any]], count: int) -> list[dict[str, Any]]:
    candidates = [record for record in records if str(record.get("source") or "") != "manual"]
    candidates.sort(
        key=lambda record: (
            int(record.get("use_count") or 0),
            int(record.get("last_used_at") or 0),
            int(record.get("created_at") or 0),
        )
    )
    return candidates[: max(0, int(count))]


async def add_sticker(
    content: bytes,
    *,
    source: str = "auto",
    label: StickerSemanticLabel | None = None,
    group_id: int = 0,
    user_id: int = 0,
    max_items: int | None = None,
) -> dict[str, Any] | None:
    """保存一张表情到持久库；重复内容合并标签与来源，满额时淘汰冷门自动条目。"""
    if not content or len(content) > MAX_STICKER_BYTES:
        return None
    content_hash = content_hash_for_bytes(content)
    try:
        await asyncio.to_thread(write_sticker_library_blob, content_hash, content)
    except OSError:
        return None
    repo = sticker_library_repository()
    existing = await repo.get(content_hash)
    now = int(time.time())
    if existing is None:
        records = await repo.list_all()
        cap = max(20, int(max_items)) if max_items is not None else _default_max_items()
        if len(records) >= cap:
            needed = len(records) - cap + 1
            evicted = _eviction_records(records, needed)
            if len(evicted) < needed:
                await asyncio.to_thread(delete_sticker_library_blob, content_hash)
                return None
            for old_record in evicted:
                old_hash = str(old_record.get("content_hash") or "")
                await repo.remove(old_hash)
                await asyncio.to_thread(delete_sticker_library_blob, old_hash)
        record = {
            "content_hash": content_hash,
            "source": str(source or "auto")[:32],
            "created_at": now,
            "updated_at": now,
            "use_count": 0,
            "last_used_at": 0,
            "last_group_id": 0,
            "source_group_id": int(group_id or 0),
            "source_user_id": int(user_id or 0),
            "enabled": True,
            "label_json": _label_json(label),
        }
        return await repo.upsert(record)
    updated = dict(existing)
    updated["updated_at"] = now
    if str(source or "") == "manual":
        updated["source"] = "manual"
        updated["enabled"] = True
    if label is not None:
        updated["label_json"] = _label_json(label)
    if group_id and not updated.get("source_group_id"):
        updated["source_group_id"] = int(group_id)
    if user_id and not updated.get("source_user_id"):
        updated["source_user_id"] = int(user_id)
    return await repo.upsert(updated)


async def update_sticker_label(content_hash: str, label: StickerSemanticLabel) -> bool:
    if not _CONTENT_HASH_RE.fullmatch(str(content_hash or "")):
        return False
    repo = sticker_library_repository()
    existing = await repo.get(content_hash)
    if existing is None:
        return False
    updated = dict(existing)
    updated["label_json"] = _label_json(label)
    updated["updated_at"] = int(time.time())
    await repo.upsert(updated)
    return True


async def mark_sticker_used(content_hash: str, *, group_id: int = 0, user_id: int = 0) -> bool:
    if not _CONTENT_HASH_RE.fullmatch(str(content_hash or "")):
        return False
    return await sticker_library_repository().mark_used(
        content_hash,
        group_id=int(group_id or 0),
        user_id=int(user_id or 0),
        now=int(time.time()),
    )


async def remove_sticker(content_hash: str) -> bool:
    if not _CONTENT_HASH_RE.fullmatch(str(content_hash or "")):
        return False
    removed = await sticker_library_repository().remove(content_hash)
    if removed:
        await asyncio.to_thread(delete_sticker_library_blob, content_hash)
    return removed


async def get_sticker(content_hash: str) -> dict[str, Any] | None:
    key = str(content_hash or "").strip()
    if not _CONTENT_HASH_RE.fullmatch(key):
        return None
    return await sticker_library_repository().get(key)


async def find_sticker_by_id(identifier: str) -> dict[str, Any] | None:
    raw = str(identifier or "").strip().lower()
    if len(raw) < 6 or any(ch not in "0123456789abcdef" for ch in raw):
        return None
    repo = sticker_library_repository()
    if _CONTENT_HASH_RE.fullmatch(raw):
        existing = await repo.get(raw)
        if existing is not None:
            return existing
    matches = [record for record in await repo.list_all() if str(record.get("content_hash") or "").startswith(raw)]
    return matches[0] if len(matches) == 1 else None


async def list_stickers() -> list[dict[str, Any]]:
    records = await sticker_library_repository().list_all()
    records.sort(key=lambda record: (-int(record.get("created_at") or 0), str(record.get("content_hash") or "")))
    return records


async def read_sticker_bytes(content_hash: str) -> bytes | None:
    key = str(content_hash or "").strip()
    if not _CONTENT_HASH_RE.fullmatch(key):
        return None
    try:
        content = await asyncio.to_thread(read_sticker_library_blob, key)
    except OSError:
        return None
    if not content or content_hash_for_bytes(content) != key:
        return None
    return content


async def library_stats() -> dict[str, Any]:
    records = await list_stickers()
    sticker_count = 0
    labeled_count = 0
    for record in records:
        label = record_label(record)
        if label is not None:
            labeled_count += 1
            if label.is_sticker:
                sticker_count += 1
    return {
        "total": len(records),
        "sticker": sticker_count,
        "labeled": labeled_count,
        "enabled": sum(1 for record in records if record.get("enabled", True)),
    }


def describe_sticker_record(record: dict[str, Any]) -> dict[str, Any]:
    label = record_label(record)
    return {
        "sticker_id": str(record.get("content_hash") or "")[:12],
        "content_hash": str(record.get("content_hash") or ""),
        "caption": label.caption if label is not None else "",
        "emotions": list(label.emotions) if label is not None else [],
        "actions": list(label.actions) if label is not None else [],
        "tones": list(label.tones) if label is not None else [],
        "usage": list(label.usage) if label is not None else [],
        "avoid": list(label.avoid) if label is not None else [],
        "use_count": int(record.get("use_count") or 0),
        "source": str(record.get("source") or ""),
        "created_at": int(record.get("created_at") or 0),
    }


@dataclass(frozen=True)
class LibraryStickerPick:
    record: dict[str, Any]
    label: StickerSemanticLabel
    score: float

    @property
    def content_hash(self) -> str:
        return str(self.record.get("content_hash") or "")


async def _query_embedding_if_needed(
    intent: str,
    labels: dict[str, StickerSemanticLabel],
) -> tuple[list[float] | None, str]:
    if not any(label.embedding for label in labels.values()):
        return None, ""
    try:
        from pallas.product.llm.config import get_llm_config
        from pallas.product.llm.knowledge.embedding_client import (
            EMBEDDING_QUERY_TIMEOUT_SEC,
            fetch_embeddings_sync,
            resolved_embedding_model_name,
        )
        from pallas.product.llm.knowledge.vector_backend import vector_retrieve_mode
        from pallas.product.llm.sticker_selector import sticker_intent_embedding_text

        cfg = get_llm_config()
        if vector_retrieve_mode(cfg) == "keyword":
            return None, ""
        text = sticker_intent_embedding_text(intent)
        if not text:
            return None, ""
        vectors = await asyncio.to_thread(
            fetch_embeddings_sync,
            [text],
            cfg=cfg,
            timeout_sec=EMBEDDING_QUERY_TIMEOUT_SEC,
            fallback_stub=False,
        )
        if vectors and len(vectors) == 1:
            return [float(value) for value in vectors[0]], resolved_embedding_model_name(cfg)
    except Exception as exc:
        logger.debug("sticker library semantic embedding skipped: [{}]", type(exc).__name__)
    return None, ""


async def rank_library_stickers(
    intent: str,
    *,
    recent_hashes: Collection[str] = (),
    records: list[dict[str, Any]] | None = None,
):
    items = records if records is not None else await list_stickers()
    labels: dict[str, StickerSemanticLabel] = {}
    records_by_hash: dict[str, dict[str, Any]] = {}
    for record in items:
        content_hash = str(record.get("content_hash") or "")
        if not _CONTENT_HASH_RE.fullmatch(content_hash) or not bool(record.get("enabled", True)):
            continue
        label = record_label(record)
        if label is None or not label.is_sticker:
            continue
        labels[content_hash] = label
        records_by_hash[content_hash] = record
    if not labels:
        return (), {}, {}
    candidates = [StickerCandidate(content_hash, content_hash) for content_hash in labels]
    query_embedding, embedding_model = await _query_embedding_if_needed(intent, labels)
    ranked = rank_sticker_candidates(
        intent,
        candidates,
        labels,
        recent_hashes,
        query_embedding=query_embedding,
        embedding_model=embedding_model,
    )
    return ranked, labels, records_by_hash


async def select_library_sticker(
    intent: str,
    *,
    recent_hashes: Collection[str] = (),
    records: list[dict[str, Any]] | None = None,
    rng=None,
) -> LibraryStickerPick | None:
    ranked, labels, records_by_hash = await rank_library_stickers(
        intent,
        recent_hashes=recent_hashes,
        records=records,
    )
    if not ranked:
        return None
    adjusted = []
    for item in ranked:
        record = records_by_hash.get(item.content_hash) or {}
        use_penalty = min(int(record.get("use_count") or 0), 20) * 0.75
        adjusted.append(replace(item, score=item.score - use_penalty))
    selected = select_sticker_candidate(intent, adjusted, rng=rng)
    if selected is None:
        return None
    return LibraryStickerPick(
        record=records_by_hash[selected.content_hash],
        label=labels[selected.content_hash],
        score=selected.score,
    )


async def search_library_stickers(query: str, *, limit: int = 8) -> list[dict[str, Any]]:
    needle = str(query or "").strip().casefold()
    tokens = [token for token in re.split(r"[\s,，。！？!?、;；:：]+", needle) if token]
    scored: list[tuple[int, dict[str, Any]]] = []
    for record in await list_stickers():
        label = record_label(record)
        if label is None or not label.is_sticker or not bool(record.get("enabled", True)):
            continue
        haystack = " ".join([
            label.caption,
            *label.emotions,
            *label.actions,
            *label.tones,
            *label.usage,
        ]).casefold()
        score = 0
        if not needle:
            score = 1
        else:
            if needle in haystack:
                score += 20
            for token in tokens:
                if len(token) >= 2 and token in haystack:
                    score += 4
        if score <= 0:
            continue
        scored.append((score, describe_sticker_record(record)))
    scored.sort(
        key=lambda pair: (
            -pair[0],
            -int(pair[1].get("use_count") or 0),
            -int(pair[1].get("created_at") or 0),
            str(pair[1].get("content_hash") or ""),
        )
    )
    return [item for _score, item in scored[: max(1, min(int(limit), 20))]]


async def collect_sticker_bytes(
    content: bytes,
    *,
    source: str = "manual",
    group_id: int = 0,
    user_id: int = 0,
    label: StickerSemanticLabel | None = None,
) -> dict[str, Any] | None:
    if not content or len(content) > MAX_STICKER_BYTES:
        return None
    content_hash = content_hash_for_bytes(content)
    if label is None:
        try:
            from pallas.core.foundation.db import make_sticker_label_repository

            label = await make_sticker_label_repository().get(content_hash)
        except Exception:
            label = None
    record = await add_sticker(
        content,
        source=source,
        label=label,
        group_id=group_id,
        user_id=user_id,
    )
    if record is None:
        return None
    if label is None:
        try:
            from pallas.product.llm.sticker_label_jobs import (
                StickerLabelSource,
                enqueue_sticker_label_candidate,
            )

            label_source = (
                StickerLabelSource.MANUAL_STICKER if source == "manual" else StickerLabelSource.FOLLOWUP_CANDIDATE
            )
            await enqueue_sticker_label_candidate(
                cache_key=content_hash,
                content=content,
                source=label_source,
            )
        except Exception as exc:
            logger.debug("sticker library label enqueue skipped: [{}]", type(exc).__name__)
    return record


async def bootstrap_sticker_library_from_existing(*, limit: int = 200) -> dict[str, int]:
    try:
        from pallas.product.llm.config import get_llm_config

        cfg = get_llm_config()
        existing = await list_stickers()
        if not bool(getattr(cfg, "llm_sticker_library_enabled", True)):
            return {"added": 0, "existing": len(existing)}
        if not bool(getattr(cfg, "llm_sticker_library_auto_collect", True)):
            return {"added": 0, "existing": len(existing)}
    except Exception:
        return {"added": 0, "existing": 0}
    if existing:
        return {"added": 0, "existing": len(existing)}
    try:
        from pallas.core.foundation.db import make_sticker_label_repository
        from pallas.product.llm.sticker_label_jobs import (
            STICKER_LABEL_MIN_CONFIDENCE,
            STICKER_LABEL_PROMPT_VERSION,
        )

        labels = await make_sticker_label_repository().list_labels(
            status="sticker",
            limit=max(1, min(int(limit), 1000)),
            min_confidence=STICKER_LABEL_MIN_CONFIDENCE,
            current_prompt_version=STICKER_LABEL_PROMPT_VERSION,
        )
    except Exception as exc:
        logger.debug("sticker library bootstrap skipped: [{}]", type(exc).__name__)
        return {"added": 0, "existing": 0}
    if not labels:
        return {"added": 0, "existing": 0}
    from pallas.core.shared.utils.media_cache import get_image_by_content_hash

    added = 0
    for label in labels:
        if not label.is_sticker:
            continue
        try:
            content = await get_image_by_content_hash(label.content_hash)
        except Exception:
            content = None
        if not content:
            continue
        record = await add_sticker(content, source="bootstrap", label=label)
        if record is not None:
            added += 1
    if added:
        logger.info("Sticker library bootstrapped [{}] stickers from existing labels", added)
    return {"added": added, "existing": len(existing)}


async def send_library_sticker_image(
    bot: Any,
    group_id: int,
    bot_id: int,
    content_hash: str,
    *,
    llm_origin: bool = False,
    cooldown_sec: int | None = None,
) -> bool:
    from pallas.product.llm.config import get_llm_config

    cfg = get_llm_config()
    if not bool(getattr(cfg, "llm_chat_sticker_enabled", False)):
        return False
    if not bool(getattr(cfg, "llm_sticker_library_enabled", True)):
        return False
    if llm_origin:
        from pallas.product.llm.sticker_followup import llm_sticker_followup_gate_reason

        if await llm_sticker_followup_gate_reason(int(bot_id), int(group_id)):
            return False
    content = await read_sticker_bytes(content_hash)
    if not content:
        return False
    from pallas.product.llm.sticker_followup import (
        llm_sticker_followup_gate_reason,
        note_repeater_image_sent,
        should_send_repeater_image,
    )

    resolved_cooldown = int(
        cooldown_sec if cooldown_sec is not None else getattr(cfg, "llm_chat_sticker_cooldown_sec", 90)
    )
    if not should_send_repeater_image(int(group_id), content_hash, cooldown_sec=resolved_cooldown):
        return False
    if llm_origin and await llm_sticker_followup_gate_reason(int(bot_id), int(group_id)):
        return False
    from nonebot.adapters.onebot.v11 import MessageSegment

    from pallas.product.llm.delivery import prepare_sticker_image

    prepared = prepare_sticker_image(content)
    try:
        await bot.call_api(
            "send_group_msg",
            message=MessageSegment.image(prepared),
            group_id=int(group_id),
        )
    except Exception as exc:
        logger.debug(
            "Library sticker delivery skipped for group [{}]: [{}]",
            int(group_id),
            type(exc).__name__,
        )
        return False
    await mark_sticker_used(content_hash, group_id=int(group_id))
    note_repeater_image_sent(int(group_id), content_hash, content_hash=content_hash)
    return True

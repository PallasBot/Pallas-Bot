"""图片记忆：按群与内容哈希保存同图描述，供视觉上下文复用。

存储位于 ``data/pb_webui/pallas_llm/image_memory.json``（遵守 ``PALLAS_DATA_DIR``），
按文件元数据缓存；读取异常时按无记忆降级。只记录描述文本，不复制图片二进制。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from nonebot import logger

from pallas.core.foundation.fs_lock import atomic_write_text, interprocess_file_lock
from pallas.core.foundation.logging import log_rate_limited
from pallas.core.foundation.paths import plugin_data_dir
from pallas.product.persona.prompt_guard import sanitize_prompt_block

MAX_IMAGE_MEMORY_RECORDS = 5000
MAX_OBSERVATIONS_PER_IMAGE = 6
IMAGE_MEMORY_RETENTION_DAYS = 180

_store_lock = threading.Lock()
_cache_signature: tuple[str, int, int, int] | None = None
_cache_items: tuple[dict[str, Any], ...] = ()


def image_memory_path() -> Path:
    override = str(os.environ.get("PALLAS_IMAGE_MEMORY_PATH") or "").strip()
    if override:
        return Path(override)
    env_dir = str(os.environ.get("PALLAS_DATA_DIR") or "").strip()
    root = Path(env_dir) / "pallas_llm" if env_dir else plugin_data_dir("pb_webui", create=True) / "pallas_llm"
    root.mkdir(parents=True, exist_ok=True)
    return root / "image_memory.json"


def clear_image_memory_cache_for_tests() -> None:
    global _cache_signature, _cache_items
    with _store_lock:
        _cache_signature = None
        _cache_items = ()


def image_hash_from_data_uri(data_uri: str) -> str | None:
    raw = str(data_uri or "").strip()
    if not raw.startswith("data:") or "," not in raw:
        return None
    encoded = raw.split(",", 1)[1].strip()
    if not encoded:
        return None
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, TypeError):
        return None
    if not data:
        return None
    return hashlib.sha256(data).hexdigest()


def _read_items_strict(path: Path) -> list[dict[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        if os.path.lexists(path):
            raise ValueError("图片记忆存储目标缺失") from None
        return []
    if not text.strip():
        return []
    try:
        raw = json.loads(text)
    except (OSError, ValueError) as exc:
        raise ValueError(f"图片记忆存储 JSON 无法解析：{exc}") from exc
    items = raw.get("items") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        raise ValueError("图片记忆存储结构无效")
    out: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            group_id = int(item.get("group_id") or 0)
            content_hash = str(item.get("content_hash") or "").strip()
        except (TypeError, ValueError):
            continue
        observations = item.get("observations")
        if group_id <= 0 or not content_hash or not isinstance(observations, list):
            continue
        cleaned = []
        for obs in observations:
            if not isinstance(obs, dict):
                continue
            text = str(obs.get("text") or "").strip()
            if not text:
                continue
            cleaned.append({
                "text": text[:240],
                "source": str(obs.get("source") or "description")[:20],
                "created_at": int(obs.get("created_at") or 0),
            })
        if not cleaned:
            continue
        out.append({
            "group_id": group_id,
            "content_hash": content_hash,
            "observations": cleaned[-MAX_OBSERVATIONS_PER_IMAGE:],
            "updated_at": int(item.get("updated_at") or 0),
        })
    return out


def _write_items(path: Path, items: list[dict[str, Any]]) -> None:
    payload = {"version": 1, "items": items}
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _file_signature(path: Path) -> tuple[str, int, int, int] | None:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return (str(path), int(stat.st_mtime_ns), int(stat.st_size), int(stat.st_ino))


def _load_cached_items() -> list[dict[str, Any]]:
    global _cache_signature, _cache_items
    path = image_memory_path()
    signature = _file_signature(path)
    with _store_lock:
        if signature is None:
            _cache_signature = None
            _cache_items = ()
            return []
        if _cache_signature == signature:
            return [dict(item, observations=list(item.get("observations") or [])) for item in _cache_items]
    items = _read_items_strict(path)
    with _store_lock:
        _cache_signature = signature
        _cache_items = tuple(items)
    return [dict(item, observations=list(item.get("observations") or [])) for item in items]


def record_image_observation(
    *,
    group_id: int | None,
    content_hash: str,
    text: str,
    source: str = "description",
) -> bool:
    if group_id is None or int(group_id) <= 0:
        return False
    h = str(content_hash or "").strip()
    safe_text = sanitize_prompt_block(text, max_len=240)
    if len(h) != 64 or not safe_text:
        return False
    path = image_memory_path()
    now = int(time.time())
    with interprocess_file_lock(path.with_suffix(path.suffix + ".lock")):
        items = _read_items_strict(path)
        existing = next(
            (item for item in items if int(item["group_id"]) == int(group_id) and str(item["content_hash"]) == h),
            None,
        )
        if existing is None:
            existing = {
                "group_id": int(group_id),
                "content_hash": h,
                "observations": [],
                "updated_at": now,
            }
            items.append(existing)
        observations = [dict(obs) for obs in existing.get("observations") or []]
        normalized = " ".join(safe_text.split()).casefold()
        if not any(" ".join(str(obs.get("text") or "").split()).casefold() == normalized for obs in observations):
            observations.append({"text": safe_text, "source": str(source or "description")[:20], "created_at": now})
            existing["observations"] = observations[-MAX_OBSERVATIONS_PER_IMAGE:]
            existing["updated_at"] = now
            if len(items) > MAX_IMAGE_MEMORY_RECORDS:
                items.sort(key=lambda item: int(item.get("updated_at") or 0))
                items = items[-MAX_IMAGE_MEMORY_RECORDS:]
            _write_items(path, items)
    clear_image_memory_cache_for_tests()
    return True


def recall_image_observations(
    group_id: int | None,
    content_hash: str,
    *,
    limit: int = 3,
) -> list[str]:
    if group_id is None or int(group_id) <= 0 or not content_hash:
        return []
    try:
        items = _load_cached_items()
    except (ValueError, OSError) as exc:
        log_rate_limited(
            logger,
            "warning",
            "llm.image_memory.read_failed",
            "图片记忆读取失败，本轮按无历史图片记忆处理：[{}]",
            exc,
        )
        return []
    for item in items:
        if int(item.get("group_id") or 0) != int(group_id):
            continue
        if str(item.get("content_hash") or "") != str(content_hash):
            continue
        observations = item.get("observations") or []
        return [
            str(obs.get("text") or "").strip()
            for obs in observations[-max(1, int(limit)) :]
            if str(obs.get("text") or "").strip()
        ]
    return []


def prune_image_memory_records(
    *,
    max_age_days: int = IMAGE_MEMORY_RETENTION_DAYS,
    now: int | None = None,
) -> dict[str, int]:
    """按保留天数清理图片描述记忆；缺失或损坏时按无操作降级。"""
    if int(max_age_days) <= 0:
        return {"removed_records": 0, "removed_observations": 0, "remaining": 0}
    path = image_memory_path()
    current = int(time.time()) if now is None else int(now)
    cutoff = current - int(max_age_days) * 86400
    try:
        with interprocess_file_lock(path.with_suffix(path.suffix + ".lock")):
            items = _read_items_strict(path)
            retained: list[dict[str, Any]] = []
            removed_records = 0
            removed_observations = 0
            for item in items:
                old_observations = list(item.get("observations") or [])
                kept_observations = [
                    obs
                    for obs in old_observations
                    if int(obs.get("created_at") or 0) <= 0 or int(obs.get("created_at") or 0) >= cutoff
                ]
                removed_observations += len(old_observations) - len(kept_observations)
                if not kept_observations:
                    removed_records += 1
                    continue
                if len(kept_observations) != len(old_observations):
                    item = {**item, "observations": kept_observations}
                retained.append(item)
            if removed_records or removed_observations:
                _write_items(path, retained)
    except (ValueError, OSError) as exc:
        log_rate_limited(
            logger,
            "warning",
            "llm.image_memory.prune_failed",
            "图片记忆清理失败，已跳过本轮：[{}]",
            exc,
        )
        return {"removed_records": 0, "removed_observations": 0, "remaining": 0}
    if removed_records or removed_observations:
        clear_image_memory_cache_for_tests()
    return {
        "removed_records": removed_records,
        "removed_observations": removed_observations,
        "remaining": len(retained),
    }


def search_image_observations(
    group_id: int | None,
    query_text: str,
    *,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """按关键词检索本群图片记忆描述，返回按相关度排序的命中。"""
    if group_id is None or int(group_id) <= 0 or not str(query_text or "").strip():
        return []
    try:
        items = _load_cached_items()
    except (ValueError, OSError) as exc:
        log_rate_limited(
            logger,
            "warning",
            "llm.image_memory.read_failed",
            "图片记忆读取失败，本轮按无历史图片记忆处理：[{}]",
            exc,
        )
        return []
    from pallas.product.llm.memory.retrieve import memory_relevance_score

    query = str(query_text or "").strip()
    hits: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in items:
        if int(item.get("group_id") or 0) != int(group_id):
            continue
        content_hash = str(item.get("content_hash") or "")
        if not content_hash:
            continue
        for obs in item.get("observations") or []:
            text = str(obs.get("text") or "").strip()
            if not text or text in seen:
                continue
            score = memory_relevance_score(query, keywords=text, content=text)
            if score <= 0:
                continue
            seen.add(text)
            hits.append({
                "content": text,
                "content_hash": content_hash,
                "score": score,
                "source": str(obs.get("source") or "description"),
                "created_at": int(obs.get("created_at") or 0),
                "updated_at": int(item.get("updated_at") or 0),
            })
    hits.sort(
        key=lambda hit: (int(hit.get("score") or 0), int(hit.get("updated_at") or 0), int(hit.get("created_at") or 0)),
        reverse=True,
    )
    return hits[: max(1, min(int(limit), 10))]


def build_image_memory_block(group_id: int | None, content_hash: str, *, limit: int = 3) -> str:
    observations = recall_image_observations(group_id, content_hash, limit=limit)
    if not observations:
        return ""
    lines = [
        "【这张图此前的记忆】",
        "- 以下来自本群此前对同一张图的描述，仅作参考，以当前图片实际内容为准：",
    ]
    lines.extend(f"- {text[:200]}" for text in observations)
    return "\n".join(lines)

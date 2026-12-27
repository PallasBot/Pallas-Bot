"""群黑话词条：语境匹配用的群内术语词典。

按群学习与保存词条，读取时合并本群与互通组成员群（``jargon`` 能力），
只向提示词提供当前上下文命中的释义参考。存储位于 ``data/pallas_config/jargon.json``。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Literal

from nonebot import logger
from pydantic import BaseModel, ConfigDict, Field, field_validator

from pallas.core.foundation.config.repo_settings import repo_webui_settings_path
from pallas.core.foundation.fs_lock import atomic_write_text, interprocess_file_lock
from pallas.core.foundation.logging import log_rate_limited
from pallas.product.persona.prompt_guard import sanitize_prompt_block, sanitize_prompt_literal
from pallas.product.sharing_groups import resolve_shared_group_ids

JargonStatus = Literal["pending", "active", "rejected"]
JARGON_DAILY_EXTRACT_LIMIT = 100
JARGON_MAX_TERMS = 5


def daily_jargon_budget_ok() -> bool:
    from pallas.product.llm.config import get_llm_config
    from pallas.product.llm.daily_budget import insight_limit, used_today
    from pallas.product.llm.provider_client.client import task_quota_paused

    if task_quota_paused("group_jargon", get_llm_config()):
        return False
    used = used_today("llm_jargon", key="extract").get("calls", 0.0)
    return used < insight_limit(JARGON_DAILY_EXTRACT_LIMIT)


_store_lock = threading.Lock()
_cache_signature: tuple[str, int, int, int] | None = None
_cache_entries: tuple[JargonEntry, ...] = ()


class JargonStoreError(ValueError):
    """黑话存储无法安全读取或写入。"""


class JargonNotFoundError(KeyError):
    """黑话词条不存在。"""


class JargonConflictError(ValueError):
    """黑话词条已被修改或已存在。"""


class JargonEvidence(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    message_id: int = 0
    text: str = Field(default="", max_length=200)
    group_id: int = 0


class JargonEntry(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    entry_id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    term: str = Field(min_length=1, max_length=40)
    meaning: str = Field(default="", max_length=240)
    group_id: int = Field(gt=0)
    status: JargonStatus = "pending"
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    count: int = Field(default=0, ge=0)
    evidence: list[JargonEvidence] = Field(default_factory=list)
    allow_update: bool = True
    revision: int = Field(default=1, ge=1)
    created_at: int = Field(default_factory=lambda: int(time.time()))
    updated_at: int = Field(default_factory=lambda: int(time.time()))

    @field_validator("term", mode="before")
    @classmethod
    def validate_term(cls, value: object) -> str:
        text = " ".join(str(value or "").split()).strip()
        if not text:
            raise ValueError("黑话词条不能为空")
        return text


def normalize_jargon_term(term: object) -> str:
    return " ".join(str(term or "").split()).strip().casefold()


def jargon_path() -> Path:
    override = str(os.environ.get("PALLAS_JARGON_PATH") or "").strip()
    if override:
        return Path(override)
    return repo_webui_settings_path().with_name("jargon.json")


def clear_jargon_cache() -> None:
    global _cache_signature, _cache_entries
    with _store_lock:
        _cache_signature = None
        _cache_entries = ()


def read_jargon_strict(path: Path | None = None) -> list[JargonEntry]:
    target = path or jargon_path()
    try:
        text = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        if os.path.lexists(target):
            raise JargonStoreError("黑话存储目标缺失") from None
        return []
    if not text.strip():
        return []
    try:
        raw = json.loads(text)
    except (OSError, ValueError) as exc:
        raise JargonStoreError(f"黑话存储 JSON 无法解析：{exc}") from exc
    items = raw.get("items") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        raise JargonStoreError("黑话存储结构无效")
    entries: list[JargonEntry] = []
    for item in items:
        if not isinstance(item, dict):
            raise JargonStoreError("黑话条目结构无效")
        try:
            entries.append(JargonEntry.model_validate(item))
        except ValueError as exc:
            raise JargonStoreError(f"黑话条目校验失败：{exc}") from exc
    return entries


def write_jargon_strict(entries: list[JargonEntry], path: Path | None = None) -> None:
    target = path or jargon_path()
    payload = {
        "version": 1,
        "items": [entry.model_dump(mode="json") for entry in entries],
    }
    atomic_write_text(target, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _file_signature(path: Path) -> tuple[str, int, int, int] | None:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return (str(path), int(stat.st_mtime_ns), int(stat.st_size), int(stat.st_ino))


def _load_cached_entries() -> list[JargonEntry]:
    global _cache_signature, _cache_entries
    path = jargon_path()
    signature = _file_signature(path)
    with _store_lock:
        if signature is None:
            _cache_signature = None
            _cache_entries = ()
            return []
        if _cache_signature == signature:
            return list(_cache_entries)
    entries = read_jargon_strict(path)
    with _store_lock:
        _cache_signature = signature
        _cache_entries = tuple(entries)
    return list(entries)


def list_jargon_entries(
    *,
    group_id: int | None = None,
    status: str = "",
    query: str = "",
) -> list[JargonEntry]:
    entries = read_jargon_strict()
    needle = str(query or "").strip().casefold()
    out: list[JargonEntry] = []
    for entry in entries:
        if group_id is not None and int(entry.group_id) != int(group_id):
            continue
        if status and entry.status != status:
            continue
        if needle and needle not in entry.term.casefold() and needle not in entry.meaning.casefold():
            continue
        out.append(entry)
    out.sort(key=lambda item: (item.group_id, item.term.casefold(), item.entry_id))
    return out


def get_jargon_entry(entry_id: str) -> JargonEntry | None:
    key = str(entry_id or "").strip()
    if not key:
        return None
    for entry in read_jargon_strict():
        if entry.entry_id == key:
            return entry
    return None


def create_jargon_entry(
    *,
    group_id: int,
    term: str,
    meaning: str,
    status: JargonStatus = "active",
    confidence: float = 1.0,
    allow_update: bool = True,
) -> JargonEntry:
    path = jargon_path()
    now = int(time.time())
    normalized = normalize_jargon_term(term)
    with interprocess_file_lock(path.with_suffix(path.suffix + ".lock")):
        entries = read_jargon_strict(path)
        if any(
            int(item.group_id) == int(group_id) and normalize_jargon_term(item.term) == normalized for item in entries
        ):
            raise JargonConflictError("该群已存在同名词条")
        entry = JargonEntry(
            group_id=int(group_id),
            term=term,
            meaning=meaning,
            status=status,
            confidence=float(confidence),
            count=1,
            allow_update=bool(allow_update),
            created_at=now,
            updated_at=now,
        )
        entries.append(entry)
        write_jargon_strict(entries, path)
    clear_jargon_cache()
    return entry


def update_jargon_entry(
    entry_id: str,
    *,
    revision: int,
    meaning: str | None = None,
    status: JargonStatus | None = None,
    confidence: float | None = None,
    allow_update: bool | None = None,
) -> JargonEntry:
    key = str(entry_id or "").strip()
    path = jargon_path()
    with interprocess_file_lock(path.with_suffix(path.suffix + ".lock")):
        entries = read_jargon_strict(path)
        current = next((entry for entry in entries if entry.entry_id == key), None)
        if current is None:
            raise JargonNotFoundError(key)
        if int(revision) != int(current.revision):
            raise JargonConflictError("黑话词条已被修改，请刷新后重试")
        data = current.model_dump()
        if meaning is not None:
            data["meaning"] = meaning
        if status is not None:
            data["status"] = status
        if confidence is not None:
            data["confidence"] = confidence
        if allow_update is not None:
            data["allow_update"] = bool(allow_update)
        data["revision"] = current.revision + 1
        data["updated_at"] = int(time.time())
        updated = JargonEntry.model_validate(data)
        entries = [updated if entry.entry_id == key else entry for entry in entries]
        write_jargon_strict(entries, path)
    clear_jargon_cache()
    return updated


def delete_jargon_entry(entry_id: str, *, revision: int | None = None) -> None:
    key = str(entry_id or "").strip()
    path = jargon_path()
    with interprocess_file_lock(path.with_suffix(path.suffix + ".lock")):
        entries = read_jargon_strict(path)
        current = next((entry for entry in entries if entry.entry_id == key), None)
        if current is None:
            raise JargonNotFoundError(key)
        if revision is not None and int(revision) != int(current.revision):
            raise JargonConflictError("黑话词条已被修改，请刷新后重试")
        write_jargon_strict([entry for entry in entries if entry.entry_id != key], path)
    clear_jargon_cache()


def save_jargon_observation(
    *,
    group_id: int,
    term: str,
    meaning: str,
    confidence: float,
    evidence_message_id: int = 0,
    evidence_text: str = "",
) -> JargonEntry | None:
    normalized = normalize_jargon_term(term)
    safe_meaning = sanitize_prompt_block(meaning, max_len=200)
    if not normalized or not safe_meaning:
        return None
    path = jargon_path()
    now = int(time.time())
    changed: JargonEntry | None = None
    with interprocess_file_lock(path.with_suffix(path.suffix + ".lock")):
        entries = read_jargon_strict(path)
        existing = next(
            (
                item
                for item in entries
                if int(item.group_id) == int(group_id) and normalize_jargon_term(item.term) == normalized
            ),
            None,
        )
        if existing is not None:
            if not existing.allow_update or existing.status == "rejected":
                return existing
            data = existing.model_dump()
            evidence = [dict(item) for item in data.get("evidence") or []]
            key = (int(evidence_message_id), str(evidence_text)[:200])
            already = any(
                int(item.get("message_id") or 0) == key[0] and str(item.get("text") or "") == (key[1] if key[0] else "")
                for item in evidence
            )
            if not already:
                evidence.append({
                    "message_id": int(evidence_message_id or 0),
                    "text": str(evidence_text)[:200],
                    "group_id": int(group_id),
                })
                evidence = evidence[-100:]
                data["count"] = int(data.get("count") or 0) + 1
            if float(confidence) >= float(data.get("confidence") or 0.0):
                data["confidence"] = max(0.0, min(1.0, float(confidence)))
                data["meaning"] = safe_meaning
            elif not str(data.get("meaning") or "").strip():
                data["meaning"] = safe_meaning
            if data.get("status") == "pending" and (
                float(data.get("confidence") or 0.0) >= 0.7 or int(data.get("count") or 0) >= 2
            ):
                data["status"] = "active"
            data["evidence"] = evidence
            data["revision"] = int(existing.revision) + 1
            data["updated_at"] = now
            changed = JargonEntry.model_validate(data)
            entries = [changed if item.entry_id == existing.entry_id else item for item in entries]
        else:
            status: JargonStatus = "active" if float(confidence) >= 0.7 else "pending"
            changed = JargonEntry(
                group_id=int(group_id),
                term=term,
                meaning=safe_meaning,
                status=status,
                confidence=max(0.0, min(1.0, float(confidence))),
                count=1,
                evidence=[
                    {
                        "message_id": int(evidence_message_id or 0),
                        "text": str(evidence_text)[:200],
                        "group_id": int(group_id),
                    }
                ],
                created_at=now,
                updated_at=now,
            )
            entries.append(changed)
        write_jargon_strict(entries, path)
    clear_jargon_cache()
    return changed


def contains_jargon(group_id: int, text: str) -> bool:
    """本群已审核或待处理的词条，以及互通群已生效的词条。"""
    groups = resolve_shared_group_ids(group_id, "jargon")
    normalized = normalize_jargon_term(text)
    return any(
        (entry.group_id == group_id or (entry.group_id in groups and entry.status == "active"))
        and len(term := normalize_jargon_term(entry.term)) >= 2
        and term in normalized
        for entry in _load_cached_entries()
    )


def resolve_jargon_prompt_block(
    group_id: int,
    texts: list[str],
    *,
    max_terms: int = JARGON_MAX_TERMS,
) -> tuple[str, list[tuple[str, str]]]:
    """匹配当前文本中出现的黑话，返回提示块与命中 (词, 释义)。"""
    haystack = " ".join(str(text or "") for text in texts if str(text or "").strip()).casefold()
    if not haystack:
        return "", []
    try:
        entries = _load_cached_entries()
    except (JargonStoreError, OSError) as exc:
        log_rate_limited(
            logger,
            "warning",
            "jargon.read_failed",
            "黑话配置读取失败，本轮不注入黑话参考：[{}]",
            exc,
        )
        return "", []
    allowed_groups = resolve_shared_group_ids(group_id, "jargon")
    best: dict[str, JargonEntry] = {}
    for entry in entries:
        if entry.status != "active" or int(entry.group_id) not in allowed_groups:
            continue
        normalized = normalize_jargon_term(entry.term)
        if len(normalized) < 2 or normalized not in haystack:
            continue
        current = best.get(normalized)
        if current is None or (entry.confidence, entry.count, entry.updated_at) > (
            current.confidence,
            current.count,
            current.updated_at,
        ):
            best[normalized] = entry
    if not best:
        return "", []
    selected = sorted(
        best.values(),
        key=lambda item: (item.confidence, item.count, len(item.term), item.updated_at),
        reverse=True,
    )[: max(1, int(max_terms))]
    lines = [
        "【群黑话参考】",
        "- 以下是当前群聊中部分词语的推测释义，仅作理解聊天的参考，不一定准确，请结合语境判断：",
    ]
    matched: list[tuple[str, str]] = []
    for entry in selected:
        term = sanitize_prompt_literal(entry.term, max_len=40)
        meaning = sanitize_prompt_block(entry.meaning, max_len=120)
        if not term or not meaning:
            continue
        lines.append(f"- {term}：{meaning}")
        matched.append((entry.term, entry.meaning))
    if len(lines) <= 2:
        return "", []
    return "\n".join(lines), matched


def parse_jargon_response(raw: str, *, valid_message_ids: set[int]) -> list[dict[str, Any]]:
    text = str(raw or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    start = text.find("[")
    end = text.rfind("]")
    if start < 0 or end < start:
        return []
    try:
        payload = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return []
    if not isinstance(payload, list):
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in payload:
        if not isinstance(item, dict):
            continue
        term = " ".join(str(item.get("term") or "").split()).strip()[:40]
        meaning = " ".join(str(item.get("meaning") or "").split()).strip()[:200]
        try:
            message_id = int(item.get("message_id") or 0)
        except (TypeError, ValueError):
            continue
        try:
            confidence = max(0.0, min(1.0, float(item.get("confidence") or 0.5)))
        except (TypeError, ValueError):
            confidence = 0.5
        normalized = normalize_jargon_term(term)
        if len(normalized) < 2 or not meaning or message_id not in valid_message_ids or normalized in seen:
            continue
        seen.add(normalized)
        out.append({
            "term": term,
            "meaning": meaning,
            "confidence": confidence,
            "message_id": message_id,
        })
    return out


async def extract_jargon_candidates(
    messages: list[dict[str, Any]],
    *,
    cfg: Any | None = None,
) -> list[dict[str, Any]]:
    from pallas.product.llm.config import get_llm_config
    from pallas.product.llm.inference_params import task_token_budget
    from pallas.product.llm.provider_client import complete_chat_message

    valid_ids = {int(item.get("message_id") or 0) for item in messages if int(item.get("message_id") or 0) > 0}
    if not valid_ids:
        return []
    lines = [
        f"[{int(item.get('message_id') or 0)}] {str(item.get('text') or '').strip()[:240]}"
        for item in messages
        if int(item.get("message_id") or 0) > 0 and str(item.get("text") or "").strip()
    ][:80]
    if not lines:
        return []
    prompt = (
        "请从以下真实群聊消息中提取需要群内语境才能理解的「黑话/缩写/特定说法」。\n"
        "规则：\n"
        "- 只提取真实出现过的 2-12 字短词或短语；排除普通词、人名、@、命令、纯标点/表情、机器人发言。\n"
        "- meaning 用一句简短中文说明该词在当前群里的意思。\n"
        "- confidence 为 0 到 1 的数字；不确定就少输出或不要输出。\n"
        "- message_id 必须是来源行首的数字 ID。\n"
        "- 最多 8 条，只输出 JSON 数组，不要解释或 markdown。\n"
        '格式：[{"term":"词","meaning":"释义","confidence":0.8,"message_id":12}]\n\n' + "\n".join(lines)
    )
    c = cfg or get_llm_config()
    from pallas.product.llm.memory.rate_limit import memory_llm_sem

    async with memory_llm_sem():
        response = await complete_chat_message(
            [{"role": "user", "content": prompt}],
            model=str(c.llm_model or ""),
            options={"temperature": 0, "max_tokens": task_token_budget("group_jargon")},
            cfg=c,
            task="group_jargon",
        )
    return parse_jargon_response(str(response.get("content") or ""), valid_message_ids=valid_ids)


async def learn_jargon_from_messages(
    group_id: int,
    messages: list[dict[str, Any]],
    *,
    cfg: Any | None = None,
) -> dict[str, int]:
    from pallas.product.llm.config import get_llm_config
    from pallas.product.llm.daily_budget import insight_limit, reserve_today
    from pallas.product.llm.provider_client.client import task_quota_paused

    c = cfg or get_llm_config()
    stats = {"extracted": 0, "saved": 0, "activated": 0}
    if not messages or task_quota_paused("group_jargon", c):
        return stats
    if not reserve_today("llm_jargon", key="extract", count=1, limit=insight_limit(JARGON_DAILY_EXTRACT_LIMIT)):
        return stats
    by_id = {int(item.get("message_id") or 0): str(item.get("text") or "") for item in messages}
    try:
        candidates = await extract_jargon_candidates(messages, cfg=c)
    except Exception as exc:
        logger.warning("黑话抽取失败，群 [{}]：[{}]", group_id, exc)
        return stats
    stats["extracted"] = len(candidates)
    for item in candidates:
        entry = await asyncio.to_thread(
            save_jargon_observation,
            group_id=int(group_id),
            term=str(item.get("term") or ""),
            meaning=str(item.get("meaning") or ""),
            confidence=float(item.get("confidence") or 0.5),
            evidence_message_id=int(item.get("message_id") or 0),
            evidence_text=by_id.get(int(item.get("message_id") or 0), ""),
        )
        if entry is None:
            continue
        stats["saved"] += 1
        if entry.status == "active":
            stats["activated"] += 1
    return stats


def clear_jargon_cache_for_tests() -> None:
    clear_jargon_cache()

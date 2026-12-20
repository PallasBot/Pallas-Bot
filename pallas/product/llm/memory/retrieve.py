"""记忆条目相关性打分（关键词 + 可选 hybrid embedding，支持行内向量缓存）。"""

from __future__ import annotations

import json
import re
import time
from typing import Any

from pallas.product.llm.knowledge.vector_backend import VectorRetrieveMode, blend_hybrid_score, vector_retrieve_mode

_TOKEN_RE = re.compile(r"[\u4e00-\u9fff]{2,}|[a-z0-9]{2,}", re.IGNORECASE)


_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
GROUP_EXPERIENCE_SOURCES = frozenset({
    "auto_episode",
    "auto_episode_sum",
    "auto_episode_summary",
    "episode_note",
    "ambient_episode_note",
})
LEGACY_MEMORY_SOURCE_ALIASES = {
    "auto_ip_knowledg": "auto_ip_knowledge",
    "auto_episode_sum": "auto_episode_summary",
}


def canonical_memory_source(source: object) -> str:
    """把历史 16 字符截断来源名归并到当前稳定来源名。"""
    name = str(source or "").strip().lower()
    return LEGACY_MEMORY_SOURCE_ALIASES.get(name, name)


def source_names(source: str) -> list[str]:
    name = canonical_memory_source(source)
    return [name, *(alias for alias, value in LEGACY_MEMORY_SOURCE_ALIASES.items() if value == name)]


_CQ_MEDIA_RE = re.compile(r"\[CQ:(?:image|record|video|file|audio|mface|flash)[^\]]*(?:\]|$)", re.IGNORECASE)
_MARKDOWN_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*(?:\)|$)")
_INCOMPLETE_MARKDOWN_IMAGE_RE = re.compile(r"!\[[^\]]*$")
_MARKDOWN_LINK_RE = re.compile(r"\[(?P<label>[^\]]*)\]\([^)]*(?:\)|$)")
_URL_RE = re.compile(r"(?:https?|ftp)://\S+|www\.\S+", re.IGNORECASE)


def _candidate_sort_key(item: dict[str, Any]) -> tuple[int, float, float]:
    """保持相关性优先；同分时优先更重要、更新的同域记忆。"""
    try:
        importance = float(item.get("importance") or 0)
    except (TypeError, ValueError):
        importance = 0.0
    try:
        created_at = float(item.get("created_at") or 0)
    except (TypeError, ValueError):
        created_at = 0.0
    return int(item.get("score") or 0), importance, created_at


def filter_memory_candidates_for_scope(
    candidates: list[dict[str, Any]],
    *,
    bot_id: int,
    group_id: int | None,
    now: int,
    user_id: int | None = None,
    shared_group_ids: set[int] | tuple[int, ...] | list[int] | None = None,
) -> list[dict[str, Any]]:
    """在排序前执行账号、范围与过期守卫；历史缺字段按私域处理。"""
    scope_group_id = 0 if group_id is None else int(group_id)
    shared_ids = {int(gid) for gid in (shared_group_ids or ()) if int(gid) > 0 and int(gid) != scope_group_id}
    out: list[dict[str, Any]] = []
    for item in candidates:
        if int(item.get("bot_id") or 0) != int(bot_id):
            continue
        expires_at = int(item.get("expires_at") or 0)
        if expires_at > 0 and expires_at <= int(now):
            continue
        candidate_group_id = int(item.get("group_id") or 0)
        visibility = str(item.get("visibility") or ("private" if candidate_group_id == 0 else "group"))
        if item.get("subject_user_id") is not None and (
            not user_id
            or item["subject_user_id"] != user_id
            or candidate_group_id != scope_group_id
            or visibility != "group"
        ):
            continue
        if candidate_group_id == scope_group_id:
            if visibility in {"group", "private", "bot_global"}:
                out.append(dict(item))
            continue
        if candidate_group_id in shared_ids and visibility == "group":
            out.append(dict(item))
            continue
        if group_id is not None and candidate_group_id == 0 and visibility == "bot_global":
            out.append(dict(item))
    return out


def effective_memory_rag_min_score(cfg: Any) -> int:
    configured = max(0, int(getattr(cfg, "llm_memory_rag_min_score", 0) or 0))
    return 12 if vector_retrieve_mode(cfg) == "keyword" else configured


def tokenize_for_memory(text: str) -> set[str]:
    tokens = {match.group(0).lower() for match in _TOKEN_RE.finditer(text or "")}
    for match in _CJK_RUN_RE.finditer(text or ""):
        run = match.group(0)
        if len(run) >= 2:
            tokens.update(run[idx : idx + 2] for idx in range(len(run) - 1))
    return tokens


def strip_memory_template_noise(text: str) -> str:
    """移除自动群事件里的链接 / 媒体模板，保留图片外的正文与链接标签。"""
    cleaned = _CQ_MEDIA_RE.sub(" ", text or "")
    cleaned = _MARKDOWN_IMAGE_RE.sub(" ", cleaned)
    cleaned = _INCOMPLETE_MARKDOWN_IMAGE_RE.sub(" ", cleaned)
    cleaned = _MARKDOWN_LINK_RE.sub(lambda match: f" {match.group('label')} ", cleaned)
    return _URL_RE.sub(" ", cleaned).strip()


def _is_auto_group_event(item: dict[str, Any]) -> bool:
    if str(item.get("source") or "").strip().lower() not in GROUP_EXPERIENCE_SOURCES:
        return False
    try:
        group_id = int(item.get("group_id") or 0)
    except (TypeError, ValueError, OverflowError):
        return False
    visibility = str(item.get("visibility") or ("private" if group_id == 0 else "group")).strip().lower()
    return group_id > 0 and visibility == "group"


def memory_relevance_score(query: str, *, keywords: str, content: str) -> int:
    query_text = (query or "").strip().lower()
    if not query_text:
        return 0
    score = 0
    for kw in (keywords or "").split(","):
        part = kw.strip().lower()
        if len(part) >= 2 and part in query_text:
            score += 5
    query_tokens = tokenize_for_memory(query)
    if not query_tokens:
        return score
    for field in (keywords, content):
        field_tokens = tokenize_for_memory(field)
        score += len(query_tokens.intersection(field_tokens)) * 3
        lowered = (field or "").lower()
        for token in query_tokens:
            if len(token) >= 2 and token in lowered:
                score += 2
    return score


def memory_embedding_text(*, keywords: str, content: str) -> str:
    kw = (keywords or "").strip()
    body = (content or "").strip()
    if kw and body:
        return f"{kw}\n{body}"
    return kw or body


def memory_time_decay_factor(
    created_at: object,
    *,
    half_life_days: float,
    min_importance: float,
    importance: object = 0.0,
    now: float | None = None,
) -> float:
    """低重要性记忆按半衰期衰减；高价值（teach/关系）不衰减。

    返回 0~1 的衰减系数：created_at 距今越久、importance 越低，系数越小。
    half_life_days<=0 或 importance>=min_importance 时不衰减（返回 1.0）。
    """
    if half_life_days <= 0:
        return 1.0
    try:
        imp = float(importance or 0)
    except (TypeError, ValueError):
        imp = 0.0
    if imp >= min_importance:
        return 1.0
    try:
        created = float(created_at or 0)
    except (TypeError, ValueError):
        created = 0.0
    if created <= 0:
        return 1.0
    current = float(now) if now is not None else float(time.time())
    elapsed_days = max(0.0, (current - created) / 86400.0)
    if elapsed_days <= 0:
        return 1.0
    return float(0.5 ** (elapsed_days / max(1e-9, float(half_life_days))))


def parse_cached_embedding(raw: Any) -> list[float] | None:
    if isinstance(raw, list) and raw:
        try:
            return [float(x) for x in raw]
        except (TypeError, ValueError):
            return None
    if isinstance(raw, str) and raw.strip():
        try:
            data = json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError):
            return None
        return parse_cached_embedding(data)
    return None


def dump_embedding_json(vector: list[float]) -> str:
    return json.dumps([float(x) for x in vector], separators=(",", ":"))


_MAX_UNCACHED_EMBED_PER_QUERY = 16


def rank_memory_candidates(
    query_text: str,
    candidates: list[dict[str, Any]],
    *,
    mode: VectorRetrieveMode | None = None,
    embedding_model: str | None = None,
    suppress_auto_group_event_noise: bool = False,
    max_uncached_embeddings: int = _MAX_UNCACHED_EMBED_PER_QUERY,
) -> list[dict[str, Any]]:
    """为记忆候选打分并降序排序；优先用行内 embedding 缓存，缺失时批量请求。"""
    query = (query_text or "").strip()
    if not query or not candidates:
        return []

    active_mode = mode or vector_retrieve_mode()
    scored: list[dict[str, Any]] = []
    auto_event_embedding_texts: dict[int, str] = {}
    auto_event_query = strip_memory_template_noise(query) if suppress_auto_group_event_noise else ""
    for item in candidates:
        keywords = str(item.get("keywords") or "")
        content = str(item.get("content") or "")
        if item.get("subject_user_id") and item.get("source") == "auto_episode" and active_mode == "keyword":
            from pallas.product.llm.memory.followup_guard import episode_topics

            # 长记录的存储关键词会截断；按原计划的主题匹配，避免回应和进展挤掉主题。
            keywords = ",".join(sorted(episode_topics(content)))
        if suppress_auto_group_event_noise and _is_auto_group_event(item):
            original_content = content
            content = strip_memory_template_noise(content)
            if not content or not auto_event_query:
                continue
            if content != original_content:
                # Stored keywords are already flattened and may contain media-template tokens.
                keywords = ",".join(sorted(tokenize_for_memory(content)))
            kw_score = memory_relevance_score(auto_event_query, keywords=keywords, content=content)
            auto_event_embedding_texts[len(scored)] = memory_embedding_text(keywords=keywords, content=content)
        else:
            kw_score = memory_relevance_score(query, keywords=keywords, content=content)
        row = dict(item)
        row["score"] = kw_score
        scored.append(row)

    if not scored:
        return []

    if active_mode == "keyword":
        scored.sort(key=_candidate_sort_key, reverse=True)
        return [item for item in scored if int(item.get("score") or 0) > 0]

    from pallas.product.llm.knowledge.embedding_client import (
        EMBEDDING_QUERY_TIMEOUT_SEC,
        fetch_embeddings_sync,
        resolved_embedding_model_name,
    )
    from pallas.product.llm.knowledge.embedding_score import embedding_relevance_score

    expected_model = (embedding_model or resolved_embedding_model_name()).strip() or "stub"
    cached_vecs: dict[int, list[float]] = {}
    embed_inputs = [query]
    auto_event_query_pos = 0
    if len(auto_event_embedding_texts) == len(scored):
        embed_inputs[0] = auto_event_query
    elif auto_event_embedding_texts and auto_event_query != query:
        auto_event_query_pos = len(embed_inputs)
        embed_inputs.append(auto_event_query)
    missing_embeds: list[tuple[int, str, bool]] = []
    for idx, item in enumerate(scored):
        raw_text = memory_embedding_text(
            keywords=str(item.get("keywords") or ""),
            content=str(item.get("content") or ""),
        )
        is_auto_event = idx in auto_event_embedding_texts
        text = auto_event_embedding_texts[idx] if is_auto_event else raw_text
        if not text.strip():
            continue
        cached = None
        model_ok = str(item.get("embedding_model") or "").strip() == expected_model
        can_cache = not is_auto_event or text == raw_text
        if model_ok and can_cache:
            cached = parse_cached_embedding(item.get("embedding") or item.get("embedding_json"))
        if cached is not None:
            cached_vecs[idx] = cached
            continue
        missing_embeds.append((idx, text, can_cache))
    cap = max(0, int(max_uncached_embeddings))
    if missing_embeds:
        missing_embeds.sort(
            key=lambda entry: (
                -int(scored[entry[0]].get("score") or 0),
                -int(scored[entry[0]].get("updated_at") or 0),
                entry[0],
            )
        )
        missing_embeds = missing_embeds[:cap]
    pending: list[tuple[int, int, bool]] = []
    for idx, text, can_cache in missing_embeds:
        embed_inputs.append(text)
        pending.append((idx, len(embed_inputs) - 1, can_cache))

    vectors = fetch_embeddings_sync(embed_inputs, timeout_sec=EMBEDDING_QUERY_TIMEOUT_SEC, fallback_stub=False)
    if vectors is None or len(vectors) != len(embed_inputs):
        scored.sort(key=_candidate_sort_key, reverse=True)
        return [item for item in scored if int(item.get("score") or 0) > 0]

    for idx, pos, can_cache in pending:
        item = scored[idx]
        vec = vectors[pos]
        if can_cache:
            item["embedding"] = vec
            item["embedding_model"] = expected_model
            item["embedding_dirty"] = True
        cached_vecs[idx] = vec

    for idx, item in enumerate(scored):
        kw_score = int(item.get("score") or 0)
        vec = cached_vecs.get(idx)
        if vec is None:
            continue
        query_pos = auto_event_query_pos if idx in auto_event_embedding_texts else 0
        emb_score = embedding_relevance_score(vectors[query_pos], vec)
        if item.get("subject_user_id") and expected_model != "stub":
            item["embedding_score"] = emb_score
        if active_mode == "hybrid":
            item["score"] = blend_hybrid_score(embedding_score=emb_score, keyword_score=kw_score)
        else:
            item["score"] = emb_score

    scored.sort(key=_candidate_sort_key, reverse=True)
    return [item for item in scored if int(item.get("score") or 0) > 0]

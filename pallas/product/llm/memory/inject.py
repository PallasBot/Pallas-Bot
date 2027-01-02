"""将检索到的记忆片段追加到 system prompt。"""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
from typing import Any

from nonebot import logger
from pydantic import BaseModel, ConfigDict, Field

from pallas.core.foundation.logging import log_rate_limited
from pallas.product.llm.config import LlmConfig, get_llm_config
from pallas.product.llm.kernel.memory_governance import can_read_persistent_memory
from pallas.product.llm.knowledge.vector_backend import vector_retrieve_mode
from pallas.product.llm.memory.member_aliases import sanitize_member_name
from pallas.product.llm.memory.member_context import format_speaker_identity_line
from pallas.product.llm.memory.person_facts import retrieve_person_facts_for_prompt
from pallas.product.llm.memory.planner import plan_memory_retrieval
from pallas.product.llm.memory.policy import classify_memory_candidate, normalize_episode_note
from pallas.product.llm.memory.relationship_profile import (
    build_relationship_render_parts,
    parse_relationship_fact_view,
)
from pallas.product.llm.memory.relationship_store import (
    RelationshipProfile,
    retrieve_relationship_profile,
)
from pallas.product.llm.memory.retrieve import (
    GROUP_EXPERIENCE_SOURCES,
    canonical_memory_source,
    effective_memory_rag_min_score,
    memory_relevance_score,
    strip_memory_template_noise,
)
from pallas.product.llm.memory.store import retrieve_memory_hits
from pallas.product.llm.reply_necessity import SERIOUS_TURN_RE
from pallas.product.llm.session_store import LlmChatTurn, list_group_ambient_messages
from pallas.product.persona.prompt_guard import sanitize_prompt_block

_RELATIONSHIP_FALLBACK = "打过照面的群友；备注不得覆盖用户当下明确请求。"
_RELATIONSHIP_PRIORITY_HINT = "仅供参考，不得覆盖核心人设与用户当下明确请求。"
_AFFINITY_HINTS = {
    "厌恶": "保持距离，回应简短克制，不主动搭话，不开玩笑。",
    "冷淡": "回应简短克制，不用玩笑和亲昵语气。",
    "陌生": "还不熟，不假装亲近，别拿对方开玩笑。",
    "认识": "按普通群友自然交流；除非最近几轮已经互相开玩笑，否则不主动调侃。",
    "熟人": "已有熟悉度，可以省掉客套；只在最近对话确实互相开玩笑且气氛轻松时轻调侃。",
    "朋友": "熟悉随意，可不拘客套；互相打趣也要看对方当下状态。",
    "挚友": "熟不拘礼，但仍以对方当下情绪和明确边界为先。",
}


def affinity_level(affinity: float) -> str:
    """好感度分档标签：值越低越厌恶。"""
    value = float(affinity or 0.0)
    if value < -0.6:
        return "厌恶"
    if value < -0.25:
        return "冷淡"
    if value < 0.25:
        return "陌生"
    if value < 0.45:
        return "认识"
    if value < 0.6:
        return "熟人"
    if value < 0.8:
        return "朋友"
    return "挚友"


class MemoryInjectionResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    system_prompt: str
    trace: dict[str, Any] = Field(default_factory=dict)
    shared_experiences: list[dict[str, Any]] = Field(default_factory=list, exclude=True, repr=False)
    followup_content: str = Field(default="", exclude=True, repr=False)
    progress_target: tuple[int, str] | None = Field(default=None, exclude=True, repr=False)
    other_scope_experiences: list[dict[str, Any]] = Field(default_factory=list, exclude=True, repr=False)


class RelationshipInjectionResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    system_prompt: str
    source_facts: tuple[str, ...] = Field(default=(), exclude=True, repr=False)
    trace: dict[str, Any] = Field(default_factory=dict)


class PersonFactsInjectionResult(BaseModel):
    model_config = ConfigDict(extra="ignore")

    system_prompt: str
    trace: dict[str, Any] = Field(default_factory=dict)


def summarize_episode_notes(notes: list[str], *, max_items: int = 3) -> list[str]:
    out: list[str] = []
    for note in notes:
        text = str(note or "").strip()
        if not text:
            continue
        if any(
            text.startswith(existing) or existing.startswith(text)
            for existing in out
            if min(len(existing), len(text)) >= 8
        ):
            continue
        out.append(text)
        if len(out) >= max_items:
            break
    return out


def memory_source_section(source: str) -> str:
    """将记忆来源归到面向模型的语义块，避免事件/IP/教导混成一类。"""
    name = canonical_memory_source(source)
    if name == "auto_ip_knowledge":
        return "【相关 IP 知识】"
    if name == "memory_graph":
        return "【相关记忆图谱】"
    if name in GROUP_EXPERIENCE_SOURCES:
        return "【已确认群事件】"
    if name == "teach":
        return "【用户明确教导】"
    return "【相关群内记忆】"


def is_group_shared_experience(item: dict[str, Any], *, bot_id: int, group_id: int | None) -> bool:
    if group_id is None or int(group_id) <= 0:
        return False
    source = canonical_memory_source(item.get("source"))
    if source not in GROUP_EXPERIENCE_SOURCES:
        return False
    try:
        item_bot_id = int(item.get("bot_id") or 0)
        item_group_id = int(item.get("group_id") or 0)
        current_group_id = int(group_id)
    except (TypeError, ValueError, OverflowError):
        return False
    visibility = str(item.get("visibility") or ("private" if item_group_id == 0 else "group")).strip().lower()
    if item_group_id == current_group_id:
        return item_bot_id == int(bot_id) and visibility in {"group", "private"}
    from pallas.product.llm.memory.scope import shared_memory_group_ids

    return (
        item_bot_id == int(bot_id)
        and item_group_id in shared_memory_group_ids(current_group_id)
        and visibility == "group"
    )


def is_global_experience(item: dict[str, Any], *, bot_id: int) -> bool:
    if canonical_memory_source(item.get("source")) not in GROUP_EXPERIENCE_SOURCES:
        return False
    try:
        return (
            int(item.get("bot_id") or 0) == int(bot_id)
            and int(item.get("group_id") or 0) == 0
            and str(item.get("visibility") or "").strip().lower() == "bot_global"
        )
    except (TypeError, ValueError, OverflowError):
        return False


def memory_trace_entry(item: dict[str, Any]) -> dict[str, object]:
    source = canonical_memory_source(item.get("source")) or "memory"
    content = str(item.get("content") or "").strip()
    text_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
    entry_id = item.get("id")
    stable_id = f"memory:{int(entry_id)}" if str(entry_id or "").isdigit() else f"memory:{source}:{text_hash}"
    return {
        "entry_id": stable_id,
        "source": source,
        "score": int(item.get("score") or 0),
        "text_hash": text_hash,
        "text_preview": content[:120],
    }


def rank_memory_hits_by_feedback(
    hits: list[dict[str, Any]], *, bot_id: int, group_id: int | None
) -> list[dict[str, Any]]:
    if not hits or group_id is None or int(group_id) <= 0:
        return list(hits)
    try:
        from pallas.product.llm.injection_feedback import effective_source_scores

        source_ids = [str(memory_trace_entry(item)["entry_id"]) for item in hits]
        scores = effective_source_scores(int(bot_id), int(group_id), "memory", set(source_ids))

        ranked: list[tuple[float, int, dict[str, Any]]] = []
        has_negative_score = False
        for index, item in enumerate(hits):
            score = scores[source_ids[index]]
            if score <= -3.0:
                continue
            has_negative_score = has_negative_score or score < 0.0
            base_score = float(item.get("score") or 0.0)
            ranked.append((base_score + min(score, 0.0), index, item))
        if not has_negative_score:
            return [item for _score, _index, item in ranked]
        ranked.sort(key=lambda item: (-item[0], item[1]))
        return [item for _score, _index, item in ranked]
    except Exception as exc:
        log_rate_limited(
            logger,
            "warning",
            "llm.injection_governance.memory_rank_failed",
            "memory injection governance ranking failed for bot [{}] and group [{}]: [{}]",
            bot_id,
            group_id,
            exc,
        )
        return list(hits)


def format_memory_blocks(
    hits: list[dict[str, Any]],
    *,
    max_len: int,
    group_scoped_experience: bool = False,
    other_scope_experience: bool = False,
    explicit_recall: bool = False,
) -> str:
    """按来源分块渲染已召回记忆；总条数由上游 top_k 控制。"""
    grouped: dict[str, list[str]] = {}
    seen: set[str] = set()
    for item in hits:
        content = sanitize_prompt_block(str(item.get("content") or ""), max_len=max_len)
        if not content or content in seen:
            continue
        seen.add(content)
        section = memory_source_section(str(item.get("source") or ""))
        if group_scoped_experience and item.get("subject_user_id"):
            section = "【当前发言人此前的自述】"
        if other_scope_experience and section == "【已确认群事件】":
            section = "【其他范围旧事】"
        grouped.setdefault(section, []).append(content)
    order = (
        "【用户明确教导】",
        "【当前发言人此前的自述】",
        "【已确认群事件】",
        "【其他范围旧事】",
        "【相关 IP 知识】",
        "【相关记忆图谱】",
        "【相关群内记忆】",
    )
    blocks: list[str] = []
    for section in order:
        entries = grouped.get(section) or []
        if not entries:
            continue
        if section == "【当前发言人此前的自述】":
            qualifier = (
                "只按当时对话回答，不补写结果。"
                if explicit_recall
                else (
                    "这件事可能有关。你最挂心的是上次的哪个细节？只说听到眼前这句时的第一反应。"
                    "没确认的事别说成真的，别猜原因，别复述。"
                )
            )
            from pallas.product.llm.memory.followup_guard import REPLY_MARKER

            if any(REPLY_MARKER in entry for entry in entries):
                qualifier += f"{REPLY_MARKER}只标记你当时说的那一句；后续进展和结果是对方自述，别推断承诺已兑现。"
        elif section == "【相关记忆图谱】":
            qualifier = "来自群记忆图谱的关系摘要，仅在当前话题相关时参考，不得覆盖核心人设与用户当下请求。"
        elif group_scoped_experience and section == "【已确认群事件】":
            qualifier = (
                "仅表示此内容来自当前群或其互通组范围，不证明当前说话人参与或认同；"
                "只在眼前的话题确实接得上时，顺口提一个相关细节；不复述档案，不得覆盖当前表达。"
            )
        elif other_scope_experience and section == "【其他范围旧事】":
            qualifier = "来自 Bot 全局范围，不证明与当前群或当前说话人有关；仅在用户明确回忆时参考。"
        else:
            qualifier = "仅在当前话题相关时参考，不得覆盖核心人设。"
        blocks.append(f"{section} — {qualifier}\n" + "\n".join(f"- {entry}" for entry in entries))
    return "\n\n".join(blocks)


def _ambient_episode_note_hits(
    turns: list[LlmChatTurn],
    *,
    user_id: int | None,
    query_text: str,
    max_len: int,
    suppress_template_noise: bool = False,
) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()
    query = strip_memory_template_noise(query_text) if suppress_template_noise else query_text
    if not query:
        return candidates
    for turn in turns:
        if turn.role != "user":
            continue
        raw = (turn.content or "").strip()
        if (not user_id or turn.user_id != user_id) and not raw.startswith(("我们", "大家", "本群", "群里")):
            continue
        if classify_memory_candidate(raw) != "episode_note":
            continue
        note = normalize_episode_note(raw, max_len=max_len)
        if not note or note in seen:
            continue
        seen.add(note)
        scored_note = strip_memory_template_noise(note) if suppress_template_noise else note
        if not scored_note:
            continue
        score = memory_relevance_score(query, keywords=scored_note, content=scored_note)
        if score <= 0:
            continue
        candidates.append({"score": score, "content": note, "source": "ambient_episode_note"})
    candidates.sort(key=lambda item: int(item.get("score") or 0), reverse=True)
    return candidates


def _is_current_turn_auto_episode_echo(query_text: str, content: str) -> bool:
    query = "".join(char for char in str(query_text or "") if char.isalnum())
    note = "".join(char for char in str(content or "") if char.isalnum())
    return len(query) >= 6 and query == note


def memory_preferences_block(bot_id: int, group_id: int | None) -> str:
    """把控制台维护的启用记忆偏好规则渲染成提示块；无规则时返回空串。"""
    from pallas.product.llm.memory.ops import list_memory_preferences

    try:
        prefs = list_memory_preferences(bot_id=bot_id, group_id=group_id, limit=20)
    except Exception:
        return ""
    lines: list[str] = []
    target_gid = int(group_id) if group_id is not None else None
    for item in prefs:
        if not isinstance(item, dict) or not item.get("is_active", True):
            continue
        if int(item.get("bot_id") or 0) != int(bot_id):
            continue
        item_gid = int(item.get("group_id") or 0)
        if target_gid is None:
            if item_gid != 0:
                continue
        elif item_gid not in {0, target_gid}:
            continue
        rule = sanitize_prompt_block(str(item.get("rule") or ""), max_len=200).strip()
        if not rule:
            continue
        polarity = str(item.get("polarity") or "do").strip().lower()
        prefix = {"do": "偏好", "dont": "避免", "neutral": "注意"}.get(polarity, "注意")
        context = sanitize_prompt_block(str(item.get("context") or ""), max_len=80).strip()
        line = f"{prefix}：{rule}" + (f"（场景：{context}）" if context else "")
        lines.append(f"- {line}")
        if len(lines) >= 8:
            break
    if not lines:
        return ""
    return "【记忆使用偏好 — 仅供参考】\n" + "\n".join(lines)


async def enrich_system_with_memory_context(
    system_prompt: str,
    *,
    bot_id: int,
    group_id: int | None,
    query_text: str,
    user_id: int | None = None,
    cfg: LlmConfig | None = None,
    allow_persistent_memory: bool = True,
    defer_shared_experiences: bool = False,
    include_global_experiences: bool = False,
) -> MemoryInjectionResult:
    c = cfg or get_llm_config()
    empty_trace = {"hit_count": 0, "sources": [], "entries": []}
    if not allow_persistent_memory:
        return MemoryInjectionResult(
            system_prompt=system_prompt,
            trace={**empty_trace, "skipped_short_social_turn": True},
        )
    plan = plan_memory_retrieval(query_text)
    if not plan.need_persistent:
        return MemoryInjectionResult(
            system_prompt=system_prompt,
            trace={
                **empty_trace,
                "skipped_unneeded_turn": True,
                "memory_plan": plan.model_dump(mode="json"),
            },
        )
    if not can_read_persistent_memory(c) or not c.llm_memory_rag_enabled:
        return MemoryInjectionResult(system_prompt=system_prompt, trace=empty_trace)
    preferences_block = memory_preferences_block(bot_id, group_id)

    def with_preferences(text: str) -> str:
        if not preferences_block:
            return text
        base = (text or "").rstrip()
        return f"{base}\n\n{preferences_block}" if base else preferences_block

    suppress_auto_group_event_noise = defer_shared_experiences and not include_global_experiences
    retrieve_options: dict[str, Any] = {"cfg": c}
    if user_id:
        retrieve_options["user_id"] = user_id
    if suppress_auto_group_event_noise:
        retrieve_options["suppress_auto_group_event_noise"] = True
    hits = await retrieve_memory_hits(bot_id, group_id, query_text, **retrieve_options)
    skipped_current_turn_echoes = 0
    filtered_hits: list[dict[str, Any]] = []
    for item in hits:
        source = canonical_memory_source(item.get("source"))
        content = str(item.get("content") or "").strip()
        if source == "auto_episode" and _is_current_turn_auto_episode_echo(query_text, content):
            skipped_current_turn_echoes += 1
            continue
        filtered_hits.append(item)
    hits = filtered_hits
    top_k = max(1, min(int(c.llm_memory_rag_top_k), 8))
    min_score = effective_memory_rag_min_score(c)
    # 仅在持久记忆无命中时用 ambient 补，避免硬凑满 3 条噪声
    if group_id is not None and not hits:
        ambient = await list_group_ambient_messages(bot_id, group_id, limit=12, cfg=c)
        for hit in _ambient_episode_note_hits(
            ambient,
            user_id=user_id,
            query_text=query_text,
            max_len=c.llm_memory_content_max_len,
            suppress_template_noise=suppress_auto_group_event_noise,
        ):
            hit.update(bot_id=int(bot_id), group_id=int(group_id), visibility="group")
            if int(hit.get("score") or 0) < min_score:
                continue
            content = str(hit.get("content") or "").strip()
            if _is_current_turn_auto_episode_echo(query_text, content):
                skipped_current_turn_echoes += 1
                continue
            if any(str(item.get("content") or "").strip() == content for item in hits):
                continue
            hits.append(hit)
            if len(hits) >= top_k:
                break
    if getattr(c, "llm_memory_graph_retrieve_enabled", True):
        try:
            from pallas.product.llm.memory.graph.service import retrieve_memory_graph_hits

            graph_hits = await retrieve_memory_graph_hits(
                bot_id=bot_id,
                group_id=group_id,
                query_text=query_text,
                limit=top_k,
                cfg=c,
            )
        except Exception as exc:  # noqa: BLE001
            log_rate_limited(
                logger,
                "warning",
                "llm.memory_graph.retrieve_failed",
                "群记忆图谱检索失败，按无图谱命中处理：[{}]",
                exc,
            )
            graph_hits = []
        added_graph = False
        for hit in graph_hits:
            if int(hit.get("score") or 0) < min_score:
                continue
            content = str(hit.get("content") or "").strip()
            if not content or any(str(item.get("content") or "").strip() == content for item in hits):
                continue
            hits.append(hit)
            added_graph = True
        if added_graph:
            hits.sort(
                key=lambda item: (
                    int(item.get("score") or 0),
                    float(item.get("importance") or 0.0),
                    int(item.get("updated_at") or item.get("created_at") or 0),
                ),
                reverse=True,
            )
            hits = hits[:top_k]
    hits = rank_memory_hits_by_feedback(hits, bot_id=bot_id, group_id=group_id)
    selected_hits: list[dict[str, Any]] = []
    selected_content: set[str] = set()
    for item in hits:
        content = sanitize_prompt_block(str(item.get("content") or ""), max_len=c.llm_memory_content_max_len)
        if not content or content in selected_content:
            continue
        selected_content.add(content)
        selected_hits.append(item)
    shared_experiences: list[dict[str, Any]] = []
    other_scope_experiences: list[dict[str, Any]] = []
    rendered_hits = selected_hits
    if defer_shared_experiences:
        rendered_hits = []
        for item in selected_hits:
            if memory_source_section(str(item.get("source") or "")) == "【已确认群事件】":
                if is_group_shared_experience(item, bot_id=bot_id, group_id=group_id):
                    shared_experiences.append(item)
                elif include_global_experiences and is_global_experience(item, bot_id=bot_id):
                    other_scope_experiences.append(item)
                continue
            rendered_hits.append(item)
    trace = {
        "hit_count": len(selected_hits),
        "retrieve_mode": vector_retrieve_mode(c),
        "sources": sorted({canonical_memory_source(item.get("source")) or "memory" for item in selected_hits}),
        "entries": [memory_trace_entry(item) for item in selected_hits],
        "skipped_current_turn_echoes": skipped_current_turn_echoes,
        "memory_plan": plan.model_dump(mode="json"),
    }
    from pallas.product.llm.knowledge.embedding_client import embedding_capability_trace

    trace.update(embedding_capability_trace(c))
    try:
        from pallas.product.llm.memory_rag_metrics import record_memory_rag_query_result

        if rendered_hits:
            record_memory_rag_query_result(
                hit=True,
                documents=[
                    (
                        str(item.get("content") or "").strip()[:40]
                        or str(item.get("source") or "").strip()
                        or "memory",
                        str(item.get("source") or "").strip() or "memory",
                    )
                    for item in rendered_hits
                ],
            )
        else:
            record_memory_rag_query_result(hit=False)
    except Exception:
        pass
    if not selected_hits:
        return MemoryInjectionResult(
            system_prompt=with_preferences(system_prompt),
            trace=trace,
            shared_experiences=shared_experiences,
            other_scope_experiences=other_scope_experiences,
        )
    if not rendered_hits:
        return MemoryInjectionResult(
            system_prompt=with_preferences(system_prompt),
            trace=trace,
            shared_experiences=shared_experiences,
            other_scope_experiences=other_scope_experiences,
        )
    block = format_memory_blocks(rendered_hits, max_len=c.llm_memory_content_max_len)
    if not block:
        return MemoryInjectionResult(
            system_prompt=with_preferences(system_prompt),
            trace=trace,
            shared_experiences=shared_experiences,
            other_scope_experiences=other_scope_experiences,
        )
    base = (system_prompt or "").rstrip()
    prompt = f"{base}\n\n{block}" if base else block
    return MemoryInjectionResult(
        system_prompt=with_preferences(prompt),
        trace=trace,
        shared_experiences=shared_experiences,
        other_scope_experiences=other_scope_experiences,
    )


async def append_memory_context(
    system_prompt: str,
    *,
    bot_id: int,
    group_id: int | None,
    query_text: str,
    cfg: LlmConfig | None = None,
) -> str:
    result = await enrich_system_with_memory_context(
        system_prompt,
        bot_id=bot_id,
        group_id=group_id,
        query_text=query_text,
        cfg=cfg,
    )
    return result.system_prompt


@dataclass(frozen=True, slots=True)
class TurnRelationship:
    scope: tuple[int, int | None, int]
    profile: RelationshipProfile | None

    @property
    def affinity(self) -> float | None:
        return self.profile.affinity if self.profile else None


async def read_turn_relationship(bot_id: int, group_id: int | None, user_id: int, cfg: LlmConfig) -> TurnRelationship:
    scope = bot_id, group_id, user_id
    profile = None
    if user_id and cfg.llm_relationship_notes_enabled and can_read_persistent_memory(cfg):
        try:
            profile = await retrieve_relationship_profile(*scope, cfg=cfg)
        except Exception:
            log_rate_limited(logger, "warning", "llm.relationship.read", "Relationship lookup failed for this turn")
    return TurnRelationship(scope, profile)


def build_speaker_only_relationship_result(
    system_prompt: str = "",
    *,
    speaker_card: str = "",
    speaker_nickname: str = "",
    skipped_short_social_turn: bool = False,
) -> RelationshipInjectionResult:
    clean_card = sanitize_member_name(speaker_card)
    clean_nick = sanitize_member_name(speaker_nickname)
    speaker_line = format_speaker_identity_line(card=clean_card, nickname=clean_nick)
    trace: dict[str, Any] = {
        "hit_count": 0,
        "sources": ["speaker_identity"] if speaker_line else [],
        "entries": [],
        "fallback": False,
        **({"skipped_short_social_turn": True} if skipped_short_social_turn else {}),
    }
    if clean_card:
        trace["speaker_card"] = clean_card
    if clean_nick:
        trace["speaker_nickname"] = clean_nick
    if not speaker_line:
        return RelationshipInjectionResult(system_prompt=system_prompt, trace=trace)
    block = f"【与当前对话者的关系备注 — {_RELATIONSHIP_PRIORITY_HINT}】\n{speaker_line}"
    base = (system_prompt or "").rstrip()
    prompt = f"{base}\n\n{block}" if base else block
    return RelationshipInjectionResult(system_prompt=prompt, trace=trace)


async def enrich_system_with_relationship_context(
    system_prompt: str,
    *,
    bot_id: int,
    group_id: int | None,
    user_id: int,
    cfg: LlmConfig | None = None,
    include_fallback: bool = True,
    compact: bool = False,
    query_text: str = "",
    turn_relationship: TurnRelationship | None = None,
    speaker_card: str = "",
    speaker_nickname: str = "",
) -> RelationshipInjectionResult:
    c = cfg or get_llm_config()
    clean_card = sanitize_member_name(speaker_card)
    clean_nick = sanitize_member_name(speaker_nickname)
    speaker_line = format_speaker_identity_line(card=clean_card, nickname=clean_nick)
    if not can_read_persistent_memory(c) or not c.llm_relationship_notes_enabled or not user_id:
        return build_speaker_only_relationship_result(
            system_prompt,
            speaker_card=clean_card,
            speaker_nickname=clean_nick,
        )
    if turn_relationship is None or turn_relationship.scope != (bot_id, group_id, user_id):
        turn_relationship = await read_turn_relationship(bot_id, group_id, user_id, c)
    profile = turn_relationship.profile
    lines: list[str] = []
    sources: list[str] = []
    entries: list[dict[str, str]] = []
    fallback = False
    preferred_name = ""
    source_facts = ()
    has_persisted_relation = False
    if speaker_line:
        lines.append(speaker_line)
        sources.append("speaker_identity")
    if profile is not None and profile.has_facts:
        safe = sanitize_prompt_block(profile.content, max_len=c.llm_relationship_content_max_len)
        if safe:
            view = parse_relationship_fact_view(safe)
            source_facts = tuple(view.facts)
            preferred_name = view.preferred_name
            facts, guidance = build_relationship_render_parts(view, compact=compact)
            rendered = [f"- {item}" for item in facts] + [f"- {hint}" for hint in guidance]
            lines.extend(rendered)
            if rendered:
                has_persisted_relation = True
                sources.append("relationship_note")
                entries.append({"source": "relationship_note", "content": safe[:120]})
    affinity = float(profile.affinity) if profile is not None else 0.0
    if profile is not None and (profile.has_facts or affinity != 0.0):
        level = affinity_level(affinity)
        hint = _AFFINITY_HINTS[level]
        if SERIOUS_TURN_RE.search(str(query_text or "")):
            hint = "对方现在需要认真回应，先收住玩笑和调侃，别让关系梗盖过当下请求。"
        else:
            hint += "是否调侃只看最近几轮是否真的互相开玩笑；对方认真、低落或叫停时马上收住。"
        lines.append(f"- 互动分寸：{hint}")
        has_persisted_relation = True
        sources.append("relationship_affinity")
        entries.append({"source": "relationship_affinity", "content": level})
    if not has_persisted_relation and include_fallback:
        lines.append(f"- {_RELATIONSHIP_FALLBACK}")
        sources.append("relationship_fallback")
        entries.append({"source": "relationship_fallback", "content": _RELATIONSHIP_FALLBACK[:120]})
        fallback = True
    if not lines:
        return RelationshipInjectionResult(
            system_prompt=system_prompt,
            trace={"hit_count": 0, "sources": [], "entries": [], "fallback": False},
        )
    block = f"【与当前对话者的关系备注 — {_RELATIONSHIP_PRIORITY_HINT}】\n" + "\n".join(lines)
    base = (system_prompt or "").rstrip()
    prompt = f"{base}\n\n{block}" if base else block
    hit_count = 1 if has_persisted_relation else 0
    note_source = str(profile.source or "").strip() if profile is not None else ""
    warmth_delta = float(profile.warmth_delta) if profile is not None else 0.0
    assertiveness_delta = float(profile.assertiveness_delta) if profile is not None else 0.0
    trace: dict[str, Any] = {
        "hit_count": hit_count,
        "sources": sources,
        "entries": entries,
        "fallback": fallback,
        "affinity": affinity,
        "note_source": note_source or ("fallback" if fallback else ""),
        "preferred_name": preferred_name,
        "warmth_delta": warmth_delta,
        "assertiveness_delta": assertiveness_delta,
    }
    if clean_card:
        trace["speaker_card"] = clean_card
    if clean_nick:
        trace["speaker_nickname"] = clean_nick
    logger.debug(
        "Relationship injection for bot [{}], group [{}], and user [{}] had hit [{}], fallback [{}], note source [{}], "
        "warmth delta [{}], and assertiveness delta [{}]",
        bot_id,
        group_id,
        user_id,
        hit_count,
        fallback,
        trace["note_source"],
        warmth_delta,
        assertiveness_delta,
    )
    return RelationshipInjectionResult(system_prompt=prompt, trace=trace, source_facts=source_facts)


async def append_relationship_context(
    system_prompt: str,
    *,
    bot_id: int,
    group_id: int | None,
    user_id: int,
    cfg: LlmConfig | None = None,
) -> str:
    """把当前说话人的稳定关系备注追加到 system prompt（高门槛层，单条）。"""
    result = await enrich_system_with_relationship_context(
        system_prompt,
        bot_id=bot_id,
        group_id=group_id,
        user_id=user_id,
        cfg=cfg,
    )
    return result.system_prompt


async def enrich_system_with_person_facts(
    system_prompt: str,
    *,
    bot_id: int,
    group_id: int | None,
    user_id: int,
    cfg: LlmConfig | None = None,
    query_text: str | None = None,
    exclude_facts: tuple[str, ...] = (),
) -> PersonFactsInjectionResult:
    if not group_id or not user_id:
        return PersonFactsInjectionResult(system_prompt=system_prompt)
    facts = await asyncio.to_thread(
        retrieve_person_facts_for_prompt,
        bot_id=bot_id,
        group_id=group_id,
        user_id=user_id,
        query_text=query_text,
        exclude_facts=exclude_facts,
    )
    if not facts:
        return PersonFactsInjectionResult(system_prompt=system_prompt)
    block = "【当前对话者的稳定偏好 — 仅供参考】\n" + "\n".join(f"- {fact}" for fact in facts)
    base = (system_prompt or "").rstrip()
    return PersonFactsInjectionResult(
        system_prompt=f"{base}\n\n{block}" if base else block,
        trace={"hit_count": len(facts), "sources": ["person_fact"]},
    )

"""Context assembly entry points for LLM products."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from pallas.product.llm.group_timeline import explicitly_stops_joke
from pallas.product.llm.knowledge.inject import enrich_system_with_knowledge_sources, looks_like_invite_topic
from pallas.product.llm.memory import (
    enrich_system_with_memory_context,
    enrich_system_with_person_facts,
    enrich_system_with_relationship_context,
)
from pallas.product.llm.memory.inject import (
    MemoryInjectionResult,
    PersonFactsInjectionResult,
    build_speaker_only_relationship_result,
    format_memory_blocks,
    is_global_experience,
    is_group_shared_experience,
    memory_source_section,
    memory_trace_entry,
)
from pallas.product.llm.memory.planner import group_reference_query
from pallas.product.llm.memory.retrieve import canonical_memory_source
from pallas.product.persona.prompt_guard import sanitize_prompt_block

if TYPE_CHECKING:
    from collections.abc import Sequence

    from pallas.product.llm.memory.inject import TurnRelationship
    from pallas.product.llm.session_models import LlmChatTurn


_EXPLICIT_RECALL_CUES = ("记得", "以前", "上次", "曾经", "之前", "过去", "那次", "当时", "那天", "回忆")
_PERSON_SWITCH_CUES = ("换人", "换一个人", "换个对象")


def _is_explicit_memory_recall(query_text: str) -> bool:
    text = str(query_text or "").casefold()
    return any(cue in text for cue in _EXPLICIT_RECALL_CUES)


def progress_history(text: str, recent_turns: Sequence[LlmChatTurn]) -> list[LlmChatTurn] | None:
    """独立进展仅保留本人相关问答；None 表示沿用常规上下文。"""
    from pallas.product.llm.memory.followup_guard import allows_topic_followup, episode_topics
    from pallas.product.llm.memory.retrieve import tokenize_for_memory
    from pallas.product.llm.reply_necessity import looks_like_shared_achievement
    from pallas.product.llm.session_models import is_session_summary_turn

    plain = text.strip().rstrip("。！!~～")
    if (
        _is_explicit_memory_recall(plain)
        or plain.endswith(("?", "？"))
        or plain.startswith(("我也", "我还", "他也", "她也", "那我", "刚才", "接着"))
    ):
        return None
    if not (looks_like_shared_achievement(plain) or re.search(r"(?:考完|拿到|做完|写完|完成).{2,}$", plain)):
        return None
    subject = re.sub(
        r"我[的们]?|刚刚?|今天|终于|已经|第一次|成功|考完|拿到|做完|写完|完成|通过|上线|出窑|了", " ", plain
    )
    topics = tokenize_for_memory(subject)
    if not topics:
        return None
    exchanges: list[list[LlmChatTurn]] = []
    for turn in recent_turns:
        if turn.role == "user":
            exchanges.append([] if is_session_summary_turn(turn) else [turn])
        elif exchanges and exchanges[-1] and turn.user_id == exchanges[-1][0].user_id:
            exchanges[-1].append(turn)
    selected = []
    previous_reply = None
    for exchange in exchanges:
        if not exchange:
            previous_reply = None
            continue
        user = exchange[0]
        if any(topics & tokenize_for_memory(turn.content) for turn in exchange):
            selected.extend(exchange)
            previous_reply = exchange[-1] if exchange[-1].role == "assistant" else None
            continue
        if (
            previous_reply
            and previous_reply.user_id == user.user_id
            and 0 <= user.created_at - previous_reply.created_at <= 120
            and allows_topic_followup(user.content)
            and episode_topics(previous_reply.content) & episode_topics(user.content)
        ):
            selected.extend(exchange)
        previous_reply = None
    return selected


def _allow_shared_experiences(query_text: str, group_timeline: str) -> bool:
    current = str(query_text or "").casefold()
    if any(cue in current for cue in _PERSON_SWITCH_CUES):
        return False

    return not any(
        explicitly_stops_joke(line.casefold())
        for line in (current.splitlines() or [current]) + str(group_timeline or "").splitlines()
    )


def _normalized_context_text(text: str) -> str:
    return " ".join(str(text or "").split()).strip().rstrip("。！？!?，,、").strip()


def _contains_exact_context_text(candidate: str, blocks: Sequence[str]) -> bool:
    needle = _normalized_context_text(candidate)
    if not needle:
        return False
    for block in blocks:
        for raw_line in str(block or "").splitlines():
            line = raw_line.strip()
            if line.startswith("- "):
                line = line[2:].strip()
            if _normalized_context_text(line) == needle:
                return True
            for separator in ("：", ":"):
                if separator in line and _normalized_context_text(line.split(separator, 1)[1]) == needle:
                    return True
    return False


def group_summary_matches_topic(topic: str, content: str) -> bool:
    """检查当前话题与群摘要正文是否有去噪后的词面交集。"""
    from pallas.product.llm.memory.followup_guard import episode_topics

    return bool(episode_topics(topic) & episode_topics(content))


def _select_group_experiences(
    candidates: Sequence[dict[str, Any]],
    *,
    bot_id: int,
    group_id: int,
    user_id: int = 0,
    query_text: str = "",
    topic: str,
    explicit_memory_recall: bool = False,
    followup_entry_ids: list[str] | None = None,
    max_items: int | None,
    max_len: int,
    exclude_texts: Sequence[str],
) -> list[dict[str, Any]]:
    from pallas.product.llm.memory.followup_guard import (
        followup_entry_id,
        is_personal_followup_eligible,
        is_personal_memory_item,
    )

    selected: list[dict[str, Any]] = []
    excluded = list(exclude_texts)
    for item in candidates:
        if not is_group_shared_experience(item, bot_id=bot_id, group_id=group_id):
            continue
        is_followup_item = False
        if is_personal_memory_item(item):
            if item.get("subject_user_id") is not None and item["subject_user_id"] != user_id:
                continue
            if explicit_memory_recall:
                is_followup_item = False
            elif user_id and is_personal_followup_eligible(
                item,
                bot_id=bot_id,
                group_id=group_id,
                user_id=user_id,
                query_text=query_text,
            ):
                is_followup_item = True
            else:
                continue
        content = sanitize_prompt_block(str(item.get("content") or ""), max_len=max_len)
        if not content or _contains_exact_context_text(content, excluded):
            continue
        if (
            not explicit_memory_recall
            and not is_followup_item
            and canonical_memory_source(item.get("source")) == "auto_episode_summary"
            and not group_summary_matches_topic(topic, content)
        ):
            continue
        selected.append({**item, "content": content})
        if is_followup_item and followup_entry_ids is not None:
            followup_entry_ids.append(followup_entry_id(item))
        excluded.append(content)
        if max_items is not None and len(selected) >= max_items:
            break
    return selected


def _select_global_experiences(
    candidates: Sequence[dict[str, Any]],
    *,
    bot_id: int,
    max_len: int,
    exclude_texts: Sequence[str],
) -> list[dict[str, Any]]:
    selected: list[dict[str, Any]] = []
    excluded = list(exclude_texts)
    for item in candidates:
        if not is_global_experience(item, bot_id=bot_id):
            continue
        content = sanitize_prompt_block(str(item.get("content") or ""), max_len=max_len)
        if not content or _contains_exact_context_text(content, excluded):
            continue
        selected.append({**item, "content": content})
        excluded.append(content)
    return selected


def _update_memory_injection_trace(
    memory_result: MemoryInjectionResult,
    *,
    injected_experiences: Sequence[dict[str, Any]],
) -> None:
    entries = memory_result.trace.get("entries")
    if not isinstance(entries, list):
        return
    injected_ids = {str(memory_trace_entry(item)["entry_id"]) for item in injected_experiences}
    actual_entries = [
        entry
        for entry in entries
        if memory_source_section(str(entry.get("source") or "")) != "【已确认群事件】"
        or str(entry.get("entry_id") or "") in injected_ids
    ]
    memory_result.trace["entries"] = actual_entries
    memory_result.trace["hit_count"] = len(actual_entries)
    memory_result.trace["sources"] = sorted({str(entry.get("source") or "memory") for entry in actual_entries})


async def assemble_group_experience_context(
    *,
    memory_result: MemoryInjectionResult,
    bot_id: int,
    group_id: int,
    user_id: int,
    query_text: str,
    topic: str,
    group_timeline: str,
    existing_context: Sequence[str],
    explicit_memory_recall: bool,
    max_len: int,
) -> tuple[str, str, int]:
    from pallas.product.llm.memory.followup_guard import closed_followup_ids, progress_target

    closed = closed_followup_ids(
        query_text, memory_result.shared_experiences, bot_id=bot_id, group_id=group_id, user_id=user_id
    )
    if closed:
        memory_result.trace["closed_followup_ids"] = closed
    can_recall_shared = not closed and _allow_shared_experiences(query_text, group_timeline)
    if can_recall_shared and not explicit_memory_recall and user_id:
        memory_result.progress_target = progress_target(
            memory_result.shared_experiences, (bot_id, group_id, user_id), query_text
        )
    followup_entry_ids: list[str] = []
    selected = (
        _select_group_experiences(
            memory_result.shared_experiences,
            bot_id=bot_id,
            group_id=group_id,
            user_id=user_id,
            query_text=query_text,
            topic=topic,
            explicit_memory_recall=explicit_memory_recall,
            followup_entry_ids=followup_entry_ids,
            max_items=None if explicit_memory_recall else 1,
            max_len=max_len,
            exclude_texts=existing_context,
        )
        if can_recall_shared
        else []
    )
    if followup_entry_ids:
        memory_result.trace["followup_entry_ids"] = sorted(set(followup_entry_ids))
        memory_result.followup_content = selected[0]["content"]
    selected_global = (
        _select_global_experiences(
            memory_result.other_scope_experiences,
            bot_id=bot_id,
            max_len=max_len,
            exclude_texts=[*existing_context, *(str(item.get("content") or "") for item in selected)],
        )
        if can_recall_shared and explicit_memory_recall
        else []
    )
    memory = memory_result.system_prompt
    if selected:
        block = format_memory_blocks(
            selected, max_len=max_len, group_scoped_experience=True, explicit_recall=explicit_memory_recall
        )
        memory = "\n\n".join(part for part in (memory, block) if part)
    if selected_global:
        block = format_memory_blocks(selected_global, max_len=max_len, other_scope_experience=True)
        memory = "\n\n".join(part for part in (memory, block) if part)
    _update_memory_injection_trace(
        memory_result,
        injected_experiences=[*selected, *selected_global],
    )
    if not can_recall_shared or (selected and not explicit_memory_recall):
        return memory, "", 0
    mid_term, injected_count = await recall_mid_term_block(
        bot_id=bot_id,
        group_id=group_id,
        user_id=user_id,
        query_text=topic,
        max_items=3 if explicit_memory_recall else 1,
        exclude_texts=[
            *existing_context,
            *(str(item.get("content") or "") for item in selected),
            *(str(item.get("content") or "") for item in selected_global),
        ],
        require_group_scope=True,
    )
    return memory, mid_term, injected_count


@dataclass(frozen=True)
class ChatContextBundle:
    """Retrieved reference blocks kept separate until prompt assembly."""

    memory: str = ""
    group_timeline: str = ""
    knowledge: str = ""
    relationship: str = ""
    person_facts: str = ""
    mid_term: str = ""
    jargon: str = ""
    knowledge_retrieval_trace: dict[str, Any] = field(default_factory=dict)
    hybrid_retrieval_trace: dict[str, Any] = field(default_factory=dict)
    relationship_trace: dict[str, Any] = field(default_factory=dict)
    auto_person_facts_injected_count: int | None = None
    personal_old_topics_injected_count: int | None = None
    followup_memory_entry_ids: tuple[str, ...] = ()
    followup_content: str = ""
    progress_target: tuple[int, str] | None = None
    stage_durations_ms: dict[str, int] = field(default_factory=dict)

    async def with_active_plan(
        self, plan: dict[str, Any], turns: list[LlmChatTurn], text: str, *, checkin: bool, max_len: int
    ) -> ChatContextBundle | None:
        from pallas.product.llm.memory.followup_guard import (
            checkin_resolved,
            confirm_active_plan,
            confirm_plan_history,
            episode_origin,
            is_bare_result,
        )

        entry_id = str(plan["id"])
        if self.followup_memory_entry_ids:
            if checkin or is_bare_result(text) or self.followup_memory_entry_ids != (entry_id,):
                return None
            return self
        memory = self.memory
        if checkin:
            if checkin_resolved(plan, turns) or not await confirm_active_plan(plan):
                return None
            original = episode_origin(plan["content"])
            if original not in memory and not any(original in turn.content for turn in turns):
                block = format_memory_blocks([plan], max_len=max_len, group_scoped_experience=True)
                if not block:
                    return None
                memory = "\n\n".join(filter(None, (memory, block)))
        elif not await confirm_plan_history(plan, turns):
            return None
        return replace(self, memory=memory, followup_memory_entry_ids=(entry_id,), followup_content=plan["content"])

    def blocks(self) -> list[str]:
        # 检索块在前、群时间线在后：时间线随群内新消息变化最频繁，
        # 靠后可让前缀缓存命中更长的稳定段。
        return [
            self.memory,
            self.knowledge,
            self.relationship,
            self.person_facts,
            self.mid_term,
            self.jargon,
            self.group_timeline,
        ]


async def assemble_direct_chat_context(
    *,
    bot_id: int,
    group_id: int | None,
    user_id: int,
    query_text: str,
    cfg: Any,
    allow_persistent_memory: bool = True,
    group_timeline: str = "",
    recent_user_turns: Sequence[LlmChatTurn] | None = None,
    quoted_topic: str | None = None,
    event_time: int | None = None,
    relationship_override: str | None = None,
    turn_relationship: TurnRelationship | None = None,
    speaker_card: str = "",
    speaker_nickname: str = "",
) -> ChatContextBundle:
    """Retrieve each context source without deciding prompt order or layout."""

    stage_durations_ms: dict[str, int] = {}
    topic = query_text
    if allow_persistent_memory and group_id:
        topic = group_reference_query(
            query_text,
            quoted_topic=quoted_topic,
            recent_turns=recent_user_turns,
            user_id=user_id,
            event_time=event_time,
        )
    group_experience_context = bool(allow_persistent_memory and group_id and int(group_id) > 0)
    explicit_memory_recall = _is_explicit_memory_recall(query_text)
    started = time.perf_counter()
    memory_result = await enrich_system_with_memory_context(
        "",
        bot_id=bot_id,
        group_id=group_id,
        user_id=user_id,
        query_text=query_text,
        cfg=cfg,
        allow_persistent_memory=allow_persistent_memory,
        defer_shared_experiences=group_experience_context,
        include_global_experiences=explicit_memory_recall,
    )
    stage_durations_ms["memory"] = int((time.perf_counter() - started) * 1000)
    started = time.perf_counter()
    # 明确引用了别的话题或引用不可确认时，不能沿用上一轮的邀请意图。
    carry_history = quoted_topic is None or looks_like_invite_topic(quoted_topic)
    knowledge_result = await enrich_system_with_knowledge_sources(
        "",
        bot_id=bot_id,
        group_id=group_id,
        user_id=user_id,
        query_text=query_text,
        cfg=cfg,
        recent_user_turns=recent_user_turns if carry_history else None,
    )
    stage_durations_ms["knowledge"] = int((time.perf_counter() - started) * 1000)
    if allow_persistent_memory and group_id is not None and user_id:
        started = time.perf_counter()
        rel_kwargs: dict[str, Any] = {
            "bot_id": bot_id,
            "group_id": group_id,
            "user_id": user_id,
            "cfg": cfg,
            "include_fallback": False,
            "compact": True,
            "query_text": query_text,
            "turn_relationship": turn_relationship,
        }
        if speaker_card or speaker_nickname:
            rel_kwargs["speaker_card"] = speaker_card
            rel_kwargs["speaker_nickname"] = speaker_nickname
        relationship_result = await enrich_system_with_relationship_context("", **rel_kwargs)
        stage_durations_ms["relationship"] = int((time.perf_counter() - started) * 1000)
    else:
        relationship_result = build_speaker_only_relationship_result(
            "",
            speaker_card=speaker_card,
            speaker_nickname=speaker_nickname,
            skipped_short_social_turn=not allow_persistent_memory,
        )
        stage_durations_ms["relationship"] = 0
    auto_person_facts_injected_count: int | None = None
    personal_old_topics_injected_count: int | None = None
    if allow_persistent_memory and (not group_id or topic):
        started = time.perf_counter()
        person_facts_result = await enrich_system_with_person_facts(
            "",
            bot_id=bot_id,
            group_id=group_id,
            user_id=user_id,
            cfg=cfg,
            query_text=topic,
            exclude_facts=() if relationship_override in {"disable", "replace"} else relationship_result.source_facts,
        )
        hit_count = person_facts_result.trace.get("hit_count")
        if isinstance(hit_count, int) and not isinstance(hit_count, bool) and hit_count >= 0:
            auto_person_facts_injected_count = hit_count
        elif not person_facts_result.system_prompt:
            auto_person_facts_injected_count = 0
        stage_durations_ms["person_facts"] = int((time.perf_counter() - started) * 1000)
        started = time.perf_counter()
        if group_experience_context:
            existing_context = [
                query_text,
                quoted_topic or "",
                group_timeline,
                memory_result.system_prompt,
                knowledge_result.system_prompt,
                relationship_result.system_prompt,
                person_facts_result.system_prompt,
                *(turn.content for turn in recent_user_turns or ()),
            ]
            memory_text, mid_term_block, personal_old_topics_injected_count = await assemble_group_experience_context(
                memory_result=memory_result,
                bot_id=bot_id,
                group_id=int(group_id),
                user_id=user_id,
                query_text=query_text,
                topic=topic,
                group_timeline=group_timeline,
                existing_context=existing_context,
                explicit_memory_recall=explicit_memory_recall,
                max_len=cfg.llm_memory_content_max_len,
            )
        else:
            memory_text = memory_result.system_prompt
            mid_term_block, personal_old_topics_injected_count = await recall_mid_term_block(
                bot_id=bot_id,
                group_id=group_id,
                user_id=user_id,
                query_text=topic,
            )
        stage_durations_ms["mid_term"] = int((time.perf_counter() - started) * 1000)
    else:
        skipped_trace = {"hit_count": 0, "sources": [], "skipped_short_social_turn": True}
        person_facts_result = PersonFactsInjectionResult(system_prompt="", trace=skipped_trace)
        auto_person_facts_injected_count = 0
        personal_old_topics_injected_count = 0
        stage_durations_ms["person_facts"] = 0
        memory_text = memory_result.system_prompt
        mid_term_block = ""
        stage_durations_ms["mid_term"] = 0
        if group_experience_context:
            _update_memory_injection_trace(memory_result, injected_experiences=[])
    from pallas.product.llm.knowledge.embedding_client import embedding_capability_trace
    from pallas.product.llm.knowledge.vector_backend import vector_retrieve_mode

    capability = {
        "retrieve_mode": vector_retrieve_mode(cfg),
        **embedding_capability_trace(cfg),
    }
    jargon_block = ""
    if group_id and int(group_id) > 0:
        started = time.perf_counter()
        from pallas.product.jargon import resolve_jargon_prompt_block

        jargon_block, _matched_jargon = resolve_jargon_prompt_block(
            int(group_id),
            [query_text, quoted_topic]
            if quoted_topic is not None
            else [query_text, group_timeline, *(turn.content for turn in recent_user_turns or ())],
        )
        stage_durations_ms["jargon"] = int((time.perf_counter() - started) * 1000)
    else:
        stage_durations_ms["jargon"] = 0
    memory_result.trace.update(capability)
    knowledge_result.trace.update(capability)
    followup_memory_entry_ids = tuple(
        str(item) for item in (memory_result.trace.get("followup_entry_ids") or ()) if str(item).strip()
    )
    hybrid_trace = {
        "retrieve_mode": capability["retrieve_mode"],
        "sources": [
            source
            for source, trace in (
                ("memory", memory_result.trace),
                ("knowledge", knowledge_result.trace),
                ("relationship", relationship_result.trace),
                ("person_facts", person_facts_result.trace),
            )
            if int(trace.get("hit_count") or 0) > 0
        ],
        "memory": memory_result.trace,
        "knowledge": knowledge_result.trace,
        "relationship": relationship_result.trace,
    }
    return ChatContextBundle(
        memory=memory_text,
        group_timeline=group_timeline,
        knowledge=knowledge_result.system_prompt,
        relationship=relationship_result.system_prompt,
        person_facts=person_facts_result.system_prompt,
        mid_term=mid_term_block,
        jargon=jargon_block,
        knowledge_retrieval_trace=knowledge_result.trace,
        hybrid_retrieval_trace=hybrid_trace,
        relationship_trace=relationship_result.trace,
        auto_person_facts_injected_count=auto_person_facts_injected_count,
        personal_old_topics_injected_count=personal_old_topics_injected_count,
        followup_memory_entry_ids=followup_memory_entry_ids,
        followup_content=memory_result.followup_content,
        progress_target=memory_result.progress_target,
        stage_durations_ms=stage_durations_ms,
    )


async def recall_mid_term_block(
    *,
    bot_id: int,
    group_id: int | None,
    user_id: int,
    query_text: str,
    max_items: int = 3,
    exclude_texts: Sequence[str] = (),
    require_group_scope: bool = False,
) -> tuple[str, int]:
    """按当前话题召回历史会话摘要，拼成「【相关旧话题】」注入块。"""
    from pallas.product.llm.memory.mid_term import recall_related_mid_term_summaries

    recalled = await recall_related_mid_term_summaries(
        bot_id=int(bot_id),
        group_id=group_id,
        user_id=int(user_id),
        query_text=query_text,
        limit=3,
    )
    if not recalled:
        return "", 0
    lines = ["【相关旧话题】", "- 以下来自更早的对话摘要，仅在话题相关时参考："]
    if require_group_scope:
        lines[1] = "- 以下来自当前用户在本群的历史会话摘要，仅作为个人旧话题线索，不证明全群共同经历："
    selected = 0
    for item in recalled:
        if require_group_scope:
            try:
                in_scope = (
                    int(item.get("bot_id") or 0) == int(bot_id)
                    and int(item.get("group_id") or 0) == int(group_id or 0)
                    and int(item.get("user_id") or 0) == int(user_id)
                    and int(group_id or 0) > 0
                )
            except (TypeError, ValueError):
                in_scope = False
            if not in_scope:
                continue
        body = str(item.get("summary") or "").strip()[:160]
        if not body or (require_group_scope and _contains_exact_context_text(body, (*exclude_texts, *lines))):
            continue
        lines.append(f"- {body}")
        selected += 1
        if selected >= max(1, min(int(max_items), 3)):
            break
    return ("\n".join(lines), selected) if selected else ("", 0)

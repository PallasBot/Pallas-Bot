from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from pallas.product.llm.assembler.context import assemble_direct_chat_context, recall_mid_term_block
from pallas.product.llm.config import LlmConfig
from pallas.product.llm.knowledge.models import KnowledgeInjectionResult
from pallas.product.llm.memory.inject import (
    MemoryInjectionResult,
    PersonFactsInjectionResult,
    RelationshipInjectionResult,
    enrich_system_with_memory_context,
    memory_trace_entry,
)


def group_event(content: str, *, group_id: int = 42, source: str = "auto_episode") -> dict:
    return {
        "bot_id": 1,
        "group_id": group_id,
        "visibility": "group" if group_id else "private",
        "source": source,
        "content": content,
        "score": 80,
    }


def group_summary(content: str, *, group_id: int = 42, user_id: int = 7) -> dict:
    return {
        "bot_id": 1,
        "group_id": group_id,
        "user_id": user_id,
        "summary": content,
    }


def patch_context(
    monkeypatch,
    *,
    events=(),
    other_scope_events=(),
    memory="",
    knowledge="",
    relationship="",
    person_facts="",
    trace=None,
):
    monkeypatch.setattr(
        "pallas.product.llm.assembler.context.enrich_system_with_memory_context",
        AsyncMock(
            return_value=MemoryInjectionResult(
                system_prompt=memory,
                shared_experiences=list(events),
                other_scope_experiences=list(other_scope_events),
                trace=trace or {"hit_count": 0, "sources": [], "entries": []},
            )
        ),
    )
    monkeypatch.setattr(
        "pallas.product.llm.assembler.context.enrich_system_with_knowledge_sources",
        AsyncMock(return_value=KnowledgeInjectionResult(system_prompt=knowledge)),
    )
    monkeypatch.setattr(
        "pallas.product.llm.assembler.context.enrich_system_with_relationship_context",
        AsyncMock(return_value=RelationshipInjectionResult(system_prompt=relationship)),
    )
    monkeypatch.setattr(
        "pallas.product.llm.assembler.context.enrich_system_with_person_facts",
        AsyncMock(return_value=PersonFactsInjectionResult(system_prompt=person_facts)),
    )
    monkeypatch.setattr("pallas.product.llm.knowledge.embedding_client.embedding_capability_trace", lambda _cfg: {})
    monkeypatch.setattr("pallas.product.llm.knowledge.vector_backend.vector_retrieve_mode", lambda _cfg: "keyword")


async def assemble(query: str, *, group_timeline: str = ""):
    return await assemble_direct_chat_context(
        bot_id=1,
        group_id=42,
        user_id=7,
        query_text=query,
        cfg=LlmConfig(llm_chat_enabled=True, llm_knowledge_sources_enabled=False),
        group_timeline=group_timeline,
    )


@pytest.mark.asyncio
async def test_automatic_group_context_prefers_one_group_event_over_old_topics(monkeypatch):
    patch_context(
        monkeypatch,
        events=[
            group_event("群里周五抽卡出了限定角色"),
            group_event("大家约好周末继续抽卡"),
        ],
    )
    recalled = AsyncMock(
        return_value=[
            group_summary("群里周五抽卡出了限定角色"),
            group_summary("上次大家在讨论抽卡"),
        ]
    )
    monkeypatch.setattr("pallas.product.llm.memory.mid_term.recall_related_mid_term_summaries", recalled)

    context = await assemble("这次抽卡结果怎么样？")

    assert context.memory.count("【已确认群事件】") == 1
    assert "群里周五抽卡出了限定角色" in context.memory
    assert "大家约好周末继续抽卡" not in context.memory
    assert not context.mid_term
    recalled.assert_not_awaited()


@pytest.mark.asyncio
async def test_automatic_group_context_uses_at_most_one_scoped_old_topic(monkeypatch):
    patch_context(monkeypatch)
    recalled = AsyncMock(
        return_value=[
            group_summary("本群上次聊过抽卡概率"),
            group_summary("私聊里提过的抽卡计划", group_id=0),
            group_summary("另一位群友的抽卡经历", user_id=8),
            group_summary("本群之前约好周末继续抽卡"),
        ]
    )
    monkeypatch.setattr("pallas.product.llm.memory.mid_term.recall_related_mid_term_summaries", recalled)

    context = await assemble("抽卡概率怎么算？")

    assert "本群上次聊过抽卡概率" in context.mid_term
    assert "本群之前约好周末继续抽卡" not in context.mid_term
    assert "私聊里提过的抽卡计划" not in context.mid_term
    assert "另一位群友的抽卡经历" not in context.mid_term
    assert "不证明全群共同经历" in context.mid_term


@pytest.mark.asyncio
async def test_private_mid_term_recall_keeps_existing_duplicate_behavior(monkeypatch):
    monkeypatch.setattr(
        "pallas.product.llm.memory.mid_term.recall_related_mid_term_summaries",
        AsyncMock(
            return_value=[
                {"summary": "私聊中的同一条摘要"},
                {"summary": "私聊中的同一条摘要"},
            ]
        ),
    )

    block, injected_count = await recall_mid_term_block(bot_id=1, group_id=None, user_id=7, query_text="摘要")

    assert block.count("私聊中的同一条摘要") == 2
    assert injected_count == 2


@pytest.mark.asyncio
async def test_explicit_group_recall_keeps_results_and_dedupes_exact_repeats(monkeypatch):
    global_event = group_event("Bot 全局记忆里的抽卡旧事", group_id=0)
    global_event["visibility"] = "bot_global"
    patch_context(
        monkeypatch,
        events=[
            group_event("群里周五抽卡出了限定角色"),
            group_event("大家约好周末继续抽卡", source="auto_episode_summary"),
        ],
        other_scope_events=[global_event],
        memory="【用户明确教导】\n- 抽卡先确认卡池",
        knowledge="【相关知识】\n- 抽卡概率说明",
    )
    recalled = AsyncMock(
        return_value=[
            group_summary("群里周五抽卡出了限定角色"),
            group_summary("群里之前提过保底规则"),
            group_summary("周末继续抽卡"),
        ]
    )
    monkeypatch.setattr("pallas.product.llm.memory.mid_term.recall_related_mid_term_summaries", recalled)

    context = await assemble(
        "记得上次群里抽卡发生了什么吗？",
        group_timeline="【刚才的群聊】\n- 阿禾：群里周五抽卡出了限定角色",
    )

    assert context.memory.count("【已确认群事件】") == 1
    assert "群里周五抽卡出了限定角色" not in context.memory
    assert "大家约好周末继续抽卡" in context.memory
    assert "【其他范围旧事】" in context.memory
    assert "Bot 全局记忆里的抽卡旧事" in context.memory
    assert "群里之前提过保底规则" in context.mid_term
    assert "周末继续抽卡" in context.mid_term
    assert context.mid_term.count("- ") == 3  # heading note plus two distinct summaries
    assert "抽卡先确认卡池" in context.memory
    assert "抽卡概率说明" in context.knowledge


@pytest.mark.asyncio
async def test_unrelated_mentions_do_not_block_explicit_recall(monkeypatch):
    patch_context(monkeypatch, events=[group_event("群里之前聊过抽卡梗")])
    recalled = AsyncMock(return_value=[group_summary("当前用户在本群问过抽卡概率")])
    monkeypatch.setattr("pallas.product.llm.memory.mid_term.recall_related_mid_term_summaries", recalled)

    context = await assemble(
        "记得上次抽卡梗吗？",
        group_timeline="【刚才的群聊】\n- 阿禾：@小明 他们在聊别的话题",
    )

    assert "群里之前聊过抽卡梗" in context.memory
    assert "当前用户在本群问过抽卡概率" in context.mid_term
    recalled.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query", "timeline"),
    [
        ("别再拿抽卡开玩笑了", ""),
        ("换人了，他来聊抽卡", ""),
        ("抽卡概率怎么算？", "【刚才的群聊】\n- 阿禾：别拿抽卡开玩笑了"),
    ],
)
async def test_group_context_suppresses_old_experience_on_stop_or_person_switch(
    monkeypatch,
    query,
    timeline,
):
    patch_context(monkeypatch, events=[group_event("阿禾上次开玩笑说谁抽卡谁是狗")])
    recalled = AsyncMock(return_value=[group_summary("阿禾上次开玩笑说谁抽卡谁是狗")])
    monkeypatch.setattr("pallas.product.llm.memory.mid_term.recall_related_mid_term_summaries", recalled)

    context = await assemble(query, group_timeline=timeline)

    assert not context.mid_term
    assert "阿禾上次开玩笑说谁抽卡谁是狗" not in context.memory
    recalled.assert_not_awaited()


@pytest.mark.asyncio
async def test_group_event_echoed_in_scene_is_not_repeated(monkeypatch):
    patch_context(monkeypatch, events=[group_event("群里约好周末继续抽卡")])
    recalled = AsyncMock(return_value=[group_summary("群里之前说过保底概率")])
    monkeypatch.setattr("pallas.product.llm.memory.mid_term.recall_related_mid_term_summaries", recalled)

    context = await assemble(
        "周末继续抽卡？",
        group_timeline="【刚才的群聊】\n- 阿禾：群里约好周末继续抽卡",
    )

    assert "群里约好周末继续抽卡" not in context.memory
    assert "群里之前说过保底概率" in context.mid_term


@pytest.mark.asyncio
async def test_memory_injection_defers_only_current_groups_shared_events(monkeypatch):
    cfg = LlmConfig(llm_chat_enabled=True, llm_memory_rag_enabled=True, llm_memory_rag_min_score=0)
    global_event = group_event("Bot 全局范围的旧事件", group_id=0)
    global_event["visibility"] = "bot_global"
    monkeypatch.setattr("pallas.product.llm.memory.inject.can_read_persistent_memory", lambda _cfg=None: True)
    monkeypatch.setattr(
        "pallas.product.llm.memory.inject.retrieve_memory_hits",
        AsyncMock(
            return_value=[
                group_event("本群的抽卡事件"),
                group_event("私域的抽卡事件", group_id=0),
                global_event,
                group_event("明确教过的抽卡规则", source="teach"),
                group_event("卡池的 IP 知识", source="auto_ip_knowledge"),
            ]
        ),
    )

    result = await enrich_system_with_memory_context(
        "",
        bot_id=1,
        group_id=42,
        query_text="抽卡",
        cfg=cfg,
        defer_shared_experiences=True,
        include_global_experiences=True,
    )

    assert [item["content"] for item in result.shared_experiences] == ["本群的抽卡事件"]
    assert [item["content"] for item in result.other_scope_experiences] == ["Bot 全局范围的旧事件"]
    assert "明确教过的抽卡规则" in result.system_prompt
    assert "卡池的 IP 知识" in result.system_prompt
    assert "私域的抽卡事件" not in result.system_prompt


@pytest.mark.asyncio
async def test_automatic_group_trace_excludes_discarded_event_candidates(monkeypatch):
    event = group_event("群里周五抽卡出了限定角色")
    discarded_event = group_event("另一次群内抽卡事件")
    teach = {"source": "teach", "content": "先确认卡池"}
    knowledge = {"source": "auto_ip_knowledge", "content": "卡池概率说明"}
    patch_context(
        monkeypatch,
        events=[event, discarded_event],
        memory="【用户明确教导】\n- 先确认卡池\n\n【相关 IP 知识】\n- 卡池概率说明",
        trace={
            "hit_count": 4,
            "sources": ["auto_episode", "auto_ip_knowledge", "teach"],
            "entries": [
                memory_trace_entry(event),
                memory_trace_entry(discarded_event),
                memory_trace_entry(teach),
                memory_trace_entry(knowledge),
            ],
        },
    )
    monkeypatch.setattr(
        "pallas.product.llm.memory.mid_term.recall_related_mid_term_summaries",
        AsyncMock(return_value=[]),
    )

    context = await assemble("这次抽卡结果怎么样？")

    assert context.hybrid_retrieval_trace["memory"]["hit_count"] == 3
    assert context.hybrid_retrieval_trace["memory"]["sources"] == [
        "auto_episode",
        "auto_ip_knowledge",
        "teach",
    ]
    assert len(context.hybrid_retrieval_trace["memory"]["entries"]) == 3

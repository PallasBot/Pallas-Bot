"""记忆图谱召回：实体摘要/标签参与匹配并优先高提及次数。"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from pallas.product.llm.memory.graph import service as graph_service


@pytest.mark.asyncio
async def test_graph_recall_matches_entity_summary_and_tags(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(graph_service, "is_memory_graph_store_available", lambda: True)
    monkeypatch.setattr(
        graph_service,
        "list_entities",
        AsyncMock(
            return_value=[
                {"id": "e1", "name": "小明", "summary": "爱打篮球的群友", "tags": ["运动", "篮球"]},
                {"id": "e2", "name": "群聊", "summary": "", "tags": []},
            ]
        ),
    )
    monkeypatch.setattr(
        graph_service,
        "list_edges",
        AsyncMock(
            return_value=[
                {
                    "edge_id": 1,
                    "fact": "小明在群里",
                    "source_entity_id": "e1",
                    "target_entity_id": "e2",
                    "mention_count": 5,
                    "weight": 1.0,
                    "updated_at": 100,
                },
                {
                    "edge_id": 2,
                    "fact": "小明发言",
                    "source_entity_id": "e1",
                    "target_entity_id": "e2",
                    "mention_count": 1,
                    "weight": 1.0,
                    "updated_at": 200,
                },
            ]
        ),
    )

    by_summary = await graph_service.retrieve_memory_graph_hits(
        bot_id=10,
        group_id=20,
        query_text="大家篮球打得怎么样",
        limit=3,
    )
    assert [hit["graph_edge_id"] for hit in by_summary] == [1, 2]
    assert by_summary[0]["mention_count"] == 5
    assert "小明在群里" in by_summary[0]["content"]

    by_tag = await graph_service.retrieve_memory_graph_hits(
        bot_id=10,
        group_id=20,
        query_text="运动话题",
        limit=3,
    )
    assert [hit["graph_edge_id"] for hit in by_tag] == [1, 2]

    empty = await graph_service.retrieve_memory_graph_hits(
        bot_id=10,
        group_id=20,
        query_text="晚饭吃什么",
        limit=3,
    )
    assert empty == []


@pytest.mark.asyncio
async def test_graph_recall_matches_aliases(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(graph_service, "is_memory_graph_store_available", lambda: True)
    monkeypatch.setattr(
        graph_service,
        "list_entities",
        AsyncMock(
            return_value=[
                {"id": "e1", "name": "阿米娅", "summary": "", "tags": ["人"], "aliases": ["amiya"]},
                {"id": "e2", "name": "罗德岛", "summary": "", "tags": []},
            ]
        ),
    )
    monkeypatch.setattr(
        graph_service,
        "list_edges",
        AsyncMock(
            return_value=[
                {
                    "edge_id": 1,
                    "fact": "阿米娅在罗德岛",
                    "source_entity_id": "e1",
                    "target_entity_id": "e2",
                    "mention_count": 1,
                    "weight": 1.0,
                    "updated_at": 100,
                },
            ]
        ),
    )

    hits = await graph_service.retrieve_memory_graph_hits(
        bot_id=10,
        group_id=20,
        query_text="amiya 在哪",
        limit=3,
    )
    assert [hit["graph_edge_id"] for hit in hits] == [1]
    assert "阿米娅在罗德岛" in hits[0]["content"]


@pytest.mark.asyncio
async def test_graph_hit_participates_in_main_ranking_when_memory_slots_full(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pallas.product.llm.config import LlmConfig
    from pallas.product.llm.memory import inject

    cfg = LlmConfig(
        llm_memory_rag_enabled=True,
        llm_memory_rag_top_k=1,
        llm_memory_rag_min_score=0,
        llm_vector_retrieve="keyword",
        llm_memory_graph_retrieve_enabled=True,
    )
    monkeypatch.setattr(inject, "can_read_persistent_memory", lambda _cfg=None: True)
    monkeypatch.setattr(
        inject,
        "retrieve_memory_hits",
        AsyncMock(
            return_value=[
                {
                    "content": "普通记忆低分",
                    "score": 10,
                    "source": "teach",
                    "bot_id": 1,
                    "group_id": 2,
                    "created_at": 100,
                }
            ]
        ),
    )
    monkeypatch.setattr(
        "pallas.product.llm.memory.graph.service.retrieve_memory_graph_hits",
        AsyncMock(
            return_value=[
                {
                    "content": "小明喜欢足球",
                    "score": 40,
                    "source": "memory_graph",
                    "bot_id": 1,
                    "group_id": 2,
                    "updated_at": 100,
                }
            ]
        ),
    )

    result = await inject.enrich_system_with_memory_context(
        "",
        bot_id=1,
        group_id=2,
        query_text="小明喜欢什么",
        cfg=cfg,
    )
    assert "小明喜欢足球" in result.system_prompt
    assert "普通记忆低分" not in result.system_prompt
    assert "memory_graph" in result.trace["sources"]

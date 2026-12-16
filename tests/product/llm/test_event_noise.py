from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from pallas.product.llm.memory import inject
from pallas.product.llm.memory.retrieve import rank_memory_candidates
from pallas.product.llm.memory.store import derive_memory_keywords

_MEDIA_TEMPLATE = (
    "[](%E6%B5%8B%20ABC%20DEF)\n"
    "![#123 #456](https://img.example/a.jpg)\n"
    "[CQ:image,file=https://img.example/a.jpg,width=123,height=456]"
)


def event_candidate(
    content: str,
    *,
    source: str = "auto_episode",
    group_id: int = 42,
    visibility: str = "group",
) -> dict:
    return {
        "content": content,
        "keywords": derive_memory_keywords(content),
        "source": source,
        "group_id": group_id,
        "visibility": visibility,
    }


def test_automatic_group_events_ignore_shared_markdown_link_and_image_templates() -> None:
    query = _MEDIA_TEMPLATE
    candidate = event_candidate(
        "[](%E6%B5%8B%20ABC%20XYZ)\n"
        "![#123 #456](https://img.example/b.jpg)\n"
        "![#123 #456](https://cdn.example/c.jpg)\n"
        "![#123 #456](https://img.example/truncated"
        "\n[CQ:image,file=https://img.example/b.jpg,width=123,height=456]"
    )

    baseline = rank_memory_candidates(query, [candidate], mode="keyword")
    assert baseline
    assert baseline[0]["score"] >= 12

    assert (
        rank_memory_candidates(
            query,
            [candidate],
            mode="keyword",
            suppress_auto_group_event_noise=True,
        )
        == []
    )


def test_automatic_group_events_keep_body_text_and_non_event_memory() -> None:
    body = "周五群赛结束后约好周末继续开黑"
    template = _MEDIA_TEMPLATE
    query = f"{body}\n{template}"
    candidates = [
        event_candidate(template),
        event_candidate(f"{body}，图片记录如下\n{template}"),
        event_candidate(f"教导：{body}", source="teach"),
        event_candidate(f"{body}相关背景知识", source="auto_ip_knowledge"),
        event_candidate(f"{body}私聊记录", group_id=0, visibility="private"),
    ]

    ranked = rank_memory_candidates(
        query,
        candidates,
        mode="keyword",
        suppress_auto_group_event_noise=True,
    )

    assert {item["content"] for item in ranked} == {
        f"{body}，图片记录如下\n{template}",
        f"教导：{body}",
        f"{body}相关背景知识",
        f"{body}私聊记录",
    }


def test_explicit_recall_keeps_the_existing_event_template_match() -> None:
    query = _MEDIA_TEMPLATE
    candidate = event_candidate("[](%E6%B5%8B%20ABC%20XYZ)\n![#123 #456](https://img.example/b.jpg)")

    ranked = rank_memory_candidates(query, [candidate], mode="keyword")

    assert ranked
    assert ranked[0]["score"] >= 12


def test_vector_recall_does_not_use_a_pure_template_cached_embedding(monkeypatch) -> None:
    from pallas.product.llm.knowledge import embedding_client

    calls = []
    monkeypatch.setattr(embedding_client, "resolved_embedding_model_name", lambda *_args: "test-model")
    monkeypatch.setattr(
        embedding_client,
        "fetch_embeddings_sync",
        lambda *args, **kwargs: calls.append(args[0]),
    )
    candidate = event_candidate(_MEDIA_TEMPLATE)
    candidate.update(embedding=[1.0, 0.0], embedding_model="test-model")

    ranked = rank_memory_candidates(
        _MEDIA_TEMPLATE,
        [candidate],
        mode="embedding",
        suppress_auto_group_event_noise=True,
    )

    assert ranked == []
    assert calls == []


def test_vector_recall_uses_cleaned_event_text_in_one_embedding_request(monkeypatch) -> None:
    from pallas.product.llm.knowledge import embedding_client

    calls = []

    def fetch_embeddings(texts, **_kwargs):
        calls.append(texts)
        return [[1.0, 0.0] for _ in texts]

    monkeypatch.setattr(embedding_client, "resolved_embedding_model_name", lambda *_args: "test-model")
    monkeypatch.setattr(embedding_client, "fetch_embeddings_sync", fetch_embeddings)
    body = "周五群赛结束后约好周末继续开黑"
    query = f"{body}\n{_MEDIA_TEMPLATE}"
    candidate = event_candidate(f"{body}\n{_MEDIA_TEMPLATE}")

    ranked = rank_memory_candidates(
        query,
        [candidate],
        mode="embedding",
        suppress_auto_group_event_noise=True,
    )

    assert ranked
    assert ranked[0]["score"] == 100
    assert len(calls) == 1
    assert all("img.example" not in text and "%E6" not in text for text in calls[0])
    assert "embedding_dirty" not in ranked[0]


def test_ambient_automatic_event_recall_ignores_templates_but_keeps_body() -> None:
    body = "周五群赛结束后约好周末继续开黑"
    turns = [
        SimpleNamespace(role="user", content=_MEDIA_TEMPLATE),
        SimpleNamespace(role="user", content=f"{body}\n{_MEDIA_TEMPLATE}"),
    ]

    hits = inject._ambient_episode_note_hits(
        turns,
        query_text=f"{body}\n{_MEDIA_TEMPLATE}",
        max_len=120,
        suppress_template_noise=True,
    )

    assert len(hits) == 1
    assert hits[0]["content"].startswith(body)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("defer_shared_experiences", "include_global_experiences", "expected"),
    [(True, False, True), (True, True, False), (False, False, False)],
)
async def test_noise_filter_is_enabled_only_for_automatic_group_events(
    monkeypatch,
    defer_shared_experiences,
    include_global_experiences,
    expected,
) -> None:
    calls = []

    async def retrieve(_bot_id, _group_id, _query_text, **kwargs):
        calls.append(kwargs)
        return []

    monkeypatch.setattr(inject, "can_read_persistent_memory", lambda _cfg: True)
    monkeypatch.setattr(inject, "retrieve_memory_hits", retrieve)
    monkeypatch.setattr(inject, "vector_retrieve_mode", lambda _cfg: "keyword")
    monkeypatch.setattr(
        "pallas.product.llm.memory.retrieve.vector_retrieve_mode",
        lambda _cfg: "keyword",
    )
    monkeypatch.setattr(inject, "list_group_ambient_messages", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        "pallas.product.llm.knowledge.embedding_client.embedding_capability_trace",
        lambda _cfg: {},
    )
    monkeypatch.setattr(
        "pallas.product.llm.memory_rag_metrics.record_memory_rag_query_result",
        lambda **_kwargs: None,
    )

    from pallas.product.llm.config import LlmConfig

    await inject.enrich_system_with_memory_context(
        "",
        bot_id=1,
        group_id=42,
        query_text="上周五群赛后还记得吗",
        cfg=LlmConfig(llm_memory_rag_enabled=True),
        defer_shared_experiences=defer_shared_experiences,
        include_global_experiences=include_global_experiences,
    )

    assert len(calls) == 1
    assert calls[0].get("suppress_auto_group_event_noise", False) is expected

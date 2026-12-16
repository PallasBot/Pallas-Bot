from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from pallas.product.llm.assembler.chat_prompt import ChatPromptAssembler
from pallas.product.llm.assembler.context import ChatContextBundle, assemble_direct_chat_context
from pallas.product.llm.config import LlmConfig
from pallas.product.llm.knowledge.models import KnowledgeInjectionResult
from pallas.product.llm.memory.inject import (
    MemoryInjectionResult,
    PersonFactsInjectionResult,
    RelationshipInjectionResult,
)
from pallas.product.llm.reply_shape import ReplyShapePolicy
from pallas.product.llm.turn_policy import TurnPolicy


def test_chat_prompt_assembler_includes_jargon_section() -> None:
    assembler = ChatPromptAssembler()
    inputs = {
        "core_persona": "核心人设",
        "self_identity": "",
        "context": ChatContextBundle(jargon="【群黑话参考】\n- xswl：笑死我了"),
        "group_expression": None,
        "turn_policy": TurnPolicy("fact", "serious", "ANSWER", False, False, False, True),
        "reply_shape": ReplyShapePolicy(1, 2, 1, 40, "complete", "single", 128),
    }
    sections = dict(zip(assembler.section_ids, assembler.section_texts(**inputs), strict=True))
    assert "jargon" in assembler.section_ids
    assert "xswl" in sections["jargon"]
    assert "xswl" in assembler.assemble(**inputs)


@pytest.mark.asyncio
async def test_assemble_direct_chat_context_injects_matched_jargon() -> None:
    cfg = LlmConfig(llm_chat_enabled=True, llm_knowledge_sources_enabled=False)
    with (
        patch(
            "pallas.product.llm.assembler.context.enrich_system_with_memory_context",
            AsyncMock(return_value=MemoryInjectionResult(system_prompt="")),
        ),
        patch(
            "pallas.product.llm.assembler.context.enrich_system_with_knowledge_sources",
            AsyncMock(return_value=KnowledgeInjectionResult(system_prompt="")),
        ),
        patch(
            "pallas.product.llm.assembler.context.enrich_system_with_relationship_context",
            AsyncMock(return_value=RelationshipInjectionResult(system_prompt="")),
        ),
        patch(
            "pallas.product.llm.assembler.context.enrich_system_with_person_facts",
            AsyncMock(return_value=PersonFactsInjectionResult(system_prompt="")),
        ),
        patch(
            "pallas.product.llm.assembler.context.recall_mid_term_block",
            AsyncMock(return_value=("", 0)),
        ),
        patch(
            "pallas.product.jargon.resolve_jargon_prompt_block",
            return_value=("【群黑话参考】\n- xswl：笑死我了", [("xswl", "笑死我了")]),
        ) as mock_jargon,
        patch("pallas.product.llm.knowledge.embedding_client.embedding_capability_trace", lambda _cfg: {}),
        patch("pallas.product.llm.knowledge.vector_backend.vector_retrieve_mode", lambda _cfg: "keyword"),
    ):
        context = await assemble_direct_chat_context(
            bot_id=1,
            group_id=42,
            user_id=7,
            query_text="xswl 这也行",
            cfg=cfg,
        )
    mock_jargon.assert_called_once()
    assert "xswl" in context.jargon
    assert "xswl" in context.blocks()[5]

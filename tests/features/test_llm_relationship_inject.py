from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from pallas.product.llm.config import LlmConfig
from pallas.product.llm.memory.inject import (
    _AFFINITY_HINTS,
    RelationshipInjectionResult,
    enrich_system_with_relationship_context,
)
from pallas.product.llm.memory.relationship_store import RelationshipProfile


async def inject_profile(profile: RelationshipProfile, *, compact: bool = False) -> RelationshipInjectionResult:
    cfg = LlmConfig(llm_chat_enabled=True, llm_relationship_notes_enabled=True)
    with patch(
        "pallas.product.llm.memory.inject.retrieve_relationship_profile",
        new=AsyncMock(return_value=profile),
    ):
        return await enrich_system_with_relationship_context(
            "base",
            bot_id=1,
            group_id=2,
            user_id=3,
            cfg=cfg,
            include_fallback=False,
            compact=compact,
        )


@pytest.mark.asyncio
async def test_relationship_inject_fallback_when_empty() -> None:
    cfg = LlmConfig(llm_chat_enabled=True, llm_relationship_notes_enabled=True)
    with patch(
        "pallas.product.llm.memory.inject.retrieve_relationship_profile",
        new=AsyncMock(return_value=None),
    ):
        result = await enrich_system_with_relationship_context(
            "base",
            bot_id=1,
            group_id=2,
            user_id=3,
            cfg=cfg,
        )
    assert "打过照面的群友" in result.system_prompt
    assert result.trace["fallback"] is True
    assert result.trace["hit_count"] == 0


@pytest.mark.asyncio
async def test_relationship_inject_include_fallback_false_returns_empty_when_no_facts() -> None:
    cfg = LlmConfig(llm_chat_enabled=True, llm_relationship_notes_enabled=True)
    with patch(
        "pallas.product.llm.memory.inject.retrieve_relationship_profile",
        new=AsyncMock(return_value=None),
    ):
        result = await enrich_system_with_relationship_context(
            "base",
            bot_id=1,
            group_id=2,
            user_id=3,
            cfg=cfg,
            include_fallback=False,
        )
    assert result.system_prompt == "base"
    assert result.trace["fallback"] is False
    assert result.trace["hit_count"] == 0


@pytest.mark.asyncio
async def test_relationship_inject_include_fallback_false_still_reads_facts() -> None:
    cfg = LlmConfig(llm_chat_enabled=True, llm_relationship_notes_enabled=True)
    profile = RelationshipProfile(
        content="是本群群主；希望被叫作队长",
        source="observe",
    )
    with patch(
        "pallas.product.llm.memory.inject.retrieve_relationship_profile",
        new=AsyncMock(return_value=profile),
    ):
        result = await enrich_system_with_relationship_context(
            "base",
            bot_id=1,
            group_id=2,
            user_id=3,
            cfg=cfg,
            include_fallback=False,
        )
    assert "是本群群主" in result.system_prompt
    assert "称呼对方时优先用「队长」" in result.system_prompt
    assert result.trace["fallback"] is False
    assert result.trace["hit_count"] == 1


@pytest.mark.asyncio
async def test_relationship_inject_compact_deduplicates_only_fully_guided_facts() -> None:
    long_avoid_name = "这个特别特别特别特别特别特别特别长的称呼"
    profile = RelationshipProfile(
        content=(
            "是本群群主；希望被叫作队长；不喜欢被叫作笨蛋；不喜欢被叫作讨厌鬼；"
            "不喜欢被叫作猪；不喜欢被叫作狗；"
            f"不喜欢被叫作{long_avoid_name}；偏好直接沟通；喜欢在海边听歌"
        ),
        source="observe",
    )
    result = await inject_profile(profile, compact=True)

    prompt = result.system_prompt
    assert prompt.count("称呼对方时优先用「队长」") == 1
    assert "希望被叫作队长" not in prompt
    assert "是本群群主" in prompt
    assert "- 偏好直接沟通" not in prompt
    assert "对方偏好直接沟通，少客套铺垫。" in prompt
    assert "喜欢在海边听歌" in prompt
    for name in ("笨蛋", "讨厌鬼", "猪", "狗", long_avoid_name):
        assert prompt.count(name) == 1
    assert f"不喜欢被叫作{long_avoid_name}" in prompt


@pytest.mark.asyncio
async def test_relationship_inject_compact_suppresses_conflicting_preferred_name() -> None:
    profile = RelationshipProfile(
        content="希望被叫作队长；不喜欢被叫作队长",
        source="teach",
    )
    result = await inject_profile(profile, compact=True)

    assert "称呼对方时优先用" not in result.system_prompt
    assert "希望被叫作队长" not in result.system_prompt
    assert "避免称呼：队长。" in result.system_prompt
    assert result.trace["preferred_name"] == "队长"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fact", "truncated_guidance", "preferred_name"),
    [
        (
            "希望被叫作这个特别特别特别特别特别特别特别长的称呼",
            "称呼对方时优先用",
            "这个特别特别特别特别特别特别特别长的称呼",
        ),
        (
            "不喜欢被叫作这个特别特别特别特别特别特别特别长的称呼",
            "避免称呼：",
            "",
        ),
        (
            "是本群特别特别特别特别特别特别特别长的头衔",
            "对方是本群",
            "",
        ),
    ],
)
async def test_relationship_inject_compact_keeps_long_facts_without_truncated_guidance(
    fact: str,
    truncated_guidance: str,
    preferred_name: str,
) -> None:
    result = await inject_profile(RelationshipProfile(content=fact, source="observe"), compact=True)

    assert fact in result.system_prompt
    assert truncated_guidance not in result.system_prompt
    if preferred_name:
        assert result.trace["preferred_name"] == preferred_name


@pytest.mark.asyncio
async def test_relationship_inject_compact_resolves_legacy_preferred_name_facts() -> None:
    profile = RelationshipProfile(
        content="希望被叫作甲；希望被叫作乙；不喜欢被叫作甲",
        source="teach",
    )
    result = await inject_profile(profile, compact=True)

    assert "希望被叫作甲" not in result.system_prompt
    assert "希望被叫作乙" not in result.system_prompt
    assert "称呼对方时优先用「乙」" in result.system_prompt
    assert "避免称呼：甲。" in result.system_prompt


@pytest.mark.asyncio
async def test_relationship_inject_facts_and_deltas() -> None:
    cfg = LlmConfig(llm_chat_enabled=True, llm_relationship_notes_enabled=True)
    profile = RelationshipProfile(
        content="是本群群主；希望被叫作队长",
        warmth_delta=0.06,
        assertiveness_delta=-0.03,
        source="observe",
    )
    with patch(
        "pallas.product.llm.memory.inject.retrieve_relationship_profile",
        new=AsyncMock(return_value=profile),
    ):
        result = await enrich_system_with_relationship_context(
            "base",
            bot_id=1,
            group_id=2,
            user_id=3,
            cfg=cfg,
        )
    assert "是本群群主" in result.system_prompt
    assert "希望被叫作队长" in result.system_prompt
    assert "称呼对方时优先用「队长」" in result.system_prompt
    assert "不得覆盖" in result.system_prompt
    assert result.trace["hit_count"] == 1
    assert result.trace["note_source"] == "observe"
    assert result.trace["preferred_name"] == "队长"
    assert result.trace["warmth_delta"] == 0.06
    assert result.trace["assertiveness_delta"] == -0.03


@pytest.mark.asyncio
async def test_relationship_inject_affinity_line() -> None:
    cfg = LlmConfig(llm_chat_enabled=True, llm_relationship_notes_enabled=True)
    profile = RelationshipProfile(
        content="是本群群主",
        affinity=-0.35,
        source="observe",
    )
    with patch(
        "pallas.product.llm.memory.inject.retrieve_relationship_profile",
        new=AsyncMock(return_value=profile),
    ):
        result = await enrich_system_with_relationship_context(
            "base",
            bot_id=1,
            group_id=2,
            user_id=3,
            cfg=cfg,
        )
    assert "好感度：冷淡（-0.35）" in result.system_prompt
    assert _AFFINITY_HINTS["冷淡"] in result.system_prompt
    assert result.trace["affinity"] == -0.35


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("affinity", "level"),
    [
        (-0.7, "厌恶"),
        (-0.35, "冷淡"),
        (0.1, "陌生"),
        (0.3, "认识"),
        (0.5, "熟人"),
        (0.7, "朋友"),
        (0.9, "挚友"),
    ],
)
async def test_relationship_inject_affinity_hint_matches_level(affinity: float, level: str) -> None:
    cfg = LlmConfig(llm_chat_enabled=True, llm_relationship_notes_enabled=True)
    profile = RelationshipProfile(content="", affinity=affinity, source="auto")
    with patch(
        "pallas.product.llm.memory.inject.retrieve_relationship_profile",
        new=AsyncMock(return_value=profile),
    ):
        result = await enrich_system_with_relationship_context(
            "base",
            bot_id=1,
            group_id=2,
            user_id=3,
            cfg=cfg,
        )
    assert f"好感度：{level}（{affinity:+.2f}）" in result.system_prompt
    assert _AFFINITY_HINTS[level] in result.system_prompt
    assert len(_AFFINITY_HINTS) == 7


@pytest.mark.asyncio
async def test_relationship_inject_affinity_only_uses_line_not_fallback() -> None:
    cfg = LlmConfig(llm_chat_enabled=True, llm_relationship_notes_enabled=True)
    profile = RelationshipProfile(
        content="",
        affinity=-0.7,
        source="auto",
    )
    with patch(
        "pallas.product.llm.memory.inject.retrieve_relationship_profile",
        new=AsyncMock(return_value=profile),
    ):
        result = await enrich_system_with_relationship_context(
            "base",
            bot_id=1,
            group_id=2,
            user_id=3,
            cfg=cfg,
        )
    assert "好感度：厌恶（-0.70）" in result.system_prompt
    assert result.trace["fallback"] is False
    assert result.trace["hit_count"] == 1


@pytest.mark.asyncio
async def test_relationship_inject_affinity_without_facts_survives_compact_no_fallback() -> None:
    profile = RelationshipProfile(content="", affinity=0.7, source="auto")
    result = await inject_profile(profile, compact=True)

    assert "好感度：朋友（+0.70）" in result.system_prompt
    assert "打过照面的群友" not in result.system_prompt
    assert result.trace["fallback"] is False

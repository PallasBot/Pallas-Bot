from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest

from pallas.product.llm import ops_api
from pallas.product.llm.config import LlmConfig
from pallas.product.llm.memory.affinity_scorer import score_affinity_with_llm
from pallas.product.llm.memory.relationship import clamp_affinity, decay_affinity_toward_neutral
from pallas.product.llm.memory.relationship_auto import extract_relationship_affinity_delta
from pallas.product.llm.memory.relationship_persist import maybe_persist_relationship_from_utterance
from pallas.product.llm.memory.relationship_store import RelationshipProfile
from pallas.product.llm.ops_config import get_llm_memory_ops_config
from pallas.product.llm.webui_config import get_llm_webui_config


def test_affinity_config_defaults() -> None:
    cfg = LlmConfig()
    assert cfg.llm_relationship_affinity_enabled is True
    assert cfg.llm_relationship_affinity_ambient_enabled is True
    assert cfg.llm_relationship_affinity_delta_max == 0.20
    assert cfg.llm_relationship_affinity_llm_cooldown_s == 24
    assert cfg.llm_relationship_affinity_llm_daily_limit == 1000
    assert cfg.llm_relationship_affinity_daily_decay_step == 0.005
    assert cfg.llm_relationship_affinity_silence_threshold == -0.45
    assert cfg.llm_relationship_affinity_silence_max_penalty == 40


def test_clamp_affinity() -> None:
    assert clamp_affinity(1.5) == 1.0
    assert clamp_affinity(-1.5) == -1.0
    assert clamp_affinity(0.3) == 0.3
    assert clamp_affinity(0.12345) == 0.123


def test_decay_affinity_toward_neutral_no_elapsed() -> None:
    now = 1_700_000_000
    assert decay_affinity_toward_neutral(0.5, now, daily_step=0.02, now=now) == 0.5
    assert decay_affinity_toward_neutral(-0.3, now, daily_step=0.02, now=now) == -0.3


def test_decay_affinity_toward_neutral_positive() -> None:
    now = 1_700_000_000
    updated = now - 3 * 86400
    assert decay_affinity_toward_neutral(0.5, updated, daily_step=0.02, now=now) == 0.44
    assert decay_affinity_toward_neutral(0.05, updated, daily_step=0.02, now=now) == 0.0


def test_decay_affinity_toward_neutral_negative() -> None:
    now = 1_700_000_000
    updated = now - 2 * 86400
    assert decay_affinity_toward_neutral(-0.3, updated, daily_step=0.02, now=now) == -0.26
    assert decay_affinity_toward_neutral(-0.03, updated, daily_step=0.02, now=now) == 0.0


def test_decay_affinity_toward_neutral_clamps() -> None:
    now = 1_700_000_000
    updated = now - 100 * 86400
    assert decay_affinity_toward_neutral(1.0, updated, daily_step=0.02, now=now) == 0.0
    assert decay_affinity_toward_neutral(0.02, updated, daily_step=0.02, now=now) == 0.0


def test_extract_relationship_affinity_delta_positive() -> None:
    delta = extract_relationship_affinity_delta("牛牛你好棒，喜欢你！")
    assert delta == 0.05


def test_extract_relationship_affinity_delta_negative() -> None:
    delta = extract_relationship_affinity_delta("你好烦，闭嘴")
    assert delta == -0.05


def test_extract_relationship_affinity_delta_severe_negative() -> None:
    delta = extract_relationship_affinity_delta("傻牛，滚出去！")
    assert delta == -0.10


def test_extract_relationship_affinity_delta_negative_wins_over_positive() -> None:
    delta = extract_relationship_affinity_delta("喜欢你，但是你真菜")
    assert delta == -0.05


def test_extract_relationship_affinity_delta_severe_wins_over_plain_negative() -> None:
    delta = extract_relationship_affinity_delta("闭嘴，你这个废物")
    assert delta == -0.10


def test_extract_relationship_affinity_delta_neutral() -> None:
    assert extract_relationship_affinity_delta("牛牛帮我唱歌") == 0.0
    assert extract_relationship_affinity_delta("今天天气不错") == 0.0


def test_relationship_note_row_has_affinity() -> None:
    from pallas.core.foundation.db.repository_pg import LlmRelationshipNoteRow

    col_names = {column.name for column in LlmRelationshipNoteRow.__table__.columns}
    assert "affinity" in col_names


def test_relationship_note_document_has_affinity() -> None:
    from pallas.core.foundation.db.modules import LlmRelationshipNote

    fields = set(LlmRelationshipNote.model_fields)
    assert "affinity" in fields


def test_relationship_profile_has_affinity() -> None:
    profile = RelationshipProfile(affinity=-0.5)
    assert profile.affinity == -0.5
    assert profile.has_affinity is True
    assert RelationshipProfile().has_affinity is False


@pytest.mark.asyncio
async def test_score_affinity_with_llm_parses_json() -> None:
    payload = json.dumps({"affinity_delta": -0.3, "confidence": 0.9, "reason": "反讽"})
    with patch(
        "pallas.product.llm.memory.affinity_scorer.complete_chat_message",
        new=AsyncMock(return_value={"content": f"```json\n{payload}\n```"}),
    ):
        result = await score_affinity_with_llm("你还不感谢我", task="llm.relationship.affinity")
    assert result["affinity_delta"] == -0.3
    assert result["confidence"] == 0.9


@pytest.mark.asyncio
async def test_score_affinity_with_llm_extracts_stable_note() -> None:
    payload = json.dumps({
        "affinity_delta": -0.3,
        "confidence": 0.9,
        "reason": "反讽",
        "stable_note": "喜欢用反讽催促，其实没有恶意",
    })
    with patch(
        "pallas.product.llm.memory.affinity_scorer.complete_chat_message",
        new=AsyncMock(return_value={"content": f"```json\n{payload}\n```"}),
    ):
        result = await score_affinity_with_llm("你还不感谢我", task="llm.relationship.affinity")
    assert result["stable_note"] == "喜欢用反讽催促，其实没有恶意"


@pytest.mark.asyncio
async def test_score_affinity_with_llm_neutral_without_fact_returns_none() -> None:
    payload = json.dumps({"affinity_delta": 0.0, "confidence": 0.9, "reason": "中性", "stable_note": ""})
    with patch(
        "pallas.product.llm.memory.affinity_scorer.complete_chat_message",
        new=AsyncMock(return_value={"content": payload}),
    ) as llm:
        result = await score_affinity_with_llm("随便说", task="llm.relationship.affinity")
    assert result is None
    assert llm.await_count == 1


@pytest.mark.asyncio
async def test_score_affinity_with_llm_neutral_keeps_admissible_note() -> None:
    payload = json.dumps({
        "affinity_delta": 0.0,
        "confidence": 0.9,
        "reason": "中性",
        "stable_note": "该用户名叫小明",
    })
    with patch(
        "pallas.product.llm.memory.affinity_scorer.complete_chat_message",
        new=AsyncMock(return_value={"content": payload}),
    ):
        result = await score_affinity_with_llm("我叫小明", task="llm.relationship.affinity")
    assert result is not None
    assert result["affinity_delta"] == 0.0
    assert result["stable_note"] == "该用户名叫小明"


@pytest.mark.asyncio
async def test_score_affinity_with_llm_neutral_rejects_inferred_note() -> None:
    payload = json.dumps({
        "affinity_delta": 0.0,
        "confidence": 0.9,
        "reason": "中性",
        "stable_note": "可能依赖牛牛回复",
    })
    with patch(
        "pallas.product.llm.memory.affinity_scorer.complete_chat_message",
        new=AsyncMock(return_value={"content": payload}),
    ) as llm:
        result = await score_affinity_with_llm("随便说", task="llm.relationship.affinity")
    assert result is None
    assert llm.await_count == 1
    casual = json.dumps({
        "affinity_delta": 0.0,
        "confidence": 0.9,
        "reason": "中性",
        "stable_note": "就是随口问问",
    })
    with patch(
        "pallas.product.llm.memory.affinity_scorer.complete_chat_message",
        new=AsyncMock(return_value={"content": casual}),
    ):
        result = await score_affinity_with_llm("随便说", task="llm.relationship.affinity")
    assert result is None


@pytest.mark.asyncio
async def test_score_affinity_with_llm_clears_inadmissible_note() -> None:
    payload = json.dumps({
        "affinity_delta": -0.3,
        "confidence": 0.9,
        "reason": "有点不爽",
        "stable_note": "似乎在闹脾气",
    })
    with patch(
        "pallas.product.llm.memory.affinity_scorer.complete_chat_message",
        new=AsyncMock(return_value={"content": payload}),
    ):
        result = await score_affinity_with_llm("你还不感谢我", task="llm.relationship.affinity")
    assert result is not None
    assert result["affinity_delta"] == -0.3
    assert result["stable_note"] == ""


@pytest.mark.asyncio
async def test_score_affinity_with_llm_handles_bad_json() -> None:
    with patch(
        "pallas.product.llm.memory.affinity_scorer.complete_chat_message",
        new=AsyncMock(return_value={"content": "不是 JSON"}),
    ):
        result = await score_affinity_with_llm("随便说", task="llm.relationship.affinity")
    assert result is None


@pytest.mark.asyncio
async def test_score_affinity_with_llm_clamps_bounds() -> None:
    payload = json.dumps({"affinity_delta": 1.5, "confidence": 2.0, "reason": "x"})
    with patch(
        "pallas.product.llm.memory.affinity_scorer.complete_chat_message",
        new=AsyncMock(return_value={"content": payload}),
    ):
        result = await score_affinity_with_llm("太爱你了", task="llm.relationship.affinity")
    assert result["affinity_delta"] == 0.4
    assert result["confidence"] == 1.0


@pytest.mark.asyncio
async def test_score_affinity_with_llm_handles_non_numeric() -> None:
    payload = json.dumps({"affinity_delta": "很讨厌", "confidence": 0.5, "reason": "x"})
    with patch(
        "pallas.product.llm.memory.affinity_scorer.complete_chat_message",
        new=AsyncMock(return_value={"content": payload}),
    ):
        result = await score_affinity_with_llm("随便说", task="llm.relationship.affinity")
    assert result is None


@pytest.mark.asyncio
async def test_score_affinity_with_llm_handles_non_dict() -> None:
    with patch(
        "pallas.product.llm.memory.affinity_scorer.complete_chat_message",
        new=AsyncMock(return_value={"content": "[1, 2, 3]"}),
    ):
        result = await score_affinity_with_llm("随便说", task="llm.relationship.affinity")
    assert result is None


@pytest.mark.asyncio
async def test_score_affinity_with_llm_handles_empty_content() -> None:
    with patch(
        "pallas.product.llm.memory.affinity_scorer.complete_chat_message",
        new=AsyncMock(return_value={"content": ""}),
    ):
        result = await score_affinity_with_llm("随便说", task="llm.relationship.affinity")
    assert result is None


@pytest.mark.asyncio
async def test_score_affinity_with_llm_handles_provider_error() -> None:
    with patch(
        "pallas.product.llm.memory.affinity_scorer.complete_chat_message",
        new=AsyncMock(side_effect=RuntimeError("provider down")),
    ):
        result = await score_affinity_with_llm("随便说", task="llm.relationship.affinity")
    assert result is None


@pytest.mark.asyncio
async def test_score_affinity_with_llm_truncates_long_input() -> None:
    long_text = "我爱你" * 100
    captured: dict = {}

    async def fake_complete(messages, **kwargs):
        captured["prompt"] = messages[0]["content"]
        return {"content": json.dumps({"affinity_delta": 0.3, "confidence": 0.8, "reason": "x"})}

    with patch(
        "pallas.product.llm.memory.affinity_scorer.complete_chat_message",
        new=AsyncMock(side_effect=fake_complete),
    ):
        result = await score_affinity_with_llm(long_text, task="llm.relationship.affinity")
    assert result is not None
    quoted = captured["prompt"].split("群友的话：", 1)[1]
    assert len(quoted) <= 60


@pytest.mark.asyncio
async def test_persist_rules_affinity_no_llm_when_hit() -> None:
    cfg = LlmConfig(llm_chat_enabled=True, llm_relationship_notes_enabled=True)
    upsert = AsyncMock(return_value=True)
    with (
        patch(
            "pallas.product.llm.memory.relationship_persist.upsert_relationship_profile",
            new=upsert,
        ),
        patch(
            "pallas.product.llm.memory.relationship_persist.score_affinity_with_llm",
            new=AsyncMock(return_value={"affinity_delta": -0.6, "confidence": 0.9, "reason": "反讽"}),
        ) as llm,
    ):
        ok = await maybe_persist_relationship_from_utterance(1, 2, 3, "傻牛滚出去", speak_trigger="to_me", cfg=cfg)
    assert ok is True
    assert llm.await_count == 0
    kwargs = upsert.await_args.kwargs
    assert kwargs["affinity_delta_add"] == -0.10


@pytest.mark.asyncio
async def test_persist_rules_plain_negative() -> None:
    cfg = LlmConfig(llm_chat_enabled=True, llm_relationship_notes_enabled=True)
    upsert = AsyncMock(return_value=True)
    with (
        patch(
            "pallas.product.llm.memory.relationship_persist.upsert_relationship_profile",
            new=upsert,
        ),
        patch(
            "pallas.product.llm.memory.relationship_persist.score_affinity_with_llm",
            new=AsyncMock(return_value={"affinity_delta": -0.6, "confidence": 0.9, "reason": "反讽"}),
        ) as llm,
    ):
        ok = await maybe_persist_relationship_from_utterance(1, 2, 3, "你好烦，闭嘴", speak_trigger="to_me", cfg=cfg)
    assert ok is True
    assert llm.await_count == 0
    kwargs = upsert.await_args.kwargs
    assert kwargs["affinity_delta_add"] == -0.05


@pytest.mark.asyncio
async def test_persist_llm_affinity_when_rule_miss() -> None:
    cfg = LlmConfig(llm_chat_enabled=True, llm_relationship_notes_enabled=True)
    upsert = AsyncMock(return_value=True)
    with (
        patch(
            "pallas.product.llm.memory.relationship_persist.upsert_relationship_profile",
            new=upsert,
        ),
        patch(
            "pallas.product.llm.memory.relationship_persist.score_affinity_with_llm",
            new=AsyncMock(return_value={"affinity_delta": -0.3, "confidence": 0.9, "reason": "反讽"}),
        ) as llm,
    ):
        ok = await maybe_persist_relationship_from_utterance(9, 8, 7, "你还不感谢我", speak_trigger="followup", cfg=cfg)
    assert ok is True
    assert llm.await_count == 1
    kwargs = upsert.await_args.kwargs
    assert kwargs["affinity_delta_add"] == -0.3


@pytest.mark.asyncio
async def test_persist_llm_neutral_affinity_skips_upsert_delta() -> None:
    cfg = LlmConfig(llm_chat_enabled=True, llm_relationship_notes_enabled=True)
    upsert = AsyncMock(return_value=True)
    with (
        patch(
            "pallas.product.llm.memory.relationship_persist.upsert_relationship_profile",
            new=upsert,
        ),
        patch(
            "pallas.product.llm.memory.relationship_persist.score_affinity_with_llm",
            new=AsyncMock(return_value={"affinity_delta": 0.0, "confidence": 0.9, "reason": "中性"}),
        ) as llm,
    ):
        ok = await maybe_persist_relationship_from_utterance(5, 6, 7, "你还不感谢我", speak_trigger="followup", cfg=cfg)
    assert ok is False
    assert llm.await_count == 1
    upsert.assert_not_awaited()


@pytest.mark.asyncio
async def test_persist_llm_affinity_writes_stable_note() -> None:
    from pallas.product.llm.memory.relationship_persist import clear_affinity_state_for_tests

    clear_affinity_state_for_tests()
    cfg = LlmConfig(llm_chat_enabled=True, llm_relationship_notes_enabled=True)
    upsert = AsyncMock(return_value=True)
    with (
        patch(
            "pallas.product.llm.memory.relationship_persist.upsert_relationship_profile",
            new=upsert,
        ),
        patch(
            "pallas.product.llm.memory.relationship_persist.score_affinity_with_llm",
            new=AsyncMock(
                return_value={
                    "affinity_delta": -0.3,
                    "confidence": 0.9,
                    "reason": "反讽",
                    "stable_note": "喜欢用反讽催促，其实没有恶意",
                }
            ),
        ),
    ):
        ok = await maybe_persist_relationship_from_utterance(9, 8, 7, "你还不感谢我", speak_trigger="followup", cfg=cfg)
    assert ok is True
    kwargs = upsert.await_args.kwargs
    assert kwargs["content"] == "喜欢用反讽催促，其实没有恶意"
    assert kwargs["source"] == "observe"


@pytest.mark.asyncio
async def test_persist_llm_affinity_weak_note_not_written() -> None:
    from pallas.product.llm.memory.relationship_persist import clear_affinity_state_for_tests

    clear_affinity_state_for_tests()
    cfg = LlmConfig(llm_chat_enabled=True, llm_relationship_notes_enabled=True)
    upsert = AsyncMock(return_value=True)
    with (
        patch(
            "pallas.product.llm.memory.relationship_persist.upsert_relationship_profile",
            new=upsert,
        ),
        patch(
            "pallas.product.llm.memory.relationship_persist.score_affinity_with_llm",
            new=AsyncMock(
                return_value={
                    "affinity_delta": -0.1,
                    "confidence": 0.4,
                    "reason": "有点不爽",
                    "stable_note": "似乎在闹脾气",
                }
            ),
        ),
    ):
        ok = await maybe_persist_relationship_from_utterance(9, 8, 7, "你还不感谢我", speak_trigger="followup", cfg=cfg)
    assert ok is True
    kwargs = upsert.await_args.kwargs
    assert kwargs["content"] is None


@pytest.mark.asyncio
async def test_persist_llm_neutral_affinity_writes_admissible_fact() -> None:
    from pallas.product.llm.memory.relationship_persist import clear_affinity_state_for_tests

    clear_affinity_state_for_tests()
    cfg = LlmConfig(llm_chat_enabled=True, llm_relationship_notes_enabled=True)
    upsert = AsyncMock(return_value=True)
    with (
        patch(
            "pallas.product.llm.memory.relationship_persist.upsert_relationship_profile",
            new=upsert,
        ),
        patch(
            "pallas.product.llm.memory.relationship_persist.score_affinity_with_llm",
            new=AsyncMock(
                return_value={
                    "affinity_delta": 0.0,
                    "confidence": 0.9,
                    "reason": "中性",
                    "stable_note": "该用户名叫小明",
                }
            ),
        ) as llm,
    ):
        ok = await maybe_persist_relationship_from_utterance(11, 12, 13, "我叫小明", speak_trigger="followup", cfg=cfg)
    assert ok is True
    assert llm.await_count == 1
    kwargs = upsert.await_args.kwargs
    assert kwargs["content"] == "该用户名叫小明"
    assert kwargs["source"] == "observe"
    assert kwargs["affinity_delta_add"] == 0.0


@pytest.mark.asyncio
async def test_persist_llm_neutral_affinity_without_fact_skips_upsert() -> None:
    from pallas.product.llm.memory.relationship_persist import clear_affinity_state_for_tests

    clear_affinity_state_for_tests()
    cfg = LlmConfig(llm_chat_enabled=True, llm_relationship_notes_enabled=True)
    upsert = AsyncMock(return_value=True)
    with (
        patch(
            "pallas.product.llm.memory.relationship_persist.upsert_relationship_profile",
            new=upsert,
        ),
        patch(
            "pallas.product.llm.memory.relationship_persist.score_affinity_with_llm",
            new=AsyncMock(
                return_value={
                    "affinity_delta": 0.0,
                    "confidence": 0.9,
                    "reason": "中性",
                    "stable_note": "",
                }
            ),
        ) as llm,
    ):
        ok = await maybe_persist_relationship_from_utterance(11, 12, 13, "随便说", speak_trigger="followup", cfg=cfg)
    assert ok is False
    assert llm.await_count == 1
    upsert.assert_not_awaited()


@pytest.mark.asyncio
async def test_persist_llm_inferred_note_rejected_but_affinity_kept() -> None:
    from pallas.product.llm.memory.relationship_persist import clear_affinity_state_for_tests

    clear_affinity_state_for_tests()
    cfg = LlmConfig(llm_chat_enabled=True, llm_relationship_notes_enabled=True)
    upsert = AsyncMock(return_value=True)
    with (
        patch(
            "pallas.product.llm.memory.relationship_persist.upsert_relationship_profile",
            new=upsert,
        ),
        patch(
            "pallas.product.llm.memory.relationship_persist.score_affinity_with_llm",
            new=AsyncMock(
                return_value={
                    "affinity_delta": -0.3,
                    "confidence": 0.9,
                    "reason": "有点不爽",
                    "stable_note": "该用户自我中心，可能依赖牛牛回复",
                }
            ),
        ) as llm,
    ):
        ok = await maybe_persist_relationship_from_utterance(
            11, 12, 13, "你还不感谢我", speak_trigger="followup", cfg=cfg
        )
    assert ok is True
    assert llm.await_count == 1
    kwargs = upsert.await_args.kwargs
    assert kwargs["content"] is None
    assert kwargs["affinity_delta_add"] == -0.3
    assert kwargs["source"] == "auto"


@pytest.mark.asyncio
async def test_persist_llm_low_confidence_note_not_written() -> None:
    from pallas.product.llm.memory.relationship_persist import clear_affinity_state_for_tests

    clear_affinity_state_for_tests()
    cfg = LlmConfig(llm_chat_enabled=True, llm_relationship_notes_enabled=True)
    upsert = AsyncMock(return_value=True)
    with (
        patch(
            "pallas.product.llm.memory.relationship_persist.upsert_relationship_profile",
            new=upsert,
        ),
        patch(
            "pallas.product.llm.memory.relationship_persist.score_affinity_with_llm",
            new=AsyncMock(
                return_value={
                    "affinity_delta": -0.3,
                    "confidence": 0.4,
                    "reason": "拿不准",
                    "stable_note": "该用户名叫小明",
                }
            ),
        ),
    ):
        ok = await maybe_persist_relationship_from_utterance(
            11, 12, 13, "你还不感谢我", speak_trigger="followup", cfg=cfg
        )
    assert ok is True
    kwargs = upsert.await_args.kwargs
    assert kwargs["content"] is None
    assert kwargs["affinity_delta_add"] == -0.3


@pytest.mark.asyncio
async def test_persist_llm_affinity_respects_daily_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm.memory.relationship_persist import clear_affinity_state_for_tests

    clear_affinity_state_for_tests()
    cfg = LlmConfig(
        llm_chat_enabled=True,
        llm_relationship_notes_enabled=True,
        llm_relationship_affinity_llm_daily_limit=1,
        llm_relationship_affinity_llm_cooldown_s=0,
    )
    upsert = AsyncMock(return_value=True)

    async def fake_llm(*_a, **_k):
        return {"affinity_delta": -0.3, "confidence": 0.9, "reason": "反讽"}

    for index, key in enumerate(((9, 8, 7), (10, 8, 7))):
        with (
            patch(
                "pallas.product.llm.memory.relationship_persist.upsert_relationship_profile",
                new=upsert,
            ),
            patch(
                "pallas.product.llm.memory.relationship_persist.score_affinity_with_llm",
                new=AsyncMock(side_effect=fake_llm),
            ) as llm,
        ):
            ok = await maybe_persist_relationship_from_utterance(
                *key, "你还不感谢我", speak_trigger="followup", cfg=cfg
            )
        if index == 0:
            assert ok is True
            assert llm.await_count == 1
        else:
            assert ok is False
            assert llm.await_count == 0
    clear_affinity_state_for_tests()


@pytest.mark.asyncio
async def test_persist_ambient_affinity_rules_only_no_llm() -> None:
    cfg = LlmConfig(llm_chat_enabled=True, llm_relationship_notes_enabled=True)
    upsert = AsyncMock(return_value=True)
    with (
        patch(
            "pallas.product.llm.memory.relationship_persist.upsert_relationship_profile",
            new=upsert,
        ),
        patch(
            "pallas.product.llm.memory.relationship_persist.score_affinity_with_llm",
            new=AsyncMock(return_value={"affinity_delta": -0.3, "confidence": 0.9, "reason": "反讽"}),
        ) as llm,
    ):
        ok = await maybe_persist_relationship_from_utterance(1, 2, 3, "傻牛滚出去", speak_trigger="ambient", cfg=cfg)
    assert ok is True
    assert llm.await_count == 0
    kwargs = upsert.await_args.kwargs
    assert kwargs["affinity_delta_add"] == -0.10
    assert kwargs["content"] is None


@pytest.mark.asyncio
async def test_persist_ambient_disabled_skips() -> None:
    cfg = LlmConfig(
        llm_chat_enabled=True,
        llm_relationship_notes_enabled=True,
        llm_relationship_affinity_ambient_enabled=False,
    )
    upsert = AsyncMock(return_value=True)
    with (
        patch(
            "pallas.product.llm.memory.relationship_persist.upsert_relationship_profile",
            new=upsert,
        ),
        patch(
            "pallas.product.llm.memory.relationship_persist.score_affinity_with_llm",
            new=AsyncMock(return_value={"affinity_delta": -0.3, "confidence": 0.9, "reason": "反讽"}),
        ) as llm,
    ):
        ok = await maybe_persist_relationship_from_utterance(1, 2, 3, "傻牛滚出去", speak_trigger="ambient", cfg=cfg)
    assert ok is False
    assert llm.await_count == 0
    upsert.assert_not_awaited()


@pytest.mark.asyncio
async def test_persist_ambient_neutral_skips_upsert() -> None:
    cfg = LlmConfig(llm_chat_enabled=True, llm_relationship_notes_enabled=True)
    upsert = AsyncMock(return_value=True)
    with (
        patch(
            "pallas.product.llm.memory.relationship_persist.upsert_relationship_profile",
            new=upsert,
        ),
        patch(
            "pallas.product.llm.memory.relationship_persist.score_affinity_with_llm",
            new=AsyncMock(return_value={"affinity_delta": 0.0, "confidence": 0.9, "reason": "中性"}),
        ) as llm,
    ):
        ok = await maybe_persist_relationship_from_utterance(1, 2, 3, "今天天气不错", speak_trigger="ambient", cfg=cfg)
    assert ok is False
    assert llm.await_count == 0
    upsert.assert_not_awaited()


def test_ops_api_exports_set_affinity() -> None:
    assert "set_affinity" in ops_api.__all__
    assert callable(getattr(ops_api, "set_affinity", None))


def test_ops_api_exports_cleanup_observed_relationship_facts() -> None:
    assert "cleanup_observed_relationship_facts" in ops_api.__all__
    assert callable(getattr(ops_api, "cleanup_observed_relationship_facts", None))


def test_webui_config_maps_affinity_fields() -> None:
    cfg = LlmConfig()
    webui = get_llm_webui_config()
    assert webui.llm_relationship_affinity_enabled == cfg.llm_relationship_affinity_enabled
    assert webui.llm_relationship_affinity_ambient_enabled == cfg.llm_relationship_affinity_ambient_enabled
    assert webui.llm_relationship_affinity_delta_max == cfg.llm_relationship_affinity_delta_max
    assert webui.llm_relationship_affinity_llm_cooldown_s == cfg.llm_relationship_affinity_llm_cooldown_s
    assert webui.llm_relationship_affinity_llm_daily_limit == cfg.llm_relationship_affinity_llm_daily_limit
    assert webui.llm_relationship_affinity_daily_decay_step == cfg.llm_relationship_affinity_daily_decay_step
    assert webui.llm_relationship_affinity_silence_threshold == cfg.llm_relationship_affinity_silence_threshold
    assert webui.llm_relationship_affinity_silence_max_penalty == cfg.llm_relationship_affinity_silence_max_penalty


def test_memory_ops_config_maps_affinity_fields() -> None:
    webui = get_llm_webui_config()
    ops = get_llm_memory_ops_config(webui)
    assert ops.llm_relationship_affinity_enabled is True
    assert ops.llm_relationship_affinity_ambient_enabled is True
    assert ops.llm_relationship_affinity_delta_max == 0.20
    assert ops.llm_relationship_affinity_llm_cooldown_s == 24
    assert ops.llm_relationship_affinity_llm_daily_limit == 1000
    assert ops.llm_relationship_affinity_daily_decay_step == 0.005
    assert ops.llm_relationship_affinity_silence_threshold == -0.45
    assert ops.llm_relationship_affinity_silence_max_penalty == 40


def test_relationship_profile_parses_taboo_and_follow_up_slots() -> None:
    from pallas.product.llm.memory.relationship_profile import (
        build_relationship_render_parts,
        parse_relationship_fact_view,
    )

    view = parse_relationship_fact_view("希望被叫作阿明；雷点：别提早恋；待跟进：面试结果（2026-06-01提起）")
    assert view.taboos == ["别提早恋"]
    assert view.follow_ups == ["面试结果（2026-06-01提起）"]
    retained, guidance = build_relationship_render_parts(view, compact=True)
    guidance_text = "\n".join(guidance)
    assert "避免主动提及：别提早恋" in guidance_text
    assert "可在合适时机自然跟进：面试结果" in guidance_text
    assert all("雷点" not in item and "待跟进" not in item for item in retained)

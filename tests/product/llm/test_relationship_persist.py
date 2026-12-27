from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from pallas.product.llm import daily_budget
from pallas.product.llm.config import LlmConfig
from pallas.product.llm.memory import relationship_persist as relationships
from pallas.product.llm.provider_client import client


@pytest.mark.asyncio
async def test_affinity_skips_questions_and_keeps_rule_and_model_notes(monkeypatch, tmp_path):
    from pallas.product.llm.memory import rate_limit

    monkeypatch.setattr(rate_limit, "time", SimpleNamespace(monotonic=lambda: 0.0))
    monkeypatch.setattr(daily_budget, "plugin_data_dir", lambda *args, **kwargs: tmp_path)
    score = AsyncMock(return_value={"affinity_delta": 0, "confidence": 0.9, "stable_note": "希望被叫作小白"})
    save = AsyncMock(return_value=True)
    monkeypatch.setattr(relationships, "score_affinity_with_llm", score)
    monkeypatch.setattr(relationships, "upsert_relationship_profile", save)
    cfg = LlmConfig(llm_relationship_affinity_llm_cooldown_s=120)
    relationships.clear_affinity_state_for_tests()

    async def send(text):
        return await relationships.maybe_persist_relationship_from_utterance(
            1, 2, 3, text, speak_trigger="to_me", cfg=cfg
        )

    assert not await send("你好，明天会下雨吗？")
    assert await send("叫我小明")
    assert save.await_args.kwargs["content"] == "希望被叫作小明"
    score.assert_not_awaited()
    assert await send("我更希望大家叫我小白")
    assert save.await_args.kwargs["content"] == "希望被叫作小白"
    assert not await send("你真贴心")
    score.assert_awaited_once()


@pytest.mark.asyncio
async def test_affinity_reserves_attempts_across_restarts_but_skips_quota_pause(monkeypatch, tmp_path):
    monkeypatch.setattr(daily_budget, "plugin_data_dir", lambda *args, **kwargs: tmp_path)
    score = AsyncMock(return_value=None)
    monkeypatch.setattr(relationships, "score_affinity_with_llm", score)
    paused = True
    monkeypatch.setattr(client, "task_quota_paused", lambda task, cfg: paused)
    cfg = LlmConfig(llm_relationship_affinity_llm_daily_limit=1)
    relationships.clear_affinity_state_for_tests()

    async def send():
        await relationships.maybe_persist_relationship_from_utterance(
            1, 2, 3, "你真贴心", speak_trigger="alias", cfg=cfg
        )

    await send()
    score.assert_not_awaited()
    paused = False
    await send()
    score.assert_awaited_once()
    relationships.clear_affinity_state_for_tests()
    await send()
    score.assert_awaited_once()

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from pallas.product.llm import session_summary
from pallas.product.llm.config import LlmConfig
from pallas.product.llm.provider_client import LlmProviderError
from pallas.product.llm.provider_client import client as provider_client
from pallas.product.llm.session_models import LlmSessionSnapshotTurn


@pytest.fixture
def summary_runtime(monkeypatch: pytest.MonkeyPatch):
    cfg = LlmConfig(
        llm_chat_enabled=True,
        llm_session_enabled=True,
        llm_session_summary_enabled=True,
        llm_session_summary_threshold=8,
        llm_session_summary_keep_messages=4,
        llm_session_summary_cooldown_sec=60,
        llm_session_summary_daily_budget=2,
    )
    snapshot = [
        LlmSessionSnapshotTurn(role="user", content=f"话题 {i}", user_id=3, created_at=100 + i, message_id=str(i))
        for i in range(8)
    ]
    read = AsyncMock(return_value=snapshot)
    complete = AsyncMock()
    compact = AsyncMock(return_value=True)
    monkeypatch.setattr(session_summary, "is_llm_session_store_available", lambda: True)
    monkeypatch.setattr(session_summary, "read_user_llm_compaction_snapshot", read)
    monkeypatch.setattr(session_summary, "complete_chat_message", complete)
    monkeypatch.setattr(session_summary, "compact_user_llm_history_with_summary", compact)

    async def run(user_id: int = 3) -> bool:
        return await session_summary.maybe_compact_session_history(bot_id=1, group_id=2, user_id=user_id, cfg=cfg)

    session_summary.clear_session_summary_state_for_tests()
    yield cfg, run, complete, compact
    session_summary.clear_session_summary_state_for_tests()


def incomplete_summary() -> LlmProviderError:
    return LlmProviderError("incomplete", failure_class="incomplete_token_limit")


@pytest.mark.asyncio
async def test_token_limit_retries_once_and_compacts_original_snapshot(summary_runtime) -> None:
    cfg, run, complete, compact = summary_runtime
    complete.side_effect = [incomplete_summary(), {"content": "字" * 130}]

    assert await run()
    first, retry = complete.await_args_list
    assert first.kwargs["options"]["max_tokens"] == 160
    assert retry.kwargs["options"]["max_tokens"] == 320
    assert first.args[0][1] == retry.args[0][1]
    assert first.args[0][0]["content"] != retry.args[0][0]["content"]
    compact.assert_awaited_once_with(
        1,
        2,
        3,
        "字" * 120,
        keep_messages=4,
        source_message_ids=["0", "1", "2", "3"],
        summary_created_at=103,
        cfg=cfg,
    )
    assert not await run(user_id=4)
    assert complete.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked_by", ["daily_budget", "provider_quota"])
async def test_retry_rechecks_limits_and_cools_scope(summary_runtime, monkeypatch, blocked_by: str) -> None:
    cfg, run, complete, compact = summary_runtime
    provider_paused = False
    monkeypatch.setattr(provider_client, "task_quota_paused", lambda task, cfg: provider_paused)
    if blocked_by == "daily_budget":
        cfg.llm_session_summary_daily_budget = 1

    async def fail(*args, **kwargs):
        nonlocal provider_paused
        provider_paused = blocked_by == "provider_quota"
        raise incomplete_summary()

    complete.side_effect = fail
    assert not await run()
    provider_paused = False
    cfg.llm_session_summary_daily_budget = 2
    assert not await run()
    complete.assert_awaited_once()
    compact.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("errors", "attempts"),
    [
        ([LlmProviderError("rate limited", status=429, failure_class="incomplete_token_limit")], 1),
        ([LlmProviderError("unknown", failure_class="unknown")], 1),
        ([incomplete_summary(), incomplete_summary()], 2),
    ],
)
async def test_failed_summary_keeps_history_and_cools_scope(summary_runtime, errors, attempts: int) -> None:
    cfg, run, complete, compact = summary_runtime
    cfg.llm_session_summary_daily_budget = 4
    complete.side_effect = errors

    assert not await run()
    assert complete.await_count == attempts
    assert not await run()
    assert complete.await_count == attempts
    compact.assert_not_awaited()


@pytest.mark.asyncio
async def test_in_flight_request_reserves_daily_budget_and_propagates_cancellation(summary_runtime) -> None:
    cfg, run, complete, compact = summary_runtime
    cfg.llm_session_summary_daily_budget = 1
    reading_other_scope = asyncio.Event()
    finish_read = asyncio.Event()
    entered = asyncio.Event()
    pending = asyncio.Event()
    read = session_summary.read_user_llm_compaction_snapshot

    async def read_snapshot(bot_id, group_id, user_id, **kwargs):
        if user_id == 4:
            reading_other_scope.set()
            await finish_read.wait()
        return read.return_value

    async def wait_for_provider(*args, **kwargs):
        entered.set()
        await pending.wait()

    read.side_effect = read_snapshot
    complete.side_effect = wait_for_provider
    other_scope = asyncio.create_task(run(user_id=4))
    await reading_other_scope.wait()
    job = asyncio.create_task(run())
    await entered.wait()
    try:
        assert not await run()
        complete.side_effect = None
        complete.return_value = {"content": "继续聊原话题"}
        finish_read.set()
        assert not await other_scope
    finally:
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job

    assert not await run()
    complete.assert_awaited_once()
    compact.assert_not_awaited()
    cfg.llm_session_summary_daily_budget = 2
    assert await run()

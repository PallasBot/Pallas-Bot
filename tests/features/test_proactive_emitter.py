"""proactive_emitter 单出口与冷却限流。"""

from __future__ import annotations

import asyncio

import pytest

from pallas.product.llm import proactive_emitter as pe


@pytest.fixture(autouse=True)
def reset_proactive_state():
    pe.reset_proactive_budget_for_tests()
    pe._handlers.clear()
    pe._last_emit_at.clear()
    yield
    pe.reset_proactive_budget_for_tests()
    pe._handlers.clear()
    pe._last_emit_at.clear()


def test_emit_proactive_invokes_registered_handlers() -> None:
    seen: list[dict] = []

    async def handler(payload: dict) -> None:
        seen.append(payload)

    pe.register_proactive_handler("demo", handler)
    ok = asyncio.run(
        pe.emit_proactive(
            pe.ProactiveEmitContext(source="repeater", group_id=123, metadata={"k": "v"}),
        ),
    )
    assert ok is True
    assert seen == [{"source": "repeater", "group_id": 123, "user_id": None, "metadata": {"k": "v"}}]


def test_emit_proactive_respects_cooldown() -> None:
    calls = 0

    async def handler(_payload: dict) -> None:
        nonlocal calls
        calls += 1

    pe.register_proactive_handler("demo", handler)
    ctx = pe.ProactiveEmitContext(source="repeater")
    assert asyncio.run(pe.emit_proactive(ctx)) is True
    assert asyncio.run(pe.emit_proactive(ctx)) is False
    assert calls == 1
    assert pe.proactive_cooldown_remaining("repeater") > 0


def test_register_proactive_handler_replaces_same_name() -> None:
    order: list[str] = []

    async def first(_payload: dict) -> None:
        order.append("first")

    async def second(_payload: dict) -> None:
        order.append("second")

    pe.register_proactive_handler("demo", first)
    pe.register_proactive_handler("demo", second)
    asyncio.run(pe.emit_proactive(pe.ProactiveEmitContext(source="x")))
    assert order == ["second"]


def test_emit_proactive_without_handlers_does_not_consume_cooldown() -> None:
    ctx = pe.ProactiveEmitContext(source="repeater")
    assert asyncio.run(pe.emit_proactive(ctx)) is False
    assert pe.proactive_cooldown_remaining("repeater") == 0


@pytest.mark.asyncio
async def test_agent_budget_does_not_limit_repeater(monkeypatch):
    from pallas.product.llm import config, webui_config

    cfg = config.LlmConfig()
    assert cfg.llm_agent_followup_daily_limit == 3
    monkeypatch.setattr(config, "_cached_llm_config", cfg)
    seen = []

    async def handler(payload):
        seen.append(payload["source"])

    pe.register_proactive_handler("demo", handler)
    cfg.llm_agent_followup_daily_limit = 0
    assert webui_config.get_llm_webui_config().llm_agent_followup_daily_limit == 0
    assert not await pe.emit_group_proactive(pe.ProactiveEmitContext("followup", 123))
    assert await pe.emit_proactive(pe.ProactiveEmitContext("repeater.speak", 123))
    cfg.llm_agent_followup_daily_limit = 1
    assert await pe.emit_group_proactive(pe.ProactiveEmitContext("followup", 123))
    assert not await pe.emit_group_proactive(pe.ProactiveEmitContext("other", 123))
    assert seen == ["repeater.speak", "followup"]


@pytest.mark.asyncio
async def test_group_budget_reserves_during_send_and_releases_on_failure():
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow():
        started.set()
        await release.wait()
        return True

    async def sent():
        return True

    async def failed():
        raise RuntimeError

    with pytest.raises(RuntimeError):
        await pe.run_group_proactive(1, failed)
    assert pe.proactive_daily_count(1) == 0
    first = asyncio.create_task(pe.run_group_proactive(1, slow))
    await started.wait()
    assert not await pe.run_group_proactive(1, sent)
    assert await pe.run_group_proactive(2, sent)
    release.set()
    assert await first
    assert await pe.run_group_proactive(1, sent)
    assert await pe.run_group_proactive(1, sent)
    assert not await pe.run_group_proactive(1, sent)
    assert pe.proactive_daily_count(1) == 3


@pytest.mark.asyncio
async def test_group_events_isolate_cooldown_and_ignore_failed_handlers():
    async def handler(payload):
        if payload["group_id"] == 3:
            raise RuntimeError

    pe.register_proactive_handler("demo", handler)
    for group in (1, 2):
        ctx = pe.ProactiveEmitContext("followup", group)
        assert await pe.emit_group_proactive(ctx)
        assert not await pe.emit_group_proactive(ctx)
    assert not await pe.emit_group_proactive(pe.ProactiveEmitContext("followup", 3))
    assert pe.proactive_daily_count(3) == 0

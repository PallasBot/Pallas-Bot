from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from nonebot.adapters.onebot.v11 import GroupMessageEvent, Message

from pallas.core.platform.ingress.claim_gate import (
    IngressClaimError,
    ingress_gate_runtime_active,
    run_ingress_message_claim,
    unified_ingress_once_claim,
)
from pallas.core.platform.ingress.unified_pass import reset_unified_ingress_once_pass_for_tests


def _event() -> GroupMessageEvent:
    return GroupMessageEvent.model_construct(
        time=100,
        self_id=111,
        post_type="message",
        message_type="group",
        sub_type="normal",
        user_id=999,
        group_id=12345,
        message_id=1,
        message=Message("hi"),
        raw_message="hi",
    )


def test_ingress_gate_runtime_is_active() -> None:
    assert ingress_gate_runtime_active() is True


@pytest.mark.asyncio
async def test_unified_ingress_claim_returns_timer_mark(monkeypatch: pytest.MonkeyPatch) -> None:
    reset_unified_ingress_once_pass_for_tests()
    once = AsyncMock(return_value=True)
    monkeypatch.setattr("pallas.core.platform.ingress.claim_gate.try_claim_group_message_once", once)

    marks = await run_ingress_message_claim(_event(), body="hi", user_id=999)

    assert marks == ["once_claim"]
    once.assert_awaited_once()


@pytest.mark.asyncio
async def test_unified_ingress_once_claim_raises_when_lost(monkeypatch: pytest.MonkeyPatch) -> None:
    reset_unified_ingress_once_pass_for_tests()
    monkeypatch.setattr(
        "pallas.core.platform.ingress.claim_gate.try_claim_group_message_once",
        AsyncMock(return_value=False),
    )

    with pytest.raises(IngressClaimError) as exc:
        await unified_ingress_once_claim(_event(), body="hi", user_id=999)

    assert exc.value.outcome == "once_claim_lost"
    assert exc.value.record_claim_lost is True

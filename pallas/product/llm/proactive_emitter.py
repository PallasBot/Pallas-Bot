"""主动/定时消息统一出口（heartbeat / proactive）。"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from nonebot import logger

ProactiveHandler = Callable[[dict[str, Any]], Awaitable[None]]

_handlers: list[tuple[str, ProactiveHandler]] = []
_last_emit_at: dict[tuple[str, int | None], float] = {}
_cooldown_sec = 30.0
_daily_counts: dict[int, int] = {}
_day = date.today()
_sending: set[int] = set()


@dataclass(slots=True)
class ProactiveEmitContext:
    source: str
    group_id: int | None = None
    user_id: int | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


def register_proactive_handler(name: str, handler: ProactiveHandler) -> None:
    key = (name or "").strip()
    if not key:
        return
    _handlers[:] = [(n, h) for n, h in _handlers if n != key]
    _handlers.append((key, handler))


def proactive_cooldown_remaining(source: str, group_id: int | None = None) -> float:
    last = _last_emit_at.get((source, group_id))
    if last is None:
        return 0
    remain = _cooldown_sec - (time.monotonic() - last)
    return max(0.0, remain)


async def emit_proactive(ctx: ProactiveEmitContext) -> bool:
    """按来源和群冷却，至少一个消费者成功后才计入。"""
    if not _handlers:
        logger.debug("Proactive emission skipped with no registered handler for source [{}]", ctx.source)
        return False
    if proactive_cooldown_remaining(ctx.source, ctx.group_id) > 0:
        logger.debug("Proactive emission was skipped due to cooldown for source [{}]", ctx.source)
        return False
    payload = {
        "source": ctx.source,
        "group_id": ctx.group_id,
        "user_id": ctx.user_id,
        "metadata": dict(ctx.metadata),
    }
    delivered = False
    for name, handler in _handlers:
        try:
            await handler(payload)
            delivered = True
        except Exception:
            logger.exception("Proactive handler failed for name [{}]", name)
    if delivered:
        _last_emit_at[ctx.source, ctx.group_id] = time.monotonic()
    return delivered


def proactive_daily_count(group_id: int) -> int:
    global _day
    today = date.today()
    if today != _day:
        _daily_counts.clear()
        _day = today
    return _daily_counts.get(int(group_id), 0)


def followup_block_reason(group_id: int) -> str:
    from pallas.product.llm.config import get_llm_config

    limit = int(getattr(get_llm_config(), "llm_agent_followup_daily_limit", 0) or 0)
    if limit <= 0:
        return "followup_disabled"
    if group_id <= 0:
        return "followup_group_required"
    if group_id in _sending:
        return "followup_busy"
    if proactive_daily_count(group_id) >= limit:
        return "followup_daily_limit"
    return ""


async def run_group_proactive(group_id: int, send: Callable[[], Awaitable[bool]]) -> bool:
    if followup_block_reason(group_id):
        return False
    _sending.add(group_id)
    try:
        if not await send():
            return False
        _daily_counts[group_id] = proactive_daily_count(group_id) + 1
        return True
    finally:
        _sending.remove(group_id)


def reset_proactive_budget_for_tests() -> None:
    _daily_counts.clear()


async def emit_group_proactive(ctx: ProactiveEmitContext) -> bool:
    return await run_group_proactive(int(ctx.group_id or 0), lambda: emit_proactive(ctx))

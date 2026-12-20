"""行为反馈自动结算：定期对观察窗口已过的行为 run 推断效果并落盘。

行为 run 在投递时写入 runs.jsonl，效果（engaged/neutral/ignored/awkward/derailed）
此前只在 WebUI 查看会话详情时惰性结算；本模块提供后台 loop 定期结算，
让行为 pattern 的 success_score 学习不依赖人工查看。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any

from nonebot import get_driver, logger

from pallas.core.foundation.logging import log_rate_limited
from pallas.product.llm.behavior import BehaviorOutcome, BehaviorRun, expresses_interest, infer_behavior_feedback
from pallas.product.llm.behavior_store import list_behavior_runs, settle_behavior_run_outcome
from pallas.product.llm.session_store import (
    is_llm_session_store_available,
    list_group_ambient_messages,
    list_user_llm_messages,
)

_SETTLE_INTERVAL_SEC = 300
_SETTLE_WINDOW_SEC = 90
_SETTLE_RUN_LIMIT = 10_000
# 每轮最多结算条数：backlog 分多轮消化，避免一次性大批量结算
# 阻塞事件循环。
_SETTLE_MAX_PER_PASS = 300

_startup_bound = False
_settle_task: asyncio.Task[Any] | None = None


@dataclass(frozen=True, slots=True)
class TopicInterest:
    term: str
    voluntary: bool
    choice: str = ""

    def hint(self) -> str:
        if self.choice:
            return f"以前和这位群友聊「{self.term}」时，你说过「{self.choice}」。这是你当时的取舍，可以有新想法。"
        reason = "有一次你主动接话，对方也接着聊了" if self.voluntary else "你曾在交流中表达过兴趣"
        return f"你和这位群友在不同日子聊过「{self.term}」，{reason}。别据此猜以前的细节。"


InterestIndex = dict[tuple[int, int, int], dict[str, TopicInterest]]
_interests: InterestIndex = {}


def build_topic_interests(runs: list[BehaviorRun], now: int) -> InterestIndex:
    from pallas.product.llm.memory.auto_episode import delivered_choice

    first_seen = {}
    interests = {}
    for run in sorted(runs, key=lambda item: item.created_at):
        if (
            run.disabled
            or not run.bot_id
            or not run.group_id
            or not run.user_id
            or not 0 <= now - run.created_at < 14 * 86400
        ):
            continue
        key = (run.bot_id, run.group_id, run.user_id)
        if (
            run.score_delta < 0
            and run.final_outcome in (BehaviorOutcome.AWKWARD, BehaviorOutcome.DERAILED)
            and (run.auto_feedback_payload.get("source") != "ambient")
        ):
            for term in list(first_seen.get(key, {})):
                if term in run.user_text.lower() or term in run.reply_text.lower():
                    del first_seen[key][term]
                    interests.get(key, {}).pop(term, None)
            continue
        topics = run.auto_feedback_payload.get("confirmed_topics")
        if not topics or run.final_outcome not in (BehaviorOutcome.NEUTRAL, BehaviorOutcome.ENGAGED):
            continue
        voluntary = (
            run.auto_feedback_payload.get("voluntary_reply") is True
            and run.auto_feedback_payload.get("source") in {"session", "mixed"}
            and not run.auto_feedback_payload.get("rejection_tone")
        )
        choice = delivered_choice(run.reply_text) if not run.auto_feedback_payload.get("rejection_tone") else ""
        initiated = voluntary or expresses_interest(run.reply_text)
        history = first_seen.setdefault(key, {})
        for term in topics:
            mentioned = term in run.reply_text.lower()
            evidence = history.setdefault(term, {})
            chose_topic = term in choice
            if chose_topic:
                evidence["choice"] = choice
            interested = initiated or chose_topic
            if mentioned:
                evidence.setdefault("mentioned", run.created_at)
            if interested:
                evidence.setdefault("interested", run.created_at)
            if voluntary:
                evidence["voluntary"] = True
            cutoff = run.created_at - 86400
            if (interested and evidence.get("mentioned", now) <= cutoff) or (
                mentioned and evidence.get("interested", now) <= cutoff
            ):
                interests.setdefault(key, {})[term] = TopicInterest(
                    term, "voluntary" in evidence, evidence.get("choice", "")
                )
    return {key: terms for key, terms in interests.items() if terms}


def matched_interest(bot_id: int, group_id: int | None, user_id: int, text: str) -> TopicInterest | None:
    from pallas.product.llm.memory.followup_guard import allows_topic_followup

    topics = _interests.get((bot_id, group_id, user_id))
    if not topics or not allows_topic_followup(text):
        return None
    plain = text.lower()
    term = min((term for term in topics if term in plain), key=lambda t: (-len(t), plain.index(t)), default="")
    return topics.get(term)


async def settle_pending_behavior_runs(*, now: int | None = None) -> int:
    """结算观察窗口已过的未结算行为 run；返回本次结算数量。"""
    if not is_llm_session_store_available():
        return 0
    now = int(now or time.time())
    global _interests
    runs = await asyncio.to_thread(list_behavior_runs, limit=_SETTLE_RUN_LIMIT)
    settled = 0
    for index, run in enumerate(runs):
        if settled >= _SETTLE_MAX_PER_PASS:
            break
        if run.final_outcome is not None or int(run.created_at) <= 0:
            continue
        if now - int(run.created_at) < _SETTLE_WINDOW_SEC:
            continue
        bot_id = int(run.bot_id or 0)
        user_id = int(run.user_id or 0)
        if bot_id <= 0 or user_id <= 0:
            continue
        try:
            turns = await list_user_llm_messages(bot_id, run.group_id, user_id, limit=50)
            ambient = await list_group_ambient_messages(bot_id, run.group_id, limit=50)
        except Exception as exc:
            log_rate_limited(logger, "warning", "behavior_feedback.query", "行为反馈查询失败：{}", exc)
            continue
        outcome, payload = infer_behavior_feedback(run=run, turns=turns, ambient_turns=ambient, now=now)
        if outcome is None:
            continue
        updated = await asyncio.to_thread(
            settle_behavior_run_outcome,
            run.request_id,
            final_outcome=outcome,
            auto_feedback_payload=payload,
        )
        if updated is not None:
            runs[index] = updated
            settled += 1
    _interests = build_topic_interests(runs, now)
    from pallas.product.llm.memory.followup_guard import refresh_plan_index

    await refresh_plan_index(now)
    return settled


async def _settle_loop() -> None:
    while True:
        await asyncio.sleep(_SETTLE_INTERVAL_SEC)
        try:
            await settle_pending_behavior_runs()
        except Exception as exc:
            log_rate_limited(logger, "warning", "behavior_feedback.loop", "行为反馈自动结算失败：{}", exc)


def register_behavior_feedback_loop() -> None:
    global _startup_bound, _settle_task
    if _startup_bound:
        return
    _startup_bound = True
    driver = get_driver()

    @driver.on_startup
    async def _on_startup() -> None:
        global _settle_task
        _settle_task = asyncio.create_task(_settle_loop(), name="behavior_feedback_settle")

    @driver.on_shutdown
    async def _on_shutdown() -> None:
        global _settle_task
        if _settle_task is not None:
            _settle_task.cancel()
            await asyncio.gather(_settle_task, return_exceptions=True)
            _settle_task = None

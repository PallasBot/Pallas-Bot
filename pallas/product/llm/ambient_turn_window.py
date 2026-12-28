"""按群观察一批消息。一次查看只选择一个目标，未查看的消息短暂保留。"""

from __future__ import annotations

import asyncio
from contextvars import copy_context
from dataclasses import dataclass, field
from functools import partial
from typing import TYPE_CHECKING

from nonebot import logger

from pallas.core.foundation.logging import log_rate_limited
from pallas.product.llm.current_turn_decision import (
    CurrentTurnAction,
    CurrentTurnDecisionInput,
    ReplyTargetCandidate,
    decide_current_turn_with_model,
)
from pallas.product.llm.speak_perception import SpeakDecision

if TYPE_CHECKING:
    from collections.abc import Callable

    from pallas.product.llm.config import LlmConfig
    from pallas.product.llm.current_turn_decision import CurrentTurnDecision

MAX_MESSAGES = 6
MAX_AGE = 15.0
Scope = tuple[int, int]


@dataclass
class AmbientCandidate:
    sender: int
    message_id: int
    text: str
    sample: Callable[[], SpeakDecision]
    resolve: Callable[[SpeakDecision, CurrentTurnDecision | None], None]
    mutual: bool = False
    engaged: bool = False
    familiar: bool = False
    plan: bool = False
    interest: int = 0
    reception: int = 0
    received: float = 0
    config: LlmConfig | None = None
    settled: bool = field(default=False, init=False)

    def settle(self, result: SpeakDecision, decision: CurrentTurnDecision | None) -> None:
        if not self.settled:
            self.settled = True
            self.resolve(result, decision)

    def skip(self, reason: str = "ambient_coalesced") -> None:
        self.settle(SpeakDecision(False, reason), None)

    def option(self, relationship: str) -> ReplyTargetCandidate:
        return ReplyTargetCandidate(
            message_id=self.message_id,
            sender_id=self.sender,
            text=self.text,
            relationship=relationship,
            mutual=self.mutual,
            engaged=self.engaged,
            familiar=self.familiar,
            plan=self.plan,
            interest=self.interest,
            reception=self.reception,
        )


@dataclass
class AmbientWindow:
    key: Scope
    idle: float
    timer: asyncio.TimerHandle | None = None
    candidates: list[AmbientCandidate] = field(default_factory=list)
    model_enabled: bool = False
    missed: bool = False
    started: float = 0

    def schedule(self, delay: float, *, quiet: bool = False) -> None:
        if self.timer:
            self.timer.cancel()
        self.timer = asyncio.get_running_loop().call_later(delay, partial(self.finish, quiet=quiet))

    def offer(self, candidate: AmbientCandidate, *, model_enabled: bool) -> None:
        loop = asyncio.get_running_loop()
        now = candidate.received = loop.time()
        context = copy_context()
        resolve = candidate.resolve
        candidate.resolve = lambda result, decision: context.run(resolve, result, decision)
        if self.candidates and (
            self.candidates[-1].config is not candidate.config or self.model_enabled != model_enabled
        ):
            for item in self.candidates:
                item.skip()
            self.candidates.clear()
        if not self.candidates or self.missed:
            self.started = now
        self.missed = False
        self.model_enabled = model_enabled
        while self.candidates and now - self.candidates[0].received >= MAX_AGE:
            self.candidates.pop(0).skip("ambient_expired")
        self.candidates.append(candidate)
        if len(self.candidates) > MAX_MESSAGES:
            self.candidates.pop(0).skip()
        # 持续刷屏时也要封窗；首条起最多等三个防抖周期。
        self.schedule(min(self.idle, self.started + 3 * self.idle - now, MAX_AGE / 2))

    def wait_after_miss(self) -> None:
        self.missed = True
        first, last = self.candidates[0], self.candidates[-1]
        interval = (last.received - first.received) / max(1, len(self.candidates) - 1)
        # 样本不足时只保留到下条消息，不定时再抽。
        if not interval:
            self.timer = asyncio.get_running_loop().call_later(MAX_AGE, self.finish, False)
        else:
            self.schedule(max(self.idle, interval), quiet=True)

    def finish(self, selected: bool = True, *, quiet: bool = False) -> asyncio.Task[None] | None:
        if _BUFFERS.get(self.key) is not self:
            return None
        if self.timer:
            self.timer.cancel()
        now = asyncio.get_running_loop().time()
        while self.candidates and now - self.candidates[0].received >= MAX_AGE:
            self.candidates.pop(0).skip("ambient_miss" if self.missed else "ambient_expired")
        if not self.candidates:
            del _BUFFERS[self.key]
            return None
        if selected and self.key in _SELECTING:
            self.schedule(0.5, quiet=quiet)
            return None
        result = self.candidates[-1].sample() if selected else SpeakDecision(False, "ambient_coalesced")
        if result.reason == "ambient_miss" and self.idle:
            if quiet:
                self.timer = asyncio.get_running_loop().call_later(
                    MAX_AGE - (now - self.candidates[-1].received), self.finish, False
                )
            else:
                self.wait_after_miss()
            return None
        del _BUFFERS[self.key]
        candidates, self.candidates = self.candidates, []
        if result.should_speak and self.model_enabled:
            task = asyncio.create_task(choose_topic(self.key, candidates))
            _SELECTING[self.key] = task
            task.add_done_callback(partial(self.selection_done, candidates))
            return task
        for item in candidates[:-1]:
            item.skip()
        candidates[-1].settle(result, None)
        return None

    def selection_done(self, candidates: list[AmbientCandidate], task: asyncio.Task[None]) -> None:
        if _SELECTING.get(self.key) is task:
            del _SELECTING[self.key]
        for item in candidates:
            if not item.settled:
                item.skip()


async def request_topic(key: Scope, candidates: list[AmbientCandidate]) -> CurrentTurnDecision:
    from pallas.product.llm.config import get_llm_config
    from pallas.product.llm.memory.inject import affinity_level, read_turn_relationship

    cfg = get_llm_config()
    labels: dict[int, str] = {}
    for sender in dict.fromkeys(item.sender for item in candidates):
        relation = await read_turn_relationship(*key, sender, cfg)
        labels[sender] = affinity_level(relation.affinity) if relation.affinity is not None else ""
    turn = CurrentTurnDecisionInput(
        text="", reply_candidates=[item.option(labels[item.sender]) for item in candidates], select_topic=True
    )
    return await decide_current_turn_with_model(turn, enabled=True)


async def choose_topic(key: Scope, candidates: list[AmbientCandidate]) -> None:
    remaining = MAX_AGE - (asyncio.get_running_loop().time() - candidates[-1].received)
    try:
        async with asyncio.timeout(remaining):
            decision = await request_topic(key, candidates)
    except TimeoutError:
        for item in candidates:
            item.skip("ambient_expired")
        return
    except asyncio.CancelledError:
        for item in candidates:
            item.skip("ambient_coalesced")
        raise
    except Exception as exc:
        log_rate_limited(
            logger,
            "warning",
            f"ambient_topic_select_failed:{key[0]}:{key[1]}",
            "Ambient topic selection failed for bot [{}] in group [{}]: [{}]",
            key[0],
            key[1],
            exc,
        )
        for item in candidates:
            item.skip("ambient_no_selection")
        return
    matches = [item for item in candidates if item.message_id == decision.reply_message_id]
    valid = decision.action == CurrentTurnAction.REPLY and decision.trace.source == "model" and len(matches) == 1
    for item in candidates:
        if asyncio.get_running_loop().time() - item.received >= MAX_AGE:
            item.skip("ambient_expired")
        elif valid and item is matches[0]:
            item.settle(SpeakDecision(True, "ambient"), decision)
        else:
            item.skip("ambient_coalesced" if valid else "ambient_no_selection")


_BUFFERS: dict[Scope, AmbientWindow] = {}
_SELECTING: dict[Scope, asyncio.Task[None]] = {}


def cancel_window(key: Scope) -> None:
    if task := _SELECTING.pop(key, None):
        task.cancel()
    if buf := _BUFFERS.get(key):
        buf.finish(False)


def window_for(key: Scope, idle_sec: float = 1.5) -> AmbientWindow:
    if key not in _BUFFERS:
        _BUFFERS[key] = AmbientWindow(key, idle_sec)
    return _BUFFERS[key]

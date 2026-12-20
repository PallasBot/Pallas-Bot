"""群聊连续消息共用一次普通接话抽样。"""

from __future__ import annotations

import asyncio
from contextvars import copy_context
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from pallas.core.foundation.config.repo_settings import repo_env_raw_value
from pallas.product.llm.current_turn_decision import (
    CurrentTurnAction,
    CurrentTurnDecisionInput,
    ReplyTargetCandidate,
    decide_current_turn_with_model,
)
from pallas.product.llm.speak_perception import SpeakDecision

if TYPE_CHECKING:
    from collections.abc import Callable

    from pallas.product.llm.current_turn_decision import CurrentTurnDecision

_DEFAULT_IDLE_SEC = 1.5


@dataclass
class AmbientCandidate:
    rank: tuple[int, int]
    sender: int
    message_id: int
    text: str
    sample: Callable[[], SpeakDecision]
    resolve: Callable[[SpeakDecision, CurrentTurnDecision | None], None]

    def skip(self, reason: str = "ambient_coalesced") -> None:
        self.resolve(SpeakDecision(False, reason, self.rank[1]), None)


@dataclass
class AmbientWindow:
    key: tuple[int, int]
    timer: asyncio.TimerHandle | None = None
    speaker: int = 0
    fragments: tuple[str, ...] = ()
    candidates: list[AmbientCandidate] = field(default_factory=list)

    def add_text(self, user_id: int, text: str) -> str:
        if not text or user_id != self.speaker or len(text) > 48:
            self.fragments = ()
        self.speaker = user_id
        if text and len(text) <= 48:
            self.fragments = (*self.fragments[-2:], text)
            return "\n".join(self.fragments)
        return text

    def offer(self, candidate: AmbientCandidate, *, model_enabled: bool) -> None:
        context = copy_context()
        resolve = candidate.resolve
        candidate.resolve = lambda result, decision: context.run(resolve, result, decision)
        self.candidates.insert(0, candidate)
        self.candidates.sort(key=lambda item: item.rank, reverse=True)
        kept = []
        for item in self.candidates:
            if len(kept) >= (3 if model_enabled else 1) or any(item.sender == other.sender for other in kept):
                item.skip()
            else:
                kept.append(item)
        self.candidates = kept

    def finish(self, selected: bool = True) -> asyncio.Task[None] | None:
        if _BUFFERS.get(self.key) is not self:
            return
        del _BUFFERS[self.key]
        if self.timer:
            self.timer.cancel()
        candidates, self.candidates = self.candidates, []
        if not selected or not candidates or self.key in _SELECTING:
            for item in candidates:
                item.skip()
            return None
        first, *others = candidates
        result = first.sample()
        if (
            others
            and result.should_speak
            and all(item.text and item.message_id and item.sender > 0 for item in candidates)
        ):
            task = asyncio.create_task(choose_topic(candidates))
            _SELECTING[self.key] = task
            task.add_done_callback(self.selection_done)
            return task
        for item in others:
            item.skip()
        first.resolve(result, None)
        return None

    def selection_done(self, task: asyncio.Task[None]) -> None:
        if _SELECTING.get(self.key) is task:
            del _SELECTING[self.key]


async def choose_topic(candidates: list[AmbientCandidate]) -> None:
    """用已有轮次决策名额选人，个人记忆和工具权限在选定后单独检查。"""
    options = [
        ReplyTargetCandidate(message_id=item.message_id, sender_id=item.sender, text=item.text) for item in candidates
    ]
    turn = CurrentTurnDecisionInput(text="", reply_candidates=options, select_topic=True)
    decision = await decide_current_turn_with_model(turn, enabled=True)
    matches = [item for item in candidates if item.message_id == decision.reply_message_id]
    valid = decision.action == CurrentTurnAction.REPLY and decision.trace.source == "model" and len(matches) == 1
    for item in candidates:
        if valid and item is matches[0]:
            item.resolve(SpeakDecision(True, "ambient", item.rank[1]), decision)
        else:
            item.skip("ambient_coalesced" if valid else "ambient_no_selection")


_BUFFERS: dict[tuple[int, int], AmbientWindow] = {}
_SELECTING: dict[tuple[int, int], asyncio.Task[None]] = {}


def ambient_turn_window_enabled() -> bool:
    raw = repo_env_raw_value("PALLAS_LLM_AMBIENT_TURN_WINDOW")
    if raw is None:
        return True
    text = str(raw).strip().lower()
    if text in ("0", "false", "no", "off"):
        return False
    return True


def ambient_turn_idle_sec() -> float:
    raw = repo_env_raw_value("PALLAS_LLM_AMBIENT_TURN_IDLE_SEC")
    if raw is None:
        return _DEFAULT_IDLE_SEC
    try:
        return max(0.2, float(str(raw).strip()))
    except ValueError:
        return _DEFAULT_IDLE_SEC


def cancel_window(key: tuple[int, int]) -> None:
    if task := _SELECTING.pop(key, None):
        task.cancel()
    if buf := _BUFFERS.get(key):
        buf.finish(False)


def window_for(key: tuple[int, int]) -> AmbientWindow:
    if key not in _BUFFERS:
        buf = _BUFFERS[key] = AmbientWindow(key)
        buf.timer = asyncio.get_running_loop().call_later(ambient_turn_idle_sec(), buf.finish)
    return _BUFFERS[key]

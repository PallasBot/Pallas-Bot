"""群聊连续消息共用一次普通接话抽样。"""

from __future__ import annotations

import asyncio
from contextvars import copy_context
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pallas.core.foundation.config.repo_settings import repo_env_raw_value

if TYPE_CHECKING:
    from collections.abc import Callable

_DEFAULT_IDLE_SEC = 1.5


@dataclass
class AmbientWindow:
    key: tuple[int, int]
    timer: asyncio.TimerHandle | None = None
    speaker: int = 0
    fragments: tuple[str, ...] = ()
    rank: tuple[int, int] = (-1, 0)
    resolve: Callable[[bool], None] | None = None

    def add_text(self, user_id: int, text: str) -> str:
        if not text or user_id != self.speaker or len(text) > 48:
            self.fragments = ()
        self.speaker = user_id
        if text and len(text) <= 48:
            self.fragments = (*self.fragments[-2:], text)
            return "\n".join(self.fragments)
        return text

    def offer(self, rank: tuple[int, int], resolve: Callable[[bool], None]) -> None:
        if rank < self.rank:
            resolve(False)
            return
        if self.resolve:
            self.resolve(False)
        context = copy_context()
        self.rank = rank
        self.resolve = lambda selected: context.run(resolve, selected)

    def finish(self, selected: bool = True) -> None:
        if _BUFFERS.get(self.key) is not self:
            return
        del _BUFFERS[self.key]
        if self.timer:
            self.timer.cancel()
        resolve, self.resolve = self.resolve, None
        if resolve:
            resolve(selected)


_BUFFERS: dict[tuple[int, int], AmbientWindow] = {}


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
    if buf := _BUFFERS.get(key):
        buf.finish(False)


def window_for(key: tuple[int, int]) -> AmbientWindow:
    if key not in _BUFFERS:
        buf = _BUFFERS[key] = AmbientWindow(key)
        buf.timer = asyncio.get_running_loop().call_later(ambient_turn_idle_sec(), buf.finish)
    return _BUFFERS[key]

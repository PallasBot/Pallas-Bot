"""同一事件循环内按会话收集短时间内的补句。"""

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from contextvars import Context, copy_context
from dataclasses import dataclass
from weakref import WeakValueDictionary

from pallas.product.llm.chat_queue import (
    PendingChat,
    append_queued_fragment,
    combine_fragments,
    record_queue_exit,
    wait_seconds,
)
from pallas.product.llm.config import LlmConfig


@dataclass
class Window:
    entry: PendingChat
    submit: Callable[[PendingChat], None]
    timer: asyncio.TimerHandle
    context: Context


_windows: dict[str, Window] = {}
_ingress: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()


@asynccontextmanager
async def ingress_lock(key: str) -> AsyncGenerator[None, None]:
    async with _ingress.setdefault(key, asyncio.Lock()):
        # 已到达的补句可能仍在等待别名查询，判定后按原截止时间恢复计时。
        window = _windows.get(key)
        timer = window.timer if window else None
        if timer:
            timer.cancel()
        try:
            yield
        finally:
            if window and timer and _windows.get(key) is window and window.timer is timer:
                window.timer = asyncio.get_running_loop().call_at(timer.when(), finish, key, context=window.context)


def clear_windows_for_tests() -> None:
    for window in _windows.values():
        window.timer.cancel()
    _windows.clear()


def receiving(key: str) -> bool:
    return key in _ingress or key in _windows


def finish(key: str, *, cancel: bool = False) -> None:
    window = _windows.pop(key, None)
    if window is None:
        return
    window.timer.cancel()
    if cancel or not window.entry.msg:
        record_queue_exit(window.entry, "stop_request" if cancel else "empty_mention")
    else:
        window.submit(window.entry)


def append_fragment(key: str, extra: PendingChat, cfg: LlmConfig) -> bool:
    window = _windows.get(key)
    if window is None:
        return cfg.llm_chat_queue_merge and append_queued_fragment(key, extra, cfg)
    merged = combine_fragments(window.entry, extra)
    if merged is None:
        return False
    absorbed = extra if merged.turn_id == window.entry.turn_id else window.entry
    record_queue_exit(absorbed, "debounce_merged", merged.turn_id)
    window.entry = merged
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait_seconds(merged, cfg)
    if deadline < window.timer.when():
        window.timer.cancel()
        window.timer = loop.call_at(deadline, finish, key, context=window.context)
    return True


def collect(key: str, entry: PendingChat, cfg: LlmConfig, submit: Callable[[PendingChat], None]) -> None:
    if append_fragment(key, entry, cfg):
        return
    finish(key)
    delay = wait_seconds(entry, cfg)
    if delay:
        timer = asyncio.get_running_loop().call_later(delay, finish, key)
        _windows[key] = Window(entry, submit, timer, copy_context())
    elif entry.msg:
        submit(entry)

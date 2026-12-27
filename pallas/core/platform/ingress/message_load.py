from __future__ import annotations

import contextvars
import time
from typing import Literal

OverloadSource = Literal["matcher", "lane", "send"]
_OVERLOAD_UNTIL = 0.0
_OVERLOAD_SOURCE: OverloadSource | None = None
_LEARN_WINDOW: tuple[float, OverloadSource | None] = (0.0, None)
_LAST_ACTIVITY = time.monotonic()
_LANE_WAIT_OVERLOAD_MS = 250
# 阈值属低频变化配置，秒级缓存避免每 matcher 匹配反复读盘（repo_env_raw_value→4 stat）
_LANE_WAIT_OVERLOAD_CACHE_TTL_SEC = 5.0
_lane_wait_overload_cache: int | None = None
_lane_wait_overload_cached_at: float = 0.0
# 本条事件在过载时选择「降质接话」而非整段丢弃闲聊
_CHAT_DEGRADED = contextvars.ContextVar[str | None]("ingress_chat_degraded", default=None)


def mark_activity() -> None:
    global _LAST_ACTIVITY
    _LAST_ACTIVITY = time.monotonic()


def idle_seconds() -> float:
    return max(0.0, time.monotonic() - _LAST_ACTIVITY)


def signal_overload(duration: float = 5.0, *, source: OverloadSource = "matcher") -> None:
    global _OVERLOAD_UNTIL, _OVERLOAD_SOURCE, _LEARN_WINDOW
    if duration <= 0:
        return
    until = time.monotonic() + duration
    if source != "lane" and until > _LEARN_WINDOW[0]:
        _LEARN_WINDOW = (until, source)
    if until > _OVERLOAD_UNTIL:
        _OVERLOAD_UNTIL = until
        _OVERLOAD_SOURCE = source
        from pallas.core.platform.ingress.dispatch_metrics import record_overload_signal

        record_overload_signal(source)


def is_overloaded() -> bool:
    return time.monotonic() < _OVERLOAD_UNTIL


def should_pause_tasks() -> bool:
    return is_overloaded()


def overload_source() -> OverloadSource | None:
    return _OVERLOAD_SOURCE if is_overloaded() else None


def mark_chat_degraded(enabled: bool = True, *, source: str | None = None) -> contextvars.Token[str | None]:
    reason = source or overload_source() or "other"
    return _CHAT_DEGRADED.set(reason if enabled else None)


def reset_chat_degraded(token: contextvars.Token[str | None]) -> None:
    _CHAT_DEGRADED.reset(token)


def is_chat_degraded() -> bool:
    return bool(_CHAT_DEGRADED.get())


def chat_shed_reason() -> str | None:
    """优先保留本条消息进入降级时的原因，避免异步学习被后续信号重新归因。"""
    return _CHAT_DEGRADED.get() or overload_source()


def should_shed_chat_sidework() -> bool:
    """聊天侧任务仍遵循全部降级信号，学习另行判断。"""
    return chat_shed_reason() is not None


def learn_shed_reason() -> str | None:
    reason = _CHAT_DEGRADED.get()
    if reason and reason != "lane":
        return reason
    # 较长的通道保护窗口不能遮蔽同时生效的发送或候选保护。
    until, source = _LEARN_WINDOW
    return source if time.monotonic() < until else None


def lane_wait_overload_threshold_ms() -> int:
    global _lane_wait_overload_cache, _lane_wait_overload_cached_at
    now = time.monotonic()
    if (
        _lane_wait_overload_cache is not None
        and now - _lane_wait_overload_cached_at < _LANE_WAIT_OVERLOAD_CACHE_TTL_SEC
    ):
        return _lane_wait_overload_cache

    from pallas.core.foundation.config.repo_settings import repo_env_raw_value

    raw = repo_env_raw_value("PALLAS_LANE_WAIT_OVERLOAD_MS")
    if raw is None:
        value: int = _LANE_WAIT_OVERLOAD_MS
    else:
        try:
            value = max(50, int(str(raw).strip()))
        except ValueError:
            value = _LANE_WAIT_OVERLOAD_MS
    _lane_wait_overload_cache = value
    _lane_wait_overload_cached_at = now
    return value


def record_lane_wait(wait_ms: float, *, busy: bool = False, signal: bool = True) -> bool:
    slow = wait_ms >= lane_wait_overload_threshold_ms()
    if slow and signal:
        signal_overload(3.0, source="lane")
    from pallas.core.platform.ingress.dispatch_metrics import record_lane_wait as record_lane_wait_metric

    record_lane_wait_metric(wait_ms, busy=busy)
    return slow


def record_send_queue_pressure(depth: int, max_depth: int) -> None:
    if max_depth <= 0:
        return
    if depth >= max(1, int(max_depth * 0.85)):
        signal_overload(2.0, source="send")


def reset_message_load_for_tests() -> None:
    global _OVERLOAD_UNTIL, _OVERLOAD_SOURCE, _LAST_ACTIVITY, _lane_wait_overload_cache, _lane_wait_overload_cached_at
    _OVERLOAD_UNTIL = 0.0
    global _LEARN_WINDOW
    _LEARN_WINDOW = (0.0, None)
    _OVERLOAD_SOURCE = None
    _LAST_ACTIVITY = time.monotonic()
    _lane_wait_overload_cache = None
    _lane_wait_overload_cached_at = 0.0

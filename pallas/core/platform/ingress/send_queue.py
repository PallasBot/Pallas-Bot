from __future__ import annotations

import asyncio
import contextvars
import heapq
import re
import time
from collections import deque
from collections.abc import Awaitable, Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from nonebot.log import logger

from pallas.core.foundation.config.repo_settings import repo_env_raw_value
from pallas.core.foundation.logging.bridge import format_business_event
from pallas.core.foundation.logging.throttle import log_rate_limited
from pallas.core.platform.ingress.dispatch_runtime_config import get_ingress_dispatch_runtime_config

_ORIGINAL_CALL_API = None
_PATCHED = False
_BYPASS = contextvars.ContextVar("_ingress_send_queue_bypass", default=False)
_SEND_DEADLINE: contextvars.ContextVar[float | None] = contextvars.ContextVar("send_deadline", default=None)
# Explicitly single-attempt media delivery keeps queue rate limiting but never retries.
SingleSendBefore = Callable[[], Awaitable[None]]
_SINGLE_SEND_BEFORE: contextvars.ContextVar[SingleSendBefore | None] = contextvars.ContextVar(
    "_ingress_single_send_before", default=None
)
SendQueueWaitObserver = Callable[[int], None]
_QUEUE_WAIT_OBSERVER: contextvars.ContextVar[SendQueueWaitObserver | None] = contextvars.ContextVar(
    "_ingress_send_queue_wait_observer",
    default=None,
)

_QUEUE: FairSendQueue | None = None
_WORKERS: list[asyncio.Task[None]] = []
_RETRY_TASKS: set[asyncio.Task[None]] = set()
_ACTIVE_ITEMS: set[SendQueueItem] = set()
_CAPACITY_CHANGED: asyncio.Event | None = None
_STOP_COMPLETE: asyncio.Event | None = None
_STOP_TASK: asyncio.Task[None] | None = None
_GENERATION = 0
_STOPPING = False
_STATS = {
    "removed_group_skips": 0,
    "enqueued": 0,
    "sent": 0,
    "dropped": 0,
    "expired": 0,
    "errors": 0,
    "retries": 0,
    "retry_dropped": 0,
    "risk_cooldowns": 0,
    "depth": 0,
}
_ERROR_OPERATIONS = ("message", "interaction", "other")
_ERRORS_BY_OPERATION = dict.fromkeys(_ERROR_OPERATIONS, 0)
_ERROR_DIMENSION_LIMIT = 16
_ERRORS_BY_API: dict[str, int] = {}
_ERRORS_BY_CLASS: dict[str, int] = {}
_ERRORS_BY_RETCODE: dict[str, int] = {}
_ERRORS_BY_REASON: dict[str, int] = {}
_LAST_ERROR: dict[str, Any] | None = None
_LAST_ERROR_AT = 0.0
_LAST_SEND_AT: dict[str, float] = {}
_SEND_LOCKS: dict[str, asyncio.Lock] = {}
_RISK_STREAK: dict[str, int] = {}
_RISK_COOLDOWN_UNTIL: dict[str, float] = {}
_RETRY_COUNTS: dict[str, int] = {}

_HIGH_PRIORITY_APIS = frozenset({
    "send_group_msg",
    "send_private_msg",
    "send_msg",
    "send_group_forward_msg",
    "send_private_forward_msg",
})
_DROPPABLE_APIS = frozenset({
    "set_msg_emoji_like",
    "send_like",
})
_QUEUED_APIS = _HIGH_PRIORITY_APIS | _DROPPABLE_APIS | frozenset({"group_poke"})


@dataclass(slots=True, eq=False)
class SendQueueItem:
    adapter: Any
    bot: Any
    api: str
    data: dict[str, Any]
    future: asyncio.Future[Any]
    attempt: int = 0
    generation: int = 0
    completed: bool = False
    retry_task: asyncio.Task[None] | None = None
    queue_wait_observer: SendQueueWaitObserver | None = None
    queue_call_started_at: float | None = None
    queue_wait_observed: bool = False
    repeater_key: tuple[int, int | None, int] | None = None
    single_send_before: SingleSendBefore | None = None
    expires_at: float | None = None
    expiry_timer: asyncio.TimerHandle | None = None


def send_queue_enabled() -> bool:
    return get_ingress_dispatch_runtime_config().send_queue_enabled


def send_queue_worker_count() -> int:
    return get_ingress_dispatch_runtime_config().send_queue_workers


def send_queue_max_depth() -> int:
    return get_ingress_dispatch_runtime_config().send_queue_max_depth


def send_queue_min_interval_sec() -> float:
    return get_ingress_dispatch_runtime_config().send_queue_min_interval_ms / 1000.0


def send_queue_enqueue_timeout_sec() -> float:
    return get_ingress_dispatch_runtime_config().send_queue_enqueue_timeout_sec


def send_queue_retry_max() -> int:
    raw = repo_env_raw_value("PALLAS_SEND_RETRY_MAX")
    if raw is None:
        return 2
    try:
        return max(0, min(5, int(str(raw).strip())))
    except ValueError:
        return 2


def send_queue_retry_backoff_base_sec() -> float:
    raw = repo_env_raw_value("PALLAS_SEND_RETRY_BACKOFF_BASE_SEC")
    if raw is None:
        return 1.0
    try:
        return max(0.0, float(str(raw).strip()))
    except ValueError:
        return 1.0


def send_queue_retry_risk_cooldown_sec() -> float:
    raw = repo_env_raw_value("PALLAS_SEND_RETRY_RISK_COOLDOWN_SEC")
    if raw is None:
        return 30.0
    try:
        return max(0.0, float(str(raw).strip()))
    except ValueError:
        return 30.0


def send_queue_retry_risk_latch_times() -> int:
    raw = repo_env_raw_value("PALLAS_SEND_RETRY_RISK_LATCH_TIMES")
    if raw is None:
        return 3
    try:
        return max(1, min(10, int(str(raw).strip())))
    except ValueError:
        return 3


def api_send_priority(api: str) -> int:
    if api in _HIGH_PRIORITY_APIS:
        return 0
    return 10


def send_destination(item: SendQueueItem) -> tuple[str, str]:
    group = item.data.get("group_id")
    private = item.api in {"send_private_msg", "send_private_forward_msg"} or (
        item.api == "send_msg" and item.data.get("message_type") == "private"
    )
    if group is not None and not private:
        return "group", str(group)
    return "private", str(item.data.get("user_id", ""))


def is_media_send(item: SendQueueItem) -> bool:
    if item.single_send_before is not None or item.api in {"send_group_forward_msg", "send_private_forward_msg"}:
        return True
    message = item.data.get("message")
    if isinstance(message, str):
        return "[CQ:" in message and bool(re.search(r"\[CQ:(?:image|record|video|file|forward)[,\]]", message))
    for segment in message if isinstance(message, (list, tuple)) else (message,):
        kind = segment.get("type") if isinstance(segment, dict) else getattr(segment, "type", None)
        if kind in ("image", "record", "video", "file", "forward"):
            return True
    return False


class FairSendQueue(asyncio.PriorityQueue[tuple[int, int, int, tuple[str, str], SendQueueItem]]):
    """同优先级下每个目标每轮取一条；仅保留仍在排队的目标。"""

    def __init__(self, workers: int) -> None:
        super().__init__()
        self.media_slots = max(1, workers - 1)
        self.waiting_media: deque[SendQueueItem] = deque()
        self.sequence = 0
        self.current_round: dict[int, int] = {}
        self.last_round: dict[tuple[int, tuple[str, str]], int] = {}

    def schedule(self, item: SendQueueItem) -> None:
        priority = api_send_priority(item.api)
        target = send_destination(item)
        key = priority, target
        turn = self.last_round.get(key, self.current_round.get(priority, 0)) + 1
        self.last_round[key] = turn
        self.sequence += 1
        self.put_nowait((priority, turn, self.sequence, target, item))

    async def next_item(self) -> SendQueueItem:
        priority, turn, _, target, item = await self.get()
        self.current_round[priority] = turn
        key = priority, target
        if self.last_round[key] == turn:
            del self.last_round[key]
        return item

    def discard_expired(self, item: SendQueueItem) -> None:
        if item in self.waiting_media:
            self.waiting_media.remove(item)
        else:
            entry = next((row for row in self._queue if row[-1] is item), None)
            if entry is None:
                return  # 已被 worker 取走或正在等待重试
            priority, turn, _, target, _ = entry
            self._queue.remove(entry)
            key = priority, target
            # 仅压紧同目标后续轮次，保留其余目标的先后顺序。
            self.last_round.pop(key)
            for index, (p, t, seq, dest, pending) in enumerate(self._queue):
                if (p, dest) != key:
                    continue
                if t > turn:
                    t -= 1
                    self._queue[index] = (p, t, seq, dest, pending)
                self.last_round[key] = max(t, self.last_round.get(key, 0))
            heapq.heapify(self._queue)
        self.task_done()

    def release_media(self) -> None:
        self.media_slots += 1
        if self.waiting_media:
            self.schedule(self.waiting_media.popleft())
            self.task_done()


def should_queue_api(api: str) -> bool:
    return api in _QUEUED_APIS


class SendExpiredError(Exception):
    """发送窗口已结束，未发起本次协议调用。"""


def require_send_window(expires_at: float | None) -> None:
    if expires_at is not None and time.monotonic() >= expires_at:
        _STATS["expired"] += 1
        raise SendExpiredError


@contextmanager
def send_deadline(expires_at: float | None) -> Generator[None, None, None]:
    require_send_window(expires_at)
    token = _SEND_DEADLINE.set(expires_at)
    try:
        yield
    finally:
        _SEND_DEADLINE.reset(token)


@contextmanager
def capture_send_queue_wait(observer: SendQueueWaitObserver) -> Generator[None, None, None]:
    token = _QUEUE_WAIT_OBSERVER.set(observer)
    try:
        yield
    finally:
        _QUEUE_WAIT_OBSERVER.reset(token)


@contextmanager
def single_send_attempt(before: SingleSendBefore) -> Generator[None, None, None]:
    token = _SINGLE_SEND_BEFORE.set(before)
    try:
        yield
    finally:
        _SINGLE_SEND_BEFORE.reset(token)


def is_droppable_api(api: str) -> bool:
    return api in _DROPPABLE_APIS


def send_queue_status() -> dict[str, Any]:
    depth = _STATS["depth"]
    last_error = None
    if _LAST_ERROR is not None:
        last_error = {
            **_LAST_ERROR,
            "age_sec": round(max(0.0, time.monotonic() - _LAST_ERROR_AT), 2),
        }
    return {
        "enabled": send_queue_enabled(),
        "installed": _PATCHED,
        "depth": depth,
        "max_depth": send_queue_max_depth(),
        # 目标值来自当前配置；worker 任务只在启动时创建，改配置需重启才扩缩
        "workers": send_queue_worker_count(),
        "workers_running": sum(1 for task in _WORKERS if not task.done()),
        "min_interval_ms": send_queue_min_interval_sec() * 1000.0,
        "retry_max": send_queue_retry_max(),
        "retry_backoff_base_sec": send_queue_retry_backoff_base_sec(),
        "retry_risk_cooldown_sec": send_queue_retry_risk_cooldown_sec(),
        "risk_latch_times": send_queue_retry_risk_latch_times(),
        **dict(_STATS),
        "errors_by_api": dict(_ERRORS_BY_API),
        "errors_by_class": dict(_ERRORS_BY_CLASS),
        "errors_by_operation": dict(_ERRORS_BY_OPERATION),
        "errors_by_retcode": dict(_ERRORS_BY_RETCODE),
        "errors_by_reason": dict(_ERRORS_BY_REASON),
        "last_error": last_error,
        "depth_live": depth,
    }


def reset_send_queue_for_tests() -> None:
    global _PATCHED, _ORIGINAL_CALL_API, _LAST_ERROR, _LAST_ERROR_AT
    _PATCHED = False
    _ORIGINAL_CALL_API = None
    for key in _STATS:
        _STATS[key] = 0
    for key in _ERRORS_BY_OPERATION:
        _ERRORS_BY_OPERATION[key] = 0
    _ERRORS_BY_API.clear()
    _ERRORS_BY_CLASS.clear()
    _ERRORS_BY_RETCODE.clear()
    _ERRORS_BY_REASON.clear()
    _LAST_ERROR = None
    _LAST_ERROR_AT = 0.0
    _LAST_SEND_AT.clear()
    _SEND_LOCKS.clear()
    _RISK_STREAK.clear()
    _RISK_COOLDOWN_UNTIL.clear()
    _RETRY_COUNTS.clear()


def _classify_interaction_send_error(api: str, detail: str, compact: str) -> str | None:
    if api == "set_msg_emoji_like":
        if "already set" in detail or "alreadyset" in compact or "已经设置过" in detail or "65002" in detail:
            return "already_reacted"
        if "oidb0x9082_1" in compact and any(
            marker in detail for marker in ("downstream group authentication failed", "下游群鉴权失败")
        ):
            return "interaction_auth_failed"
        if "message not found" in detail:
            return "message_not_found"
    if api == "group_poke" and (
        "process_nudge" in detail
        and "0xed3_1" in compact
        and re.search(r"\b(?:code\s*[:=]?\s*|error\s+)(?:1007|1004|1002)\b", detail)
    ):
        return "poke_rejected"
    return None


def _classify_message_send_error(api: str, retcode: Any, detail: str, compact: str) -> str | None:
    if api not in _HIGH_PRIORITY_APIS:
        return None
    if "group message delivery was not confirmed" in detail:
        return "delivery_unconfirmed"
    if (
        'message element "markdown" field "text" must not be empty' in detail
        or "face.large must be a boolean" in detail
        or "face.resultid must not be empty" in detail
        or ("qq system face id" in detail and "is absent from the current catalog" in detail)
        or 'message segment "mface" is missing required or usable fields' in detail
        or 'message element "mface" field "emojiid" must be exactly 32 hexadecimal characters' in detail
    ):
        return "invalid_message_payload"
    if (
        "removed from the group" in detail
        or "moved out of the group" in detail
        or "已被移出该群" in detail
        or (retcode == 110 and "group" in detail and "moved out" in detail)
    ):
        return "bot_not_in_group"
    empty_err = "empty err" in detail or detail.rstrip().endswith(("err=", "err:", 'err=""', "err=''"))
    if (
        api == "send_group_msg"
        and (retcode == 120 or re.search(r"\bresult\s*[:=]?\s*120\b", detail))
        and "sendgroupmessagerejected" in compact
        and empty_err
    ):
        return "message_rejected"
    if (
        (retcode == 103 or re.search(r"\bresult\s*[:=]?\s*103\b", detail))
        and any(marker in detail for marker in ("temporary session", "temp session", "临时会话"))
        and any(marker in detail for marker in ("group owner", "群主"))
        and any(marker in detail for marker in ("forbid", "not allowed", "禁止"))
    ):
        return "temporary_session_forbidden"
    if "http download failed" in detail:
        if re.search(r"http download failed:\s*(?:400|410)\b", detail):
            return "invalid_message_payload"
        return "media_download_failed"
    return None


def classify_send_queue_error(api: str, exc: Exception) -> str:
    info = getattr(exc, "info", None)
    detail = ""
    if isinstance(info, dict):
        detail = " ".join(str(info.get(key) or "") for key in ("message", "wording", "msg")).lower()
    compact = "".join(detail.split())
    retcode = info.get("retcode") if isinstance(info, dict) else None
    return (
        _classify_interaction_send_error(api, detail, compact)
        or _classify_message_send_error(api, retcode, detail, compact)
        or "other"
    )


def send_queue_error_operation(api: str) -> str:
    if api in _HIGH_PRIORITY_APIS:
        return "message"
    if api in _DROPPABLE_APIS or api == "group_poke":
        return "interaction"
    return "other"


def record_send_queue_error(api: str, exc: Exception) -> None:
    global _LAST_ERROR, _LAST_ERROR_AT
    _STATS["errors"] += 1
    error_class = type(exc).__name__
    info = getattr(exc, "info", None)
    retcode = info.get("retcode") if isinstance(info, dict) else None
    if not isinstance(retcode, int) or isinstance(retcode, bool):
        retcode = None
    reason = classify_send_queue_error(api, exc)

    def increment(counter: dict[str, int], key: str) -> None:
        if key not in counter and len(counter) >= _ERROR_DIMENSION_LIMIT - 1:
            key = "other"
        counter[key] = counter.get(key, 0) + 1

    increment(_ERRORS_BY_API, str(api))
    increment(_ERRORS_BY_CLASS, error_class)
    operation = send_queue_error_operation(api)
    _ERRORS_BY_OPERATION[operation] += 1
    if retcode is not None:
        increment(_ERRORS_BY_RETCODE, str(retcode))
    increment(_ERRORS_BY_REASON, reason)
    _LAST_ERROR = {
        "api": str(api),
        "error_class": error_class,
        "retcode": retcode,
        "reason": reason,
    }
    _LAST_ERROR_AT = time.monotonic()


def is_ambiguous_send_timeout(exc: Exception) -> bool:
    """请求已写入 socket 但回执超时：消息可能已投递，重试会重复发送。"""
    return "timeout" in str(exc or "").lower()


def is_retryable_send_error(api: str, exc: Exception) -> bool:
    from nonebot.adapters.onebot.v11 import ActionFailed

    if isinstance(exc, ActionFailed):
        reason = classify_send_queue_error(api, exc)
        return reason == "media_download_failed"
    from nonebot.adapters.onebot.v11 import NetworkError

    if not isinstance(exc, NetworkError):
        return False
    # WebSocket 超时说明请求已发送但回执丢失，消息可能已投递，重试会导致重复音频/消息
    return not is_ambiguous_send_timeout(exc)


def is_risk_limited_send_error(api: str, exc: Exception) -> bool:
    from nonebot.adapters.onebot.v11 import ActionFailed

    if not isinstance(exc, ActionFailed):
        return False
    info = getattr(exc, "info", None)
    if not isinstance(info, dict):
        return False
    retcode = info.get("retcode")
    if retcode == 1201:
        return True
    detail = " ".join(str(info.get(key) or "") for key in ("message", "wording", "msg")).lower()
    return any(word in detail for word in ("too frequently", "过于频繁", "频率过高", "message too often"))


def send_error_retry_delay_sec(api: str, exc: Exception, attempt: int) -> float:
    base = send_queue_retry_backoff_base_sec()
    if is_risk_limited_send_error(api, exc):
        return send_queue_retry_risk_cooldown_sec()
    return base * (2 ** max(0, attempt - 1))


def is_send_bot_in_risk_cooldown(bot_self_id: str) -> float:
    until = _RISK_COOLDOWN_UNTIL.get(bot_self_id, 0.0)
    return max(0.0, until - time.monotonic())


def note_send_risk_failure(bot_self_id: str) -> None:
    streak = _RISK_STREAK.get(bot_self_id, 0) + 1
    latch_times = send_queue_retry_risk_latch_times()
    if streak >= latch_times:
        _RISK_STREAK[bot_self_id] = 0
        _RISK_COOLDOWN_UNTIL[bot_self_id] = time.monotonic() + send_queue_retry_risk_cooldown_sec()
        _STATS["risk_cooldowns"] += 1
        log_rate_limited(
            logger,
            "warning",
            f"send_queue.risk_cooldown.{bot_self_id}",
            "Send queue risk cooldown armed for bot [{}] after [{}] consecutive rate-limit failures",
            bot_self_id,
            latch_times,
        )
    else:
        _RISK_STREAK[bot_self_id] = streak


def send_account_lock(bot_self_id: str) -> asyncio.Lock:
    lock = _SEND_LOCKS.get(bot_self_id)
    if lock is None:
        lock = _SEND_LOCKS[bot_self_id] = asyncio.Lock()
    return lock


async def _rate_limit_wait(bot_self_id: str) -> None:
    interval = send_queue_min_interval_sec()
    if interval <= 0:
        return
    # 每账号串行化等待与时间戳更新，跨账号仍并行；网络调用不持锁
    async with send_account_lock(bot_self_id):
        delay = interval - (time.monotonic() - _LAST_SEND_AT.get(bot_self_id, 0.0))
        if delay > 0:
            await asyncio.sleep(delay)
        _LAST_SEND_AT[bot_self_id] = time.monotonic()


def _finish_queue_item(item: SendQueueItem, *, result: Any = None, error: BaseException | None = None) -> None:
    if item.completed:
        return
    item.completed = True
    cancel_expiry(item)
    if item not in _ACTIVE_ITEMS:
        return
    _ACTIVE_ITEMS.remove(item)
    _STATS["depth"] = max(0, _STATS["depth"] - 1)
    if _CAPACITY_CHANGED is not None:
        _CAPACITY_CHANGED.set()
    if not item.future.done():
        if error is not None:
            item.future.set_exception(error)
        else:
            item.future.set_result(result)


async def _requeue_item_with_delay(item: SendQueueItem, delay: float) -> None:
    try:
        await asyncio.sleep(delay)
    except asyncio.CancelledError:
        _finish_queue_item(item, error=RuntimeError("send_queue stopped during retry"))
        raise
    finally:
        if item.retry_task is asyncio.current_task():
            item.retry_task = None
    queue = _QUEUE
    if queue is None or _STOPPING or item.generation != _GENERATION:
        _finish_queue_item(item, error=RuntimeError("send_queue stopped during retry"))
        return
    if item.completed or item.future.cancelled():
        _finish_queue_item(item)
        return
    queue.schedule(item)


def expire_before_send(item: SendQueueItem, delay: float = 0.0) -> bool:
    if item.completed:
        return True
    if item.expires_at is None or time.monotonic() + delay < item.expires_at:
        return False
    _STATS["expired"] += 1
    _finish_queue_item(item, error=SendExpiredError())
    return True


def cancel_expiry(item: SendQueueItem) -> None:
    if item.expiry_timer is not None:
        item.expiry_timer.cancel()
        item.expiry_timer = None


def arm_expiry(item: SendQueueItem) -> None:
    if item.expires_at is None or item.completed:
        return
    remaining = item.expires_at - time.monotonic()
    if remaining > 0:
        item.expiry_timer = asyncio.get_running_loop().call_later(remaining, arm_expiry, item)
        return
    queue = _QUEUE
    if queue is not None:
        queue.discard_expired(item)
    if item.retry_task is not None:
        item.retry_task.cancel()
    expire_before_send(item)


def _schedule_queue_retry(item: SendQueueItem, delay: float) -> None:
    task = asyncio.create_task(_requeue_item_with_delay(item, delay), name="ingress_send_queue_retry")
    item.retry_task = task
    _RETRY_TASKS.add(task)
    task.add_done_callback(_RETRY_TASKS.discard)


def _cancel_item_retry_if_cancelled(item: SendQueueItem) -> None:
    if item.future.cancelled() and item.retry_task is not None:
        item.retry_task.cancel()


async def _execute_queue_item(item: SendQueueItem) -> None:
    global _ORIGINAL_CALL_API
    if item.completed:
        return
    if item.future.cancelled():
        _finish_queue_item(item)
        return
    if not item.queue_wait_observed:
        item.queue_wait_observed = True
        if item.queue_wait_observer is not None and item.queue_call_started_at is not None:
            try:
                wait_ms = max(0, int((time.monotonic() - item.queue_call_started_at) * 1000))
                item.queue_wait_observer(wait_ms)
            except Exception:
                pass
    if item.generation != _GENERATION or _STOPPING:
        _finish_queue_item(item, error=RuntimeError("send_queue stopped before send"))
        return
    if _ORIGINAL_CALL_API is None:
        _finish_queue_item(item, error=RuntimeError("send_queue original _call_api missing"))
        return
    bot_self_id = str(getattr(item.bot, "self_id", ""))
    destination, target = send_destination(item)
    group_send = destination == "group" and target.isdecimal() and bot_self_id.isdecimal()
    cooldown_left = is_send_bot_in_risk_cooldown(bot_self_id)
    if expire_before_send(item, max(0.0, cooldown_left)):
        return
    if cooldown_left > 0:
        _schedule_queue_retry(item, cooldown_left)
        return
    token = _BYPASS.set(True)
    try:
        await _rate_limit_wait(bot_self_id)
        if item.future.cancelled() or item.completed:
            _finish_queue_item(item)
            return
        if expire_before_send(item):
            return
        if group_send:
            from pallas.core.platform.multi_bot.group_online_cache import group_bot_removed

            if group_bot_removed(int(target), int(bot_self_id)):
                from nonebot.adapters.onebot.v11 import ActionFailed

                _STATS["removed_group_skips"] += 1
                _finish_queue_item(item, error=ActionFailed(retcode=110, message="Bot removed from the group"))
                return
        # 单次投递的持久化声明和协议调用构成不可中断的发送段。
        cancel_expiry(item)
        if item.single_send_before is not None:
            await item.single_send_before()
            if item.future.cancelled() or item.completed:
                _finish_queue_item(item)
                return
        if item.repeater_key:
            from .repeater_timeline import step

            step(item.repeater_key, "throttle")
        try:
            result = await _ORIGINAL_CALL_API(item.adapter, item.bot, item.api, **item.data)
        finally:
            if item.repeater_key:
                step(item.repeater_key, "protocol")
        if item.completed:
            return
        _STATS["sent"] += 1
        _finish_queue_item(item, result=result)
    except Exception as exc:
        if item.completed:
            return
        record_send_queue_error(item.api, exc)
        if group_send and classify_send_queue_error(item.api, exc) == "bot_not_in_group":
            from pallas.core.platform.multi_bot.group_online_cache import mark_group_bot_removed

            mark_group_bot_removed(int(target), int(bot_self_id))
        retryable = is_retryable_send_error(item.api, exc) or is_risk_limited_send_error(item.api, exc)
        if (
            retryable
            and item.single_send_before is None
            and item.attempt < send_queue_retry_max()
            and not item.future.done()
            and item.generation == _GENERATION
            and not _STOPPING
        ):
            item.attempt += 1
            delay = send_error_retry_delay_sec(item.api, exc, item.attempt)
            if is_risk_limited_send_error(item.api, exc):
                note_send_risk_failure(bot_self_id)
            if expire_before_send(item, delay):
                return
            _STATS["retries"] += 1
            arm_expiry(item)
            log_rate_limited(
                logger,
                "warning",
                f"send_queue.retry.{item.api}",
                format_business_event(
                    "发送队列",
                    "重试",
                    bot=bot_self_id,
                    api=item.api,
                    attempt=item.attempt,
                    delay_sec=round(delay, 2),
                    error=exc,
                ),
            )
            _schedule_queue_retry(item, delay)
            return
        if is_risk_limited_send_error(item.api, exc):
            note_send_risk_failure(bot_self_id)
        ambiguous = is_ambiguous_send_timeout(exc)
        log_rate_limited(
            logger,
            "warning",
            f"send_queue.error.{item.api}",
            format_business_event(
                "发送队列",
                "可能已投递" if ambiguous else "失败",
                bot=bot_self_id,
                api=item.api,
                error=type(exc).__name__ if item.single_send_before is not None else exc,
            ),
        )
        _finish_queue_item(item, error=exc)
    except asyncio.CancelledError:
        _finish_queue_item(item, error=RuntimeError("send_queue stopped during send"))
        raise
    finally:
        _BYPASS.reset(token)


async def _send_queue_worker(_worker_id: int) -> None:
    queue = _QUEUE
    if queue is None:
        return
    while True:
        item = await queue.next_item()
        media = is_media_send(item)
        if media and not queue.media_slots:
            if item.completed:
                queue.task_done()
                continue
            # 保留原任务计数，媒体槽释放后再入队，不占用文本发送 worker。
            queue.waiting_media.append(item)
            continue
        if media:
            queue.media_slots -= 1
        try:
            await _execute_queue_item(item)
        finally:
            if media:
                queue.release_media()
            queue.task_done()


async def enqueue_call_api(adapter: Any, bot: Any, api: str, **data: Any) -> Any:
    from .repeater_timeline import send_key

    expires_at = _SEND_DEADLINE.get()
    require_send_window(expires_at)
    queue_wait_observer = _QUEUE_WAIT_OBSERVER.get()
    queue_call_started_at = time.monotonic() if queue_wait_observer is not None else None
    queue = _QUEUE
    changed = _CAPACITY_CHANGED
    generation = _GENERATION
    if queue is None or changed is None or _STOPPING:
        raise RuntimeError("send_queue not started")

    max_depth = send_queue_max_depth()
    depth = _STATS["depth"]
    if is_droppable_api(api) and depth >= max(1, max_depth // 2):
        _STATS["dropped"] += 1
        log_rate_limited(
            logger,
            "warning",
            "send_queue.drop.half",
            "Send queue dropped [{}] (depth [{}] >= [{}]/2), message not sent",
            api,
            depth,
            max_depth,
        )
        return None

    if api not in _HIGH_PRIORITY_APIS and depth >= max_depth:
        _STATS["dropped"] += 1
        log_rate_limited(
            logger,
            "warning",
            "send_queue.drop.full",
            "Send queue full, dropped [{}] (depth [{}] >= [{}]), message not sent",
            api,
            depth,
            max_depth,
        )
        return None

    if api in _HIGH_PRIORITY_APIS:
        deadline = asyncio.get_running_loop().time() + send_queue_enqueue_timeout_sec()
        while _STATS["depth"] >= max_depth:
            if _QUEUE is not queue or _GENERATION != generation or _STOPPING:
                raise RuntimeError("send_queue stopped while waiting for capacity")
            changed.clear()
            remaining = deadline - asyncio.get_running_loop().time()
            if expires_at is not None:
                remaining = min(remaining, expires_at - time.monotonic())
            if remaining <= 0:
                require_send_window(expires_at)
                _STATS["dropped"] += 1
                raise TimeoutError("send_queue enqueue timed out")
            try:
                await asyncio.wait_for(changed.wait(), timeout=remaining)
            except TimeoutError as exc:
                require_send_window(expires_at)
                _STATS["dropped"] += 1
                raise TimeoutError("send_queue enqueue timed out") from exc
        if _QUEUE is not queue or _GENERATION != generation or _STOPPING:
            raise RuntimeError("send_queue stopped while waiting for capacity")

    require_send_window(expires_at)
    loop = asyncio.get_running_loop()
    future: asyncio.Future[Any] = loop.create_future()
    item = SendQueueItem(
        adapter,
        bot,
        api,
        dict(data),
        future,
        generation=generation,
        queue_wait_observer=queue_wait_observer,
        repeater_key=send_key.get() if api == "send_group_msg" else None,
        queue_call_started_at=queue_call_started_at,
        single_send_before=_SINGLE_SEND_BEFORE.get(),
        expires_at=expires_at,
    )
    future.add_done_callback(lambda _future: _cancel_item_retry_if_cancelled(item))
    _ACTIVE_ITEMS.add(item)
    _STATS["enqueued"] += 1
    _STATS["depth"] += 1
    queue.schedule(item)
    arm_expiry(item)

    from pallas.core.platform.ingress.message_load import record_send_queue_pressure

    record_send_queue_pressure(_STATS["depth"], max_depth)
    return await future


async def patched_call_api(adapter: Any, bot: Any, api: str, **data: Any) -> Any:
    if _BYPASS.get() or not send_queue_enabled() or not should_queue_api(api):
        assert _ORIGINAL_CALL_API is not None
        if should_queue_api(api):
            require_send_window(_SEND_DEADLINE.get())
        before = _SINGLE_SEND_BEFORE.get()
        if before is not None:
            await before()
        return await _ORIGINAL_CALL_API(adapter, bot, api, **data)
    return await enqueue_call_api(adapter, bot, api, **data)


async def start_send_queue_workers() -> None:
    global _QUEUE, _WORKERS, _CAPACITY_CHANGED, _STOP_COMPLETE, _GENERATION, _STOPPING
    if _QUEUE is not None:
        return
    if _STOPPING:
        raise RuntimeError("send_queue is stopping")
    _GENERATION += 1
    _STOPPING = False
    _CAPACITY_CHANGED = asyncio.Event()
    _STOP_COMPLETE = asyncio.Event()
    worker_count = send_queue_worker_count()
    _QUEUE = FairSendQueue(worker_count)
    _WORKERS = [
        asyncio.create_task(_send_queue_worker(idx), name=f"ingress_send_queue_{idx}") for idx in range(worker_count)
    ]


async def _finish_send_queue_stop(
    queue: FairSendQueue | None,
    tasks: list[asyncio.Task[None]],
    retry_tasks: list[asyncio.Task[None]],
    complete: asyncio.Event,
) -> None:
    global _STOPPING, _STOP_TASK
    try:
        for task in (*tasks, *retry_tasks):
            task.cancel()
        if tasks or retry_tasks:
            await asyncio.gather(*tasks, *retry_tasks, return_exceptions=True)
        if queue is not None:
            while queue.waiting_media:
                queue.waiting_media.popleft()
                queue.task_done()
            while True:
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                else:
                    queue.task_done()
            await queue.join()
        # 旧 workers/retries 已全部退出：账号节流锁绑定旧事件循环，重启前必须释放
        _SEND_LOCKS.clear()
    finally:
        _STOPPING = False
        complete.set()
        _STOP_TASK = None


async def stop_send_queue_workers() -> None:
    global _QUEUE, _WORKERS, _CAPACITY_CHANGED, _GENERATION, _STOPPING, _STOP_COMPLETE, _STOP_TASK
    if _STOPPING:
        if _STOP_TASK is not None:
            await asyncio.shield(_STOP_TASK)
        elif _STOP_COMPLETE is not None:
            await _STOP_COMPLETE.wait()
        return
    queue = _QUEUE
    changed = _CAPACITY_CHANGED
    tasks = list(_WORKERS)
    retry_tasks = list(_RETRY_TASKS)
    if queue is None and not tasks and not retry_tasks and not _ACTIVE_ITEMS:
        return
    _STOPPING = True
    _GENERATION += 1
    _QUEUE = None
    _WORKERS = []
    _CAPACITY_CHANGED = None
    if changed is not None:
        changed.set()
    for item in tuple(_ACTIVE_ITEMS):
        _finish_queue_item(item, error=RuntimeError("send_queue stopped"))
    complete = _STOP_COMPLETE
    if complete is None:
        complete = _STOP_COMPLETE = asyncio.Event()
    _STOP_TASK = asyncio.create_task(
        _finish_send_queue_stop(queue, tasks, retry_tasks, complete),
        name="ingress_send_queue_stop",
    )
    await asyncio.shield(_STOP_TASK)


def install_send_queue() -> None:
    global _PATCHED, _ORIGINAL_CALL_API
    if _PATCHED or not send_queue_enabled():
        return
    from nonebot.adapters.onebot.v11.adapter import Adapter

    _ORIGINAL_CALL_API = Adapter._call_api
    Adapter._call_api = patched_call_api  # type: ignore[method-assign,assignment]
    _PATCHED = True
    logger.debug(
        "Send queue initialized with [{}] workers, maximum depth [{}], and minimum interval [{}]ms.",
        send_queue_worker_count(),
        send_queue_max_depth(),
        send_queue_min_interval_sec() * 1000.0,
    )


def uninstall_send_queue() -> None:
    global _PATCHED, _ORIGINAL_CALL_API
    if not _PATCHED or _ORIGINAL_CALL_API is None:
        return
    from nonebot.adapters.onebot.v11.adapter import Adapter

    Adapter._call_api = _ORIGINAL_CALL_API  # type: ignore[method-assign,assignment]
    _PATCHED = False
    _ORIGINAL_CALL_API = None


def send_queue_installed() -> bool:
    return _PATCHED

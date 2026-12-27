"""按账号记录复读首段的顺序耗时；只在统一运行时事件循环中写入。"""

from asyncio import TimerHandle, get_running_loop
from collections import OrderedDict, defaultdict, deque
from contextvars import ContextVar
from dataclasses import dataclass, field
from math import ceil
from time import monotonic, time
from typing import Any

from pallas.core.foundation import repeater_archive

type Key = tuple[int, int | None, int]

_RECORD_TTL = 120
_PREVIEW_TEXT_LIMIT = 500
_PREVIEW_REPLY_LIMIT = 6
_preview_enabled = False


@dataclass(slots=True)
class MessagePreview:
    source: str | None
    expires_at: float
    timer: TimerHandle
    delivered: list[str | None] = field(default_factory=list)
    more: bool = False


_previews: dict[Key, MessagePreview] = {}


def _forget_preview(key: Key) -> None:
    if item := _previews.pop(key, None):
        item.timer.cancel()


def configure_message_preview(enabled: bool) -> None:
    global _preview_enabled
    _preview_enabled = enabled
    if not enabled:
        for key in tuple(_previews):
            _forget_preview(key)


def message_preview_enabled() -> bool:
    return _preview_enabled


def _capture_source(key: Key, row: "Timeline", text: str | None) -> None:
    expires_at = row.start + _RECORD_TTL
    remaining = expires_at - monotonic()
    if not _preview_enabled or remaining <= 0 or key in _previews:
        return
    timer = get_running_loop().call_later(remaining, _forget_preview, key)
    _previews[key] = MessagePreview(text, expires_at, timer)
    _enqueue_archive(key, row)


def capture_source(event: Any, text: str) -> None:
    if not _preview_enabled or (row := records.get(key := event_key(event))) is None:
        return
    _capture_source(key, row, _preview_text(text))


def capture_delivered(key: Key, text: str) -> None:
    if not _preview_enabled or (item := _previews.get(key)) is None:
        return
    if monotonic() >= item.expires_at:
        _forget_preview(key)
    elif len(item.delivered) < _PREVIEW_REPLY_LIMIT:
        item.delivered.append(_preview_text(text))
    else:
        item.more = True
    if row := records.get(key):
        _enqueue_archive(key, row)


def _preview_text(text: str) -> str | None:
    # 只保留纯文本，裁掉特别长的内容；不序列化 CQ 或媒体载荷。
    text = text.strip()
    if not text:
        return None
    return text if len(text) <= _PREVIEW_TEXT_LIMIT else text[:_PREVIEW_TEXT_LIMIT] + "…"


def snapshot_message_preview(key: Key) -> dict[str, Any] | None:
    item = _previews.get(key)
    if not _preview_enabled or item is None:
        return None
    remaining_ms = int((item.expires_at - monotonic()) * 1000)
    if remaining_ms <= 0:
        _forget_preview(key)
        return None
    from pallas.product.llm.secret_guard import redact_secrets

    def safe(text: str | None) -> str | None:
        return redact_secrets(text)[0] if text else None

    return {
        "source": safe(item.source),
        "delivered": [safe(text) for text in item.delivered],
        "more": item.more,
        "remaining_ms": remaining_ms,
    }


def snapshot_trigger_previews(keys: list[Key]) -> dict[Key, dict[str, Any]]:
    """Bounded source and confirmed reply text for already-authorized recent rows."""
    if not _preview_enabled:
        return {}
    from pallas.core.foundation.task_body_observation import body_preview_text, safe_body
    from pallas.product.llm.secret_guard import collect_secret_values

    result = {}
    secrets = None
    for key in keys:
        item = _previews.get(key)
        if item is None:
            continue
        if monotonic() >= item.expires_at:
            _forget_preview(key)
            continue
        if secrets is None:
            secrets = collect_secret_values()
        text = body_preview_text(safe_body(item.source, secrets=secrets))
        reply = None
        if (row := records.get(key)) and row.outcome == "sent":
            delivered = "\n".join(value for value in item.delivered if value)
            reply = body_preview_text(safe_body(delivered, secrets=secrets))
        if not text and not reply:
            continue
        remaining_ms = int((item.expires_at - monotonic()) * 1000)
        if remaining_ms <= 0:
            _forget_preview(key)
            continue
        result[key] = {"text": text or "", "remaining_ms": remaining_ms}
        if reply:
            result[key]["reply_text"] = reply
    return result


@dataclass(slots=True)
class Timeline:
    start: float
    last: float
    at: float
    steps: list[dict[str, Any]] = field(default_factory=list)
    outcome: str = "pending"
    learn: str | None = None
    learn_ms: float | None = None
    complete_origin: bool = True
    archive_epoch: int | None = None
    replay: list[int] | None = None
    selected: list[int] | None = None
    duplicate: bool = False
    delivery: str | None = None
    user_id: int | None = None

    def append(self, stage: str, end: float, reason: str = "") -> None:
        end = max(self.last, end)
        self.steps.append({
            "stage": stage,
            "ms": round((end - self.last) * 1000, 2),
            "end_ms": round((end - self.start) * 1000, 2),
            "reason": reason,
        })
        self.last = end


records: OrderedDict[Key, Timeline] = OrderedDict()
samples: deque[dict[str, float]] = deque(maxlen=512)
send_key: ContextVar[Key | None] = ContextVar("repeater_send_key", default=None)


def event_key(event: Any) -> Key:
    return (
        getattr(event, "group_id", 0),
        getattr(event, "message_id", None),
        getattr(event, "self_id", None) or getattr(event, "bot_id", 0),
    )


def store(key: Key, row: Timeline) -> None:
    _forget_preview(key)
    records[key] = row
    records.move_to_end(key)
    if len(records) > 4096:
        old_key, _ = records.popitem(last=False)
        _forget_preview(old_key)


def begin(event: Any) -> None:
    key = event_key(event)
    if not all(key):
        return
    now = monotonic()
    if key in records and now - records[key].start < _RECORD_TTL:
        return
    origin = getattr(event, "_repeat_received", None)
    start = origin if origin is not None else now
    from pallas.core.foundation.task_body_observation import positive_scope_id

    row = Timeline(
        start,
        start,
        time() - (now - start),
        complete_origin=origin is not None,
        archive_epoch=repeater_archive.archive_epoch(),
        user_id=positive_scope_id(getattr(event, "user_id", None)),
    )
    if origin is not None:
        if queued := getattr(event, "_repeat_queued", None):
            row.append("ingress", queued)
            row.append("scheduler", getattr(event, "_repeat_scheduled", now))
        row.append("dispatch", now)
    store(key, row)
    _enqueue_archive(key, row)


def branch(source: Key, bot_id: int) -> None:
    row = records.get(source)
    if row and bot_id != source[2] and monotonic() - row.start < _RECORD_TTL:
        key = (*source[:2], bot_id)
        branch_row = Timeline(
            row.start,
            row.last,
            row.at,
            row.steps.copy(),
            complete_origin=row.complete_origin,
            archive_epoch=row.archive_epoch,
            user_id=row.user_id,
        )
        store(key, branch_row)
        _enqueue_archive(key, branch_row)
        if _preview_enabled and (item := _previews.get(source)) is not None:
            _capture_source(key, branch_row, item.source)


def terminal(stage: str, reason: str) -> str:
    if stage == "repeater_delivery":
        return reason
    if stage == "gate" and reason != "accepted":
        return "skipped"
    if stage == "candidate" and reason != "found":
        return "miss" if reason == "none" else "skipped"
    if stage == "answer" and reason == "filtered":
        return "skipped"
    if stage == "claim" and reason not in {"repeater", "fanout"}:
        return "skipped"
    return "pending"


def step(key: Key, stage: str, reason: str = "") -> None:
    row = records.get(key)
    if not row:
        return
    now = monotonic()
    if now - row.start >= _RECORD_TTL:
        return
    if stage == "learn":
        row.learn = reason
        row.learn_ms = round((now - row.start) * 1000, 2)
        _enqueue_archive(key, row)
        return
    if row.outcome != "pending" or len(row.steps) >= 64:
        return
    if stage == "claim" and reason in {"agent", "yield_agent", "claim_duplicate"}:
        return
    if stage == "repeater_delivery" and reason == "sent":
        row.append("receipt" if row.steps and row.steps[-1]["stage"] == "protocol" else "send_total", now, reason)
    else:
        row.append(stage, now, reason)
    row.outcome = terminal(stage, reason)
    if stage == "candidate" and reason == "none" and len(row.steps) > 1:
        previous = row.steps[-2]
        if previous["stage"] == "lookup" and previous["reason"]:
            row.outcome = "skipped"
    if row.outcome != "pending":
        records.move_to_end(key)
        _enqueue_archive(key, row)
    if row.outcome == "sent" and row.complete_origin:
        values: dict[str, float] = defaultdict(float)
        for item in row.steps:
            values[item["stage"]] += item["ms"]
        values["total"] = row.steps[-1]["end_ms"]
        samples.append(dict(values))


def mark(event: Any, stage: str, reason: str = "") -> None:
    step(event_key(event), stage, reason)


def snapshot(key: Key) -> dict[str, Any] | None:
    row = records.get(key)
    if not row or monotonic() - row.start >= _RECORD_TTL:
        return None
    return {
        "group_id": key[0],
        "message_id": key[1],
        "bot_id": key[2],
        "user_id": row.user_id,
        "at": row.at,
        "outcome": row.outcome,
        "replay": row.replay,
        "selected": row.selected,
        "duplicate": row.duplicate,
        "delivery": row.delivery,
        "steps": row.steps.copy(),
        "learn": row.learn,
        "learn_ms": row.learn_ms,
        "total_ms": round((row.last - row.start) * 1000, 2),
        "complete_origin": row.complete_origin,
    }


def _enqueue_archive(key: Key, row: Timeline) -> None:
    if row.archive_epoch is None or row.archive_epoch != repeater_archive.archive_epoch():
        return
    timeline = snapshot(key)
    if timeline is None:
        return
    from .reply_coordination import decision_trace

    timeline["decision_stages"] = decision_trace(key[0], key[1]).get(key[2], {}) if key[1] else {}
    item = _previews.get(key)
    repeater_archive.enqueue(
        row.archive_epoch,
        timeline,
        item.source if item else None,
        tuple(item.delivered) if item else (),
        item.more if item else False,
    )


def archive_decision(key: Key) -> None:
    if repeater_archive.archive_epoch() is not None and (row := records.get(key)):
        _enqueue_archive(key, row)


def percentiles() -> dict[str, dict[str, float]]:
    stages: dict[str, list[float]] = defaultdict(list)
    for sample in samples:
        for stage, ms in sample.items():
            stages[stage].append(ms)
    result = {}
    for stage, values in stages.items():
        values.sort()
        n = len(values)
        result[stage] = {"count": n, **{f"p{p}": values[ceil(n * p / 100) - 1] for p in (50, 95, 99)}}
    return result

"""按账号记录复读首段的顺序耗时；只在统一运行时事件循环中写入。"""

from collections import OrderedDict, defaultdict, deque
from contextvars import ContextVar
from dataclasses import dataclass, field
from math import ceil
from time import monotonic, time
from typing import Any

type Key = tuple[int, int | None, int]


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
    records[key] = row
    records.move_to_end(key)
    if len(records) > 4096:
        records.popitem(last=False)


def begin(event: Any) -> None:
    key = event_key(event)
    if not all(key):
        return
    now = monotonic()
    if key in records and now - records[key].start < 120:
        return
    origin = getattr(event, "_repeat_received", None)
    start = origin if origin is not None else now
    row = Timeline(start, start, time() - (now - start), complete_origin=origin is not None)
    if origin is not None:
        if queued := getattr(event, "_repeat_queued", None):
            row.append("ingress", queued)
            row.append("scheduler", getattr(event, "_repeat_scheduled", now))
        row.append("dispatch", now)
    store(key, row)


def branch(source: Key, bot_id: int) -> None:
    row = records.get(source)
    if row and bot_id != source[2] and monotonic() - row.start < 120:
        store(
            (*source[:2], bot_id),
            Timeline(row.start, row.last, row.at, row.steps.copy(), complete_origin=row.complete_origin),
        )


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
    if now - row.start >= 120:
        return
    if stage == "learn":
        row.learn = reason
        row.learn_ms = round((now - row.start) * 1000, 2)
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
    if not row or monotonic() - row.start >= 120:
        return None
    return {
        "group_id": key[0],
        "message_id": key[1],
        "bot_id": key[2],
        "at": row.at,
        "outcome": row.outcome,
        "steps": row.steps.copy(),
        "learn": row.learn,
        "learn_ms": row.learn_ms,
        "total_ms": round((row.last - row.start) * 1000, 2),
        "complete_origin": row.complete_origin,
    }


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

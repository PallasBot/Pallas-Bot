"""控制台最近回合。只读遥测分片，不读取会话、记忆或调试快照。"""

from __future__ import annotations

import json
import operator
import os
import re
import stat
from collections import Counter, defaultdict
from datetime import datetime
from typing import TYPE_CHECKING, Any

from pallas.product.llm.turn_telemetry import TurnTelemetryWriter, hash_value, safe_provider_identity

if TYPE_CHECKING:
    from pathlib import Path

LAYERS = {
    "ingress": "perception",
    "speak": "perception",
    "cognition": "cognition",
    "necessity": "motivation",
    "reply_gate": "decision",
    "decision": "decision",
    "expression": "expression",
    "submit": "execution",
    "provider": "expression",
    "output": "expression",
    "delivery": "execution",
    "feedback": "feedback",
}
_CODE = re.compile(r"[a-z0-9_-]{1,64}")
_METRICS = (
    "candidate_tool_count",
    "tool_call_count",
    "failed_tool_call_count",
    "latency_ms",
    "context_assembly_ms",
    "first_reply_latency_ms",
    "delivery_latency_ms",
    "send_queue_wait_ms",
    "sent_bubble_count",
    "total_bubble_count",
    "prompt_tokens",
    "completion_tokens",
    "auto_person_facts_injected_count",
    "personal_old_topics_injected_count",
)


def read_tail(path: Path, limit: int) -> tuple[bytes, bool]:
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("Unexpected telemetry file type")
        start = max(0, info.st_size - limit)
        stream.seek(start)
        data = stream.read(limit)
        return (data.partition(b"\n")[2] if start else data), bool(start)


def recent_events(root: Path, *, turn_id: str | None = None) -> tuple[dict[str, list[dict]], bool]:
    groups = defaultdict(list)
    folder = root / "v2"
    if root.is_symlink() or folder.is_symlink():
        raise OSError("Invalid telemetry directory")
    paths = sorted(
        (p for p in folder.glob("turn_events-*-v2-*.jsonl") if stat.S_ISREG(p.lstat().st_mode)),
        key=lambda p: p.lstat().st_mtime_ns,
        reverse=True,
    )
    truncated = len(paths) > 16
    remaining = 4 * 1024 * 1024
    for path in paths[:16]:
        if not remaining:
            truncated = True
            break
        budget = min(remaining, 2 * 1024 * 1024)
        data, cut = read_tail(path, budget)
        remaining -= budget if cut else len(data)
        truncated |= cut
        target_pattern = None
        if turn_id and cut:
            target_pattern = re.compile(rb'"turn_id"\s*:\s*"' + re.escape(turn_id.encode()) + rb'"')
        for line in data.splitlines():
            if target_pattern is not None and not target_pattern.search(line) and b"\\" not in line:
                continue
            try:
                row = json.loads(line)
                if not isinstance(row, dict) or not re.fullmatch(r"[0-9a-f]{32}", row.get("turn_id", "")):
                    continue
                if row.get("stage") not in LAYERS or not _CODE.fullmatch(row.get("decision", "")):
                    continue
                if len(row["ts"]) > 40:
                    continue
                row["time"] = datetime.fromisoformat(row["ts"]).timestamp()
                groups[row["turn_id"]].append(row)
            except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
                truncated = True
    return groups, truncated


def public_event(row: dict) -> dict:
    event = {key: row[key] for key in ("ts", "stage", "decision")}
    event["layer"] = LAYERS[row["stage"]]
    target = row.get("merged_into")
    if row.get("reason") == "queue_merged" and isinstance(target, str) and re.fullmatch(r"[0-9a-f]{32}", target):
        event["merged_into"] = target
    for name in ("reason", "speak_trigger", "failure_class", "delivery_status", "output_filter_action"):
        if isinstance(row.get(name), str) and _CODE.fullmatch(row[name]):
            event[name] = row[name]
    if row["stage"] == "provider":
        for name in ("provider", "model", "requested_provider", "requested_model", "reported_model"):
            if name == "reported_model" and row["decision"] != "success":
                continue
            if identity := safe_provider_identity(row.get(name)):
                event[name] = identity
    event["metrics"] = {key: row[key] for key in _METRICS if type(row.get(key)) is int}
    necessity = row.get("necessity")
    if isinstance(necessity, dict) and type(necessity.get("score")) is int:
        event["score"] = necessity["score"]
    for key, values in (
        ("signals", row.get("signals")),
        ("factors", necessity.get("factors") if isinstance(necessity, dict) else None),
    ):
        if isinstance(values, list):
            event[key] = [v for v in values[:32] if isinstance(v, str) and _CODE.fullmatch(v)]
    return event


def turn_state(rows: list[dict]) -> str:
    for row in reversed(rows):
        if row["stage"] == "delivery":
            status = row.get("delivery_status") or row["decision"]
            if status in ("sent", "partial", "silent", "failed"):
                return status
            return "skip" if status in ("skipped", "skip") else "incomplete"
    for row in reversed(rows):
        if row["stage"] in {"feedback", "provider"}:
            continue
        if row["decision"] in {"skip", "skipped", "defer", "low_engagement", "silent", "failed"}:
            return "skip" if row["decision"] == "skipped" else row["decision"]
        break
    return "incomplete"


def matches_event(row: dict, layer: str | None, reason: str | None) -> bool:
    if layer and LAYERS[row["stage"]] != layer:
        return False
    if not reason or row.get("reason") == reason:
        return True
    return reason in public_event(row).get("factors", ())


def query_turns(
    *,
    bot_id: int | None = None,
    group_id: int | None = None,
    turn_id: str | None = None,
    state: str = "all",
    layer: str | None = None,
    reason: str | None = None,
    offset: int = 0,
    limit: int = 50,
    include_scope_metadata: bool = False,
) -> dict[str, Any]:
    writer = TurnTelemetryWriter()
    scope = {name: value for name, value in (("bot", bot_id), ("group", group_id)) if value is not None}
    groups, truncated = recent_events(writer.root, turn_id=turn_id if not scope else None)
    if scope and groups:
        key, cut = read_tail(writer.root / "hmac.key", 32)
        if cut or len(key) != 32:
            raise OSError("Invalid telemetry key")
        scope = {name: hash_value(value, key=key) for name, value in scope.items()}
    items = []
    counts = Counter()
    for uid, rows in groups.items():
        if turn_id and uid != turn_id:
            continue
        if (layer or reason) and not any(matches_event(row, layer, reason) for row in rows):
            continue
        hashes = [row["scope_hashes"] for row in rows if isinstance(row.get("scope_hashes"), dict)]
        if any({h[k] for h in hashes if isinstance(h.get(k), str)} != {v} for k, v in scope.items()):
            continue
        rows.sort(key=operator.itemgetter("time"))
        status = turn_state(rows)
        counts[status] += 1
        if state != "all" and status != state:
            continue
        last = public_event(rows[-1])
        item = {
            "turn_id": uid,
            "state": status,
            "started_at": rows[0]["ts"],
            "updated_at": last["ts"],
            "last_event": last,
            "event_count": len(rows),
        }
        if turn_id:
            item["events"] = [public_event(row) for row in rows]
        items.append((rows[-1]["time"], item))
    items.sort(key=operator.itemgetter(0), reverse=True)
    page = [item for _, item in items[offset : offset + limit]]
    if include_scope_metadata and page:
        from pallas.core.foundation.task_body_observation import read_turn_scopes

        try:
            key, cut = read_tail(writer.root / "hmac.key", 32)
        except OSError:
            key, cut = b"", True
        if not cut and len(key) == 32:
            metadata = read_turn_scopes([item["turn_id"] for item in page])
            for item in page:
                uid = item["turn_id"]
                if not (ids := metadata.get(uid)):
                    continue
                hashes = [row["scope_hashes"] for row in groups[uid] if isinstance(row.get("scope_hashes"), dict)]
                # Validate all three identities (including the absence of a group for private chat).
                if all(
                    {h[field.removesuffix("_id")] for h in hashes if isinstance(h.get(field.removesuffix("_id")), str)}
                    == {hash_value(value, key=key)}
                    for field, value in ids.items()
                ):
                    item.update(ids)
    return {
        "items": page,
        "counts": dict(counts),
        "total": len(items),
        "offset": offset,
        "count": len(page),
        "truncated": truncated,
    }

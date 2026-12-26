"""按群汇总复读轨迹和历史门槛样本，不保存消息正文。"""

import asyncio
from collections import Counter, deque
from time import time
from typing import Any

from pallas.core.foundation import repeater_archive

from . import repeater_timeline as timeline
from .repeater_thresholds import base_thresholds, threshold_flags

speech: deque[tuple[float, int]] = deque(maxlen=5000)


def record_speech(group_id: int) -> None:
    speech.append((time(), group_id))


def record_delivery(key: tuple, mode: str) -> None:
    row = timeline.records.get(key)
    if row:
        row.delivery = mode


def record_sample(event: Any, counts: list[int]) -> None:
    row = timeline.records.get(timeline.event_key(event))
    if row:
        row.replay = counts


def record_selection(event: Any, selected: list[int], duplicate: bool) -> None:
    row = timeline.records.get(timeline.event_key(event))
    if row:
        row.selected = selected
        row.duplicate = duplicate


def rejection(row: dict) -> str:
    for step in reversed(row["steps"]):
        stage, reason = step["stage"], step.get("reason")
        if reason and stage in {"select", "gate", "lookup", "db_find", "claim", "repeater_delivery"}:
            if reason not in {"found", "accepted", "fanout", "repeater"}:
                return "db_miss" if stage == "db_find" and reason == "none" else reason
    return row["outcome"]


def summarize(rows: list[dict]) -> dict[str, Any]:
    unique = {(row["message_id"], row["bot_id"]): row for row in rows}
    messages = {row["message_id"] for row in unique.values()}
    sent = [row for row in unique.values() if row["outcome"] == "sent"]
    modes = Counter(row.get("delivery") for row in sent)
    reasons = Counter(rejection(row) for row in unique.values() if row["outcome"] not in {"sent", "pending"})
    samples = [row["replay"] for row in unique.values() if row.get("replay")]
    selected = [row for row in sent if row.get("selected") and row.get("delivery") in {"local", "cross"}]
    lookups = [s["reason"] for row in unique.values() for s in row["steps"] if s["stage"] == "db_find"]
    return {
        "messages": len(messages),
        "branches": len(unique),
        "answered": len({row["message_id"] for row in sent}),
        "sent": len(sent),
        "answers": modes["local"] + modes["cross"],
        "cross": modes["cross"],
        "repeat": modes["repeat"],
        "unclassified": modes[None],
        "learned": sum(row.get("learn") == "enqueued" for row in unique.values()),
        "reasons": dict(reasons.most_common()),
        "lookups": len(lookups),
        "hits": lookups.count("found"),
        "sample_count": len(samples),
        "selected_count": len(selected),
        "retained": [sum(row["selected"][i] for row in selected) for i in range(4)],
        "duplicates": [sum(row["selected"][i] for row in selected if row.get("duplicate")) for i in range(4)],
        "references": [sum(row["selected"][i] for row in selected if row["delivery"] == "cross") for i in range(4)],
        "replay": [sum(sample[i] for sample in samples) for i in range(4)],
        "since": min((row["at"] for row in unique.values()), default=None),
    }


def replay_messages(rows: list, extract=None) -> dict:
    """时间正序先判定再学习，避免未来消息影响当前门槛。"""
    seen = set()
    pairs = Counter()
    best = Counter()
    passed = [0] * 4
    previous = None
    messages = repeats = hits = 0
    for row in rows:
        if row.message_id is not None:
            if row.message_id in seen:
                continue
            seen.add(row.message_id)
        if getattr(row, "suppressed_by_rage", False):
            previous = None
            continue
        plain = getattr(row, "plain_text", "").strip()
        tags = extract(plain, topK=2) if extract and plain else []
        key = row.keywords or " ".join(tags) or plain or row.raw_message
        if not key:
            previous = None
            continue
        messages += 1
        count = best[key]
        hits += int(count > 0)
        for i, flag in enumerate(threshold_flags(count, base_thresholds(len(tags) == 2))):
            passed[i] += flag
        if previous:
            old_key, old_text = previous
            if old_text == row.raw_message:
                repeats += 1
            elif old_key != key and "[CQ:reply," not in row.raw_message:
                pair = old_key, key
                pairs[pair] += 1
                best[old_key] = max(best[old_key], pairs[pair])
        previous = key, row.raw_message
    return {"messages": messages, "hits": hits, "repeats": repeats, "replay": passed, "limited": len(rows) == 256}


async def group_report(group_id: int, *, replay: bool = False) -> dict[str, Any]:
    epoch = repeater_archive.archive_epoch()
    rows = await asyncio.to_thread(repeater_archive.group_timelines, group_id)
    if epoch != repeater_archive.archive_epoch():
        rows = []
    archived = len(rows)
    for key in timeline.records:
        if key[0] == group_id and (item := timeline.snapshot(key)):
            rows.append(item)
    result = summarize(rows)
    cutoff = time() - 86400
    result.update(archived=archived, proactive=sum(group_id == gid and at >= cutoff for at, gid in speech))
    if replay:
        from packages.repeater.model import keyword_engine
        from pallas.core.foundation.db import make_message_repository

        messages = await make_message_repository().find_recent_distinct_in_group(
            group_id, since_time=int(cutoff), limit=256
        )
        result["offline"] = await asyncio.to_thread(replay_messages, messages, keyword_engine().extract_tags)
    return result

"""Recent group messages eligible for native quote replies."""

from __future__ import annotations

import random
import threading
import time
from collections import OrderedDict, defaultdict, deque

from pallas.product.llm.current_turn_decision import ReplyTargetCandidate

_MAX_CANDIDATES_PER_GROUP = 6
_RECENT_REPLY_TARGETS: dict[int, deque[ReplyTargetCandidate]] = defaultdict(
    lambda: deque(maxlen=_MAX_CANDIDATES_PER_GROUP)
)

_QUOTE_LOCK = threading.Lock()
_LAST_QUOTE_AT: dict[int, float] = {}


_RECALLED: OrderedDict[tuple[int, int], None] = OrderedDict()


def message_recalled(group_id: int | None, message_id: int | None) -> bool:
    return (group_id, message_id) in _RECALLED


def recall_group_message(group_id: int, message_id: int) -> None:
    if not group_id or not message_id:
        return
    _RECALLED[group_id, message_id] = None
    if len(_RECALLED) > 8192:
        _RECALLED.popitem(last=False)
    entries = _RECENT_REPLY_TARGETS.get(group_id)
    if entries:
        for item in tuple(entries):
            if item.message_id == message_id:
                entries.remove(item)


def record_reply_target_candidate(
    *,
    group_id: int,
    message_id: int,
    sender_id: int,
    text: str,
) -> None:
    clean = str(text or "").strip()[:160]
    if isinstance(message_id, bool) or not clean:
        return
    try:
        resolved_message_id = int(message_id)
    except (TypeError, ValueError, OverflowError):
        return
    if int(group_id) <= 0 or resolved_message_id == 0 or message_recalled(int(group_id), resolved_message_id):
        return
    candidate = ReplyTargetCandidate(
        message_id=resolved_message_id,
        sender_id=int(sender_id) if sender_id is not None else 0,
        text=clean,
    )
    entries = _RECENT_REPLY_TARGETS[int(group_id)]
    if any(item.message_id == candidate.message_id for item in entries):
        return
    entries.append(candidate)


def list_reply_target_candidates(
    *,
    group_id: int,
    current_message_id: int | None = None,
) -> list[ReplyTargetCandidate]:
    """按登记顺序列候选；指定当前消息时只返回到该项为止。"""
    entries = _RECENT_REPLY_TARGETS.get(int(group_id), ())
    if current_message_id is None:
        candidates = entries
        current_id = 0
    else:
        if isinstance(current_message_id, bool):
            return []
        try:
            current_id = int(current_message_id)
        except (TypeError, ValueError, OverflowError):
            return []
        if current_id == 0:
            return []
        ordered_entries = list(entries)
        for index, item in enumerate(ordered_entries):
            if item.message_id == current_id:
                candidates = ordered_entries[: index + 1]
                break
        else:
            return []
    return [item.model_copy(update={"is_current": item.message_id == current_id}) for item in candidates]


def clear_reply_target_candidates() -> None:
    _RECENT_REPLY_TARGETS.clear()
    _RECALLED.clear()


def quote_probability(task: dict, group_id: int, message_id: int, *, enhance_overlap: bool) -> float:
    from pallas.product.llm.group_activity import reply_distance

    distance, interrupted = reply_distance(group_id, message_id, task.get("user_id"))
    if distance >= 4 or task.get("queued_reply"):
        return 0.8
    if enhance_overlap and task.get("has_multi_party_overlap"):
        return 0.7
    if enhance_overlap and interrupted:
        return 0.4
    if task.get("speak_trigger") == "ambient" or distance:
        return 0.2
    if task.get("speak_trigger") == "followup" or task.get("recent_dialogue"):
        return 0.05
    return 0.12


def quote_decision(task: dict, group_id: int, message_id: int, cfg) -> str:
    if message_recalled(group_id, message_id):
        return "quote_recalled"
    if cfg.llm_reply_quote_frequency == "never":
        return "quote_disabled"
    with _QUOTE_LOCK:
        last = _LAST_QUOTE_AT.get(group_id)
        if last is not None and time.monotonic() - last < cfg.llm_reply_quote_cooldown_sec:
            return "quote_cooldown"
    chance = quote_probability(task, group_id, message_id, enhance_overlap=cfg.llm_reply_quote_overlap_enabled)
    if cfg.llm_reply_quote_frequency == "often":
        chance = min(0.95, chance * 2)
    return "quote_selected" if random.random() < chance else "quote_skipped"


def note_quote_emitted(group_id: int | None, *, now: float | None = None) -> None:
    """Record that a native quote was delivered for cooldown purposes."""
    if group_id is None or int(group_id) <= 0:
        return
    with _QUOTE_LOCK:
        _LAST_QUOTE_AT[int(group_id)] = now if now is not None else time.monotonic()

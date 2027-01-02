"""LLM @对话会话状态：冷却/后台期消息合并 + 同会话单 worker 门闩。"""

from __future__ import annotations

import time
from dataclasses import dataclass, replace
from typing import Any

from pallas.core.shared.reply_command_rule import extract_reply_id_from_raw_message
from pallas.product.llm.config import LlmConfig, get_llm_config
from pallas.product.llm.vision_content import extract_vision_message_payload

# 单会话积压上限与条目 TTL：防止长时间无人取走导致内存与合并文本无界增长
_MAX_PENDING_PER_KEY = 8
_PENDING_TTL_SEC = 600.0

_QUEUE: dict[str, list[PendingChat]] = {}
_IN_FLIGHT: set[str] = set()


@dataclass(frozen=True)
class ChatQueueMergeResult:
    text: str
    merged: bool


@dataclass(frozen=True)
class PendingChat:
    text: str
    message_id: int
    created_at: float
    is_to_me: bool = False
    speak_trigger: str = ""
    followup_token: str = ""
    event: Any = None
    turn_id: str = ""
    bot_id: int | None = None
    group_id: int | None = None
    msg: str = ""
    fragments: int = 1

    def __iter__(self):
        yield self.text
        yield self.message_id
        yield self.created_at


DIRECT_TRIGGERS = {"to_me", "alias", "mention", "followup", "vision"}


def reply_target(event: Any) -> int | None:
    target = getattr(getattr(event, "reply", None), "message_id", None)
    return int(target) if target else extract_reply_id_from_raw_message(str(getattr(event, "raw_message", "")))


def combine_fragments(first: PendingChat, extra: PendingChat) -> PendingChat | None:
    if first.fragments >= _MAX_PENDING_PER_KEY or reply_target(first.event) != reply_target(extra.event):
        return None
    promote = extra.is_to_me or (extra.speak_trigger == "mention" and first.speak_trigger != "mention")
    primary = extra if promote and not first.is_to_me else first
    return replace(
        primary,
        text="\n".join(filter(None, (first.text, extra.text))),
        msg="\n".join(filter(None, (first.msg, extra.msg))),
        fragments=first.fragments + 1,
        created_at=first.created_at,
        followup_token=extra.followup_token or first.followup_token,
    )


def wait_seconds(entry: PendingChat, cfg: LlmConfig) -> float:
    seconds = cfg.llm_chat_debounce_sec
    if entry.is_to_me or entry.speak_trigger == "mention":
        return min(seconds, 2.0)
    if seconds and not entry.text and extract_vision_message_payload(entry.msg).has_image:
        return cfg.llm_chat_image_wait_sec
    return seconds


def append_queued_fragment(key: str, extra: PendingChat, cfg: LlmConfig) -> bool:
    entries = _fresh_entries(key)
    if not entries or entries[-1].speak_trigger not in DIRECT_TRIGGERS:
        return False
    tail = entries[-1]
    if not tail.msg or time.monotonic() - tail.created_at >= wait_seconds(tail, cfg):
        return False
    merged = combine_fragments(tail, extra)
    if merged is None:
        return False
    entries[-1] = merged
    record_queue_exit(extra if merged.turn_id == tail.turn_id else tail, "queue_merged", merged.turn_id)
    return True


def chat_queue_key(bot_id: int, group_id: int | None, user_id: int) -> str:
    gid = int(group_id) if group_id is not None else 0
    return f"{int(bot_id)}:{gid}:{int(user_id)}"


def begin_chat_turn(bot_id: int, group_id: int | None, user_id: int) -> bool:
    key = chat_queue_key(bot_id, group_id, user_id)
    if key in _IN_FLIGHT:
        return False
    _IN_FLIGHT.add(key)
    return True


def finish_chat_turn(bot_id: int, group_id: int | None, user_id: int) -> None:
    _IN_FLIGHT.discard(chat_queue_key(bot_id, group_id, user_id))


def should_merge_chat(text: str, *, is_to_me: bool, speak_trigger: str) -> bool:
    if is_to_me or str(speak_trigger or "").strip() in DIRECT_TRIGGERS:
        return False
    from pallas.product.llm.reply_necessity import has_reply_obligation
    from pallas.product.llm.tools.select import infer_tool_domains

    return not (has_reply_obligation(text) or infer_tool_domains(text))


def record_queue_exit(entry: PendingChat, reason: str, merged_into: str = "") -> None:
    if not entry.turn_id or entry.turn_id == merged_into:
        return
    from pallas.product.llm.turn_telemetry import record_turn_event

    record_turn_event(
        turn_id=entry.turn_id,
        stage="reply_gate",
        decision="skip",
        reason=reason,
        speak_trigger=entry.speak_trigger,
        merged_into=merged_into,
        scope={"bot": entry.bot_id, "group": entry.group_id},
    )


def _fresh_entries(key: str) -> list[PendingChat]:
    now = time.monotonic()
    entries: list[PendingChat] = []
    for raw_entry in _QUEUE.get(key, []):
        entry = raw_entry if isinstance(raw_entry, PendingChat) else PendingChat(*raw_entry)
        if now - entry.created_at <= _PENDING_TTL_SEC:
            entries.append(entry)
        else:
            record_queue_exit(entry, "queue_expired")
    if entries:
        _QUEUE[key] = entries
    else:
        _QUEUE.pop(key, None)
    return entries


def cancel_pending_chats(key: str) -> None:
    for entry in _QUEUE.pop(key, []):
        record_queue_exit(entry, "stop_request")


def has_pending_chat(bot_id: int, group_id: int | None, user_id: int) -> bool:
    return bool(_fresh_entries(chat_queue_key(bot_id, group_id, user_id)))


def pending_chats_can_merge(bot_id: int, group_id: int | None, user_id: int) -> bool:
    entries = _fresh_entries(chat_queue_key(bot_id, group_id, user_id))
    return bool(entries) and all(
        should_merge_chat(entry.text, is_to_me=entry.is_to_me, speak_trigger=entry.speak_trigger) for entry in entries
    )


def stash_pending_chat(
    bot_id: int,
    group_id: int | None,
    user_id: int,
    text: str,
    *,
    message_id: int = 0,
    is_to_me: bool = False,
    speak_trigger: str = "",
    followup_token: str = "",
    event: Any = None,
    turn_id: str = "",
    msg: str = "",
) -> None:
    value = str(text or "").strip()
    if not value and not msg:
        return
    key = chat_queue_key(bot_id, group_id, user_id)
    entries = _fresh_entries(key)
    entries.append(
        PendingChat(
            text=value,
            msg=msg,
            message_id=int(message_id or 0),
            created_at=time.monotonic(),
            is_to_me=bool(is_to_me),
            speak_trigger=str(speak_trigger or "").strip(),
            followup_token=str(followup_token or "").strip(),
            event=event,
            turn_id=turn_id,
            bot_id=bot_id,
            group_id=group_id,
        )
    )
    while len(entries) > _MAX_PENDING_PER_KEY:
        record_queue_exit(entries.pop(0), "queue_overflow")
    _QUEUE[key] = entries


def take_pending_chat_one(bot_id: int, group_id: int | None, user_id: int) -> tuple[str, int]:
    entry = take_pending_chat_one_entry(bot_id, group_id, user_id)
    return (entry.text, entry.message_id) if entry is not None else ("", 0)


def take_pending_chat_one_entry(bot_id: int, group_id: int | None, user_id: int) -> PendingChat | None:
    entries = _fresh_entries(chat_queue_key(bot_id, group_id, user_id))
    if not entries:
        return None
    entry = entries.pop(0)
    if entries:
        _QUEUE[chat_queue_key(bot_id, group_id, user_id)] = entries
    else:
        _QUEUE.pop(chat_queue_key(bot_id, group_id, user_id), None)
    return entry


def stash_chat_during_cooldown(
    bot_id: int,
    group_id: int | None,
    user_id: int,
    text: str,
    *,
    cfg: LlmConfig | None = None,
    message_id: int = 0,
) -> None:
    c = cfg or get_llm_config()
    if not c.llm_chat_queue_merge:
        return
    stash_pending_chat(bot_id, group_id, user_id, text, message_id=message_id)


def merge_queued_chat(
    bot_id: int,
    group_id: int | None,
    user_id: int,
    current_text: str,
    *,
    turn_id: str,
    cfg: LlmConfig | None = None,
) -> ChatQueueMergeResult:
    c = cfg or get_llm_config()
    current = (current_text or "").strip()
    if not c.llm_chat_queue_merge:
        return ChatQueueMergeResult(text=current, merged=False)
    key = chat_queue_key(bot_id, group_id, user_id)
    entries = _fresh_entries(key)
    _QUEUE.pop(key, None)
    for entry in entries:
        record_queue_exit(entry, "queue_merged", turn_id)
    queued = "\n".join(entry.text for entry in entries)
    if not queued:
        return ChatQueueMergeResult(text=current, merged=False)
    if queued == current:
        return ChatQueueMergeResult(text=current, merged=True)
    return ChatQueueMergeResult(text=f"{queued}\n{current}", merged=True)


def clear_chat_queue_for_tests() -> None:
    from pallas.product.llm.chat_debounce import clear_windows_for_tests

    clear_windows_for_tests()
    _QUEUE.clear()
    _IN_FLIGHT.clear()


def queue_size_for_tests() -> int:
    return len(_QUEUE)

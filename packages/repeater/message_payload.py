from __future__ import annotations

import re

from nonebot.adapters.onebot.v11 import Message

from pallas.product.message_scrub import is_message_scrub_blocked_sync


def replay_blocked(message: str | Message, bot_id: int, group_id: int) -> bool:
    raw = str(message)
    plain = Message(raw).extract_plain_text() if "[CQ:" in raw or "&" in raw else raw
    return is_message_scrub_blocked_sync(plain_text=plain, raw_message=raw, bot_id=bot_id, group_id=group_id)


def parse_replayable_message(raw_message: str) -> Message | None:
    message = Message(raw_message)
    for segment in message:
        if segment.type == "markdown":
            content = segment.data.get("content")
            if content is None or not str(content).strip():
                return None
        if segment.type in {"mface", "image"}:
            raw_emoji_id = segment.data.get("emoji_id")
            emoji_id = "" if raw_emoji_id is None else str(raw_emoji_id).strip()
            if segment.type == "mface" or emoji_id:
                if not re.fullmatch(r"[0-9a-fA-F]{32}", emoji_id):
                    return None
    return message

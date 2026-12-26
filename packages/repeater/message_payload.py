from __future__ import annotations

import re
import time

from nonebot.adapters.onebot.v11 import Message

from pallas.product.message_scrub import is_message_scrub_blocked_sync

_invalid_media: dict[tuple[int, int], float] = {}


def media_key(bot_id: int, message: Message | str) -> tuple[int, int] | None:
    if isinstance(message, str):
        return None
    # 多图无法判断是哪一张失效，只隔离相同的素材组合。
    media = tuple(str(segment) for segment in message if segment.type in {"image", "mface"})
    return (bot_id, hash(media)) if media else None


def quarantine_media(bot_id: int, message: Message | str, *, now: float | None = None) -> None:
    if key := media_key(bot_id, message):
        if key not in _invalid_media and len(_invalid_media) >= 2048:
            _invalid_media.pop(next(iter(_invalid_media)))
        _invalid_media[key] = (time.monotonic() if now is None else now) + 3600


def media_unavailable(bot_id: int, message: Message | str, *, now: float | None = None) -> bool:
    if not _invalid_media or not (key := media_key(bot_id, message)):
        return False
    if _invalid_media.get(key, 0) > (time.monotonic() if now is None else now):
        return True
    _invalid_media.pop(key, None)
    return False


def replay_blocked(message: str | Message, bot_id: int, group_id: int) -> bool:
    raw = str(message)
    plain = Message(raw).extract_plain_text() if "[CQ:" in raw or "&" in raw else raw
    return is_message_scrub_blocked_sync(plain_text=plain, raw_message=raw, bot_id=bot_id, group_id=group_id)


def parse_replayable_message(raw_message: str) -> Message | None:
    message = Message(raw_message)
    for segment in message:
        if segment.type == "face":
            data = segment.data
            if not str(data.get("id", "")).strip():
                return None
            if not str(data.get("resultId", "")).strip():
                data.pop("resultId", None)
            if "large" in data:
                large = str(data["large"]).lower()
                if large not in {"true", "false", "1", "0"}:
                    return None
                data["large"] = large in {"true", "1"}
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

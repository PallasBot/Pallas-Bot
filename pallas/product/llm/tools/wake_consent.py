"""群内单次唤醒仅授权原消息明确指定的时间和内容。"""

import re
from typing import Any

type WakeRequest = tuple[str, dict[str, str | int]]


def parse_wake_request(text: str) -> WakeRequest | None:
    text = text.strip()
    wait = re.fullmatch(r"(?:请)?([1-9][0-9]{0,5})\s*(秒|分钟|小时)后提醒我[：:\s]*(.{1,200})", text)
    if wait:
        amount, unit, body = wait.groups()
        seconds = int(amount) * {"秒": 1, "分钟": 60, "小时": 3600}[unit]
        if seconds <= 604800 and body.strip("：: "):
            return "task.wait", {"seconds": seconds, "text": body.strip()}
    schedule = re.fullmatch(r"定时提醒\s+([1-9][0-9]{9})\s+(.{1,200})", text)
    if schedule:
        return "task.schedule", {"run_at": int(schedule[1]), "text": schedule[2].strip()}
    return None


def wake_request(event: Any, group_id: int | None, user_id: int | None) -> WakeRequest | None:
    if not group_id or getattr(event, "group_id", None) != group_id or getattr(event, "user_id", None) != user_id:
        return None
    plaintext = getattr(event, "get_plaintext", None)
    return parse_wake_request(plaintext()) if callable(plaintext) else None

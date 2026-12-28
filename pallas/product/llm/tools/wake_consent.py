"""群内单次唤醒仅授权原消息明确指定的时间和内容。"""

import json
import re
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from pallas.product.llm.orchestration.task_store import sensitive_reminder

type WakeRequest = tuple[str, dict[str, str | int]]
BEIJING = ZoneInfo("Asia/Shanghai")
NUMBERS = {word: n for n, word in enumerate("零一二三四五六七八九")}
NUMBERS["两"] = 2
NUMBER = r"(?:[0-9]{1,6}|[一二三四五六七八九]?十[一二三四五六七八九]?|[零一二两三四五六七八九])"
CLOCK = re.compile(
    rf"(?P<day>今天|明天|后天|今|明)?\s*(?P<period>凌晨|早上?|上午|中午|下午|晚上?)?\s*"
    rf"(?P<hour>{NUMBER})(?:[：:](?P<minute>[0-9]{{2}})|点(?P<part>半|{NUMBER}分?)?)"
)


def number(text: str) -> int:
    if text.isdecimal():
        return int(text)
    if "十" in text:
        tens, units = text.split("十")
        return NUMBERS.get(tens, 1) * 10 + NUMBERS.get(units, 0)
    return NUMBERS[text]


def clock_timestamp(text: str, now: datetime) -> int | None:
    match = CLOCK.fullmatch(text)
    if not match:
        return None
    day, period, hour_text, minute_text, part = match.groups()
    hour = number(hour_text)
    minute = 30 if part == "半" else number((minute_text or part or "0").removesuffix("分"))
    if hour > 23 or minute > 59:
        return None
    if period in {"下午", "晚", "晚上"}:
        if not 1 <= hour <= 11 and not 13 <= hour <= 23:
            return None
        hour += 12 if hour < 12 else 0
    elif period == "中午":
        if hour not in (11, 12, 13, 1):
            return None
        hour = 13 if hour == 1 else hour
    elif period:
        if hour >= 12:
            return None
    elif 1 <= hour <= 11 and not (len(hour_text) == 2 and minute_text):
        return None
    days = {"明": 1, "明天": 1, "后天": 2}.get(day, 0)
    due = now.replace(hour=hour, minute=minute, second=0, microsecond=0) + timedelta(days=days)
    return int(due.timestamp()) if due > now else None


def parse_wake_request(text: str, *, now: datetime | None = None) -> WakeRequest | None:
    text = re.sub(r"^(?:牛牛[，,、\s]*)?(?:请|麻烦你?)?\s*", "", text.strip())
    now = now.astimezone(BEIJING) if now else datetime.now(BEIJING)
    schedule = re.fullmatch(r"定时提醒\s+([1-9][0-9]{9})\s+(.{1,200})", text)
    if schedule:
        stamp = int(schedule[1])
        if now.timestamp() < stamp <= now.timestamp() + 604800 and not sensitive_reminder(schedule[2]):
            return "task.schedule", {"run_at": stamp, "text": schedule[2].strip()}
        return None
    match = re.fullmatch(r"(.{1,32}?)\s*(?:提醒我|叫我|喊我)[：:，,\s]*(.{1,200})", text)
    if not match or text.endswith(("?", "？", "吗", "么")):
        return None
    when, body = match.groups()
    if not body.strip("：:，,。！! ") or body.strip("。！! ") in {"一下", "下", "一声", "吧", "哦", "啊"}:
        return None
    if sensitive_reminder(body):
        return None
    if when in {"半小时后", "半个小时后"}:
        return "task.wait", {"seconds": 1800, "text": body}
    wait = re.fullmatch(rf"({NUMBER})\s*(秒|分钟|小时|个小时|天)后", when)
    if wait:
        seconds = number(wait[1]) * {"秒": 1, "分钟": 60, "小时": 3600, "个小时": 3600, "天": 86400}[wait[2]]
        if 1 <= seconds <= 604800:
            return "task.wait", {"seconds": seconds, "text": body}
        return None
    if stamp := clock_timestamp(when, now):
        return "task.schedule", {"run_at": stamp, "text": body}
    return None


def wake_request(event: Any, group_id: int | None, user_id: int | None) -> WakeRequest | None:
    if not group_id or getattr(event, "group_id", None) != group_id or getattr(event, "user_id", None) != user_id:
        return None
    plaintext = getattr(event, "get_plaintext", None)
    return parse_wake_request(plaintext()) if callable(plaintext) else None


def direct_wake_message(consent: Any, schemas: list[str]) -> dict[str, Any] | None:
    from pallas.product.llm.tools.registry import from_provider_tool_name

    if len(schemas) != 1 or not isinstance(consent, dict):
        return None
    name = from_provider_tool_name(schemas[0])
    if name not in {"task.wait", "task.schedule"} or set(consent) != {name}:
        return None
    args = consent[name]
    if not isinstance(args, dict) or not isinstance(args.get("text"), str) or sensitive_reminder(args["text"]):
        return None
    function = {"name": schemas[0], "arguments": json.dumps(consent[name], ensure_ascii=False)}
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [{"id": "wake", "type": "function", "function": function}],
    }


def wake_receipt(result: dict[str, Any]) -> str:
    row = result.get("result")
    if not result.get("ok") or not isinstance(row, dict) or row.get("status") != "pending":
        return "未能设置提醒，请检查时间是否在未来七天内，或稍后再试。"
    due = datetime.fromtimestamp(row["run_at"], BEIJING)
    return f"记好了，北京时间 {due:%m月%d日 %H:%M:%S} 提醒你：{row['payload']['text']}"

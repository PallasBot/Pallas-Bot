"""闲聊身份问句识别：避免「你是谁」误触干员查询工具。"""

from __future__ import annotations

import re

_CQ_CODE_RE = re.compile(r"\[CQ:[^\]]+\]", re.IGNORECASE)
_MENTION_RE = re.compile(r"@\S+")
_BOT_CALL_PREFIX_RE = re.compile(r"^(?:(?:[^\s，,。！？!?]{0,6})?牛牛|帕拉斯)[，,、\s]*")

_SELF_IDENTITY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^你是?谁[吗嘛呀呐呢]?$"),
    re.compile(r"^我(?:又)?是谁[吗嘛呀呐呢]?$"),
    re.compile(r"^你知道你是?谁[吗嘛呀呐呢]?$"),
    re.compile(r"^你知道我(?:又)?是谁[吗嘛呀呐呢]?$"),
)


def normalize_identity_user_text(user_text: str) -> str:
    text = _CQ_CODE_RE.sub("", user_text or "")
    text = _MENTION_RE.sub("", text)
    return re.sub(r"\s+", "", text).strip("，,。！？!? ")


def strip_bot_call_prefix(text: str) -> str:
    stripped = _BOT_CALL_PREFIX_RE.sub("", text or "", count=1).strip("，,。！？!? ")
    return stripped or (text or "")


def is_self_identity_question(user_text: str) -> bool:
    text = normalize_identity_user_text(user_text)
    if not text:
        return False
    candidates = {text, strip_bot_call_prefix(text)}
    return any(
        pattern.fullmatch(candidate) for candidate in candidates if candidate for pattern in _SELF_IDENTITY_PATTERNS
    )

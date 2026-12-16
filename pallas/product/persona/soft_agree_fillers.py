"""万能软答应 / 空填充：用于去重与空回复兜底。"""

from __future__ import annotations

# 开头：短期去重提示用（长短按匹配优先）
SOFT_AGREE_OPENERS: tuple[str, ...] = (
    "行行行",
    "好好好",
    "还行吧",
    "行啊",
    "行吧",
    "行，",
    "行。",
)

# 硬触发空输出时用；须不在 FILLER_ONLY_REPLIES，避免过滤后再被填回同一垫词
LLM_CHAT_EMPTY_FALLBACK_TEXT = "咋了"


def match_soft_agree_opener(text: str) -> str:
    plain = str(text or "").strip()
    if not plain:
        return ""
    for opener in SOFT_AGREE_OPENERS:
        if plain.startswith(opener):
            return opener
    return ""

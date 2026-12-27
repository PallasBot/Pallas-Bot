"""只用比较键去重，发送保留首条原文。"""

from collections.abc import Iterable


def reply_key(text: str) -> str:
    text = text.strip()
    if "[CQ:" in text:
        return text
    if text.endswith("。"):
        text = text.rstrip("。").rstrip() or text
    if "  " in text or "\t" in text or "　" in text:
        text = " ".join(text.split())
    return text


def distinct_replies(texts: Iterable[str]) -> list[str]:
    unique = {}
    for raw in texts:
        text = raw.strip()
        if text:
            unique.setdefault(reply_key(text), text)
    return list(unique.values())

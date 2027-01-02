"""发送前轻量后处理：可选错别字与末尾句号处理。"""

from __future__ import annotations

import random
import re
from itertools import accumulate

_SHORT_REPLY_SPLIT_PUNCTUATION = frozenset("。！？!?")

# 常见近音/形近替换，刻意保守，避免引入额外依赖
_TYPO_MAP: dict[str, tuple[str, ...]] = {
    "的": ("得", "地"),
    "了": ("啦", "嘞"),
    "是": ("事", "似"),
    "在": ("再",),
    "有": ("又",),
    "和": ("合", "河"),
    "就": ("旧",),
    "都": ("兜",),
    "会": ("回",),
    "还": ("孩",),
    "吧": ("罢",),
    "吗": ("嘛",),
    "呢": ("呐",),
}


def allows_casual_period_removal(task: dict) -> bool:
    from pallas.product.llm.scene_style import scene_seriousness

    scene = task.get("scene") or task.get("behavior_scene")
    return (
        task.get("reply_total_length_band") not in {"task", "complete"}
        and not task.get("needs_grounding")
        and task.get("seriousness", "casual") == "casual"
        and task.get("reply_target") not in {"answer", "fact", "silent"}
        and (not scene or scene_seriousness(scene) == "casual")
    )


def trim_terminal_period(text: str, *, trim_rate: float = 0.9, rng_seed: int | None = None) -> str:
    """Occasionally omit only the terminal period on a short casual statement."""
    plain = str(text or "").strip()
    if (
        len(plain) > 28
        or not re.fullmatch(r"[\u4e00-\u9fffA-Za-z0-9]+(?:[，,、 ]+[\u4e00-\u9fffA-Za-z0-9]+)*。", plain)
        or re.match(r"(?:[0-9]+|[一二三四五六七八九十]+|[A-Za-z])、", plain)
    ):
        return plain
    rate = max(0.0, min(1.0, float(trim_rate)))
    if rate <= 0 or random.Random(rng_seed).random() >= rate:
        return plain
    return plain[:-1]


def apply_chinese_typo(text: str, *, error_rate: float = 0.01, rng_seed: int | None = None) -> str:
    plain = str(text or "")
    if not plain:
        return plain
    rate = max(0.0, min(1.0, float(error_rate)))
    if rate <= 0:
        return plain
    rng = random.Random(rng_seed)
    chars = list(plain)
    for idx, ch in enumerate(chars):
        alts = _TYPO_MAP.get(ch)
        if not alts:
            continue
        if rng.random() < rate:
            chars[idx] = rng.choice(alts)
    return "".join(chars)


def _is_cjk_side_char(char: str) -> bool:
    """CJK 字、CJK 标点与全角标点，作为「空格两侧都是中文才可切」的判定字符。"""
    code = ord(char)
    return 0x3400 <= code <= 0x4DBF or 0x4E00 <= code <= 0x9FFF or 0x3000 <= code <= 0x303F or 0xFF00 <= code <= 0xFFEF


def protected_positions(text: str) -> set[int]:
    """返回不能在其前断开的字符位置，允许在左引号或左括号之前断开。"""
    pairs = {"“": "”", "‘": "’", "「": "」", "『": "』", "(": ")", "（": "）", "[": "]", '"': '"', "'": "'"}
    starts: dict[str, list[int]] = {}
    boundaries = [0] * (len(text) + 1)
    for index, char in enumerate(text):
        if (
            char == "'"
            and index
            and text[index - 1].isalnum()
            and text[index + 1 : index + 2].isalnum()
            and text[index - 1 : index + 2].isascii()
        ):
            continue
        if starts.get(char):
            start = starts[char].pop()
            boundaries[start + 1] += 1
            boundaries[index + 1] -= 1
        elif char in pairs:
            starts.setdefault(pairs[char], []).append(index)
    return {index for index, depth in enumerate(accumulate(boundaries)) if depth}


def _split_line_at_cjk_spaces(line: str) -> list[str]:
    """把一行按「中文侧字符↔中文侧字符」之间的空格拆成候选气泡，保护英文/数字邻接排版空格。"""
    parts: list[str] = []
    start = 0
    index = 0
    length = len(line)
    protected = protected_positions(line)
    while index < length:
        if line[index] not in " \t\u3000":
            index += 1
            continue
        end = index + 1
        while end < length and line[end] in " \t\u3000":
            end += 1
        if (
            index not in protected
            and index > 0
            and end < length
            and _is_cjk_side_char(line[index - 1])
            and _is_cjk_side_char(line[end])
        ):
            parts.append(line[start:index])
            start = end
        index = end
    parts.append(line[start:])
    return [part for part in parts if part.strip()]


def has_cjk_space_separator(text: str) -> bool:
    """文本是否含「中文↔中文」空格分隔（LLM 常用的多气泡写法）。"""
    return any(len(_split_line_at_cjk_spaces(line)) > 1 for line in str(text or "").splitlines())


def _split_line_at_sentence_endings(text: str) -> list[str]:
    segments: list[str] = []
    start = 0
    protected = protected_positions(text)
    for index, char in enumerate(text):
        if index in protected or char not in _SHORT_REPLY_SPLIT_PUNCTUATION:
            continue
        segment = text[start : index + 1].strip()
        if segment:
            segments.append(segment)
        start = index + 1
        if len(segments) == 2:
            break
    tail = text[start:].strip()
    if tail:
        segments.append(tail)
    return segments


_LONG_BUBBLE_HAN_CHARS = 15
_MIN_COMMA_TAIL_CHARS = 4


def _count_han_chars(text: str) -> int:
    return sum(1 for ch in text if "\u3400" <= ch <= "\u4dbf" or "\u4e00" <= ch <= "\u9fff")


def _split_long_comma_segments(segment: str) -> list[str]:
    """把超过长度阈值且含中文逗号的段在逗号处压短；切出碎段则保持整段。"""
    segments = [segment]
    while True:
        for index, current in enumerate(segments):
            if _count_han_chars(current) <= _LONG_BUBBLE_HAN_CHARS or "，" not in current:
                continue
            protected = protected_positions(current)
            split_at = next(
                (i for i in reversed(range(len(current))) if current[i] == "，" and i not in protected), None
            )
            if split_at is None:
                continue
            left, right = current[:split_at], current[split_at + 1 :].strip()
            if _count_han_chars(left) < _MIN_COMMA_TAIL_CHARS or _count_han_chars(right) < _MIN_COMMA_TAIL_CHARS:
                continue
            segments[index : index + 1] = [left.strip(), right]
            break
        else:
            break
    return segments


def normalize_single_bubble_text(text: str) -> str:
    """单气泡规范化：保留换行结构，仅丢弃空行与首尾空白，不做任何拆分。"""
    lines = [line.strip() for line in str(text or "").splitlines() if line.strip()]
    return "\n".join(lines)


def split_short_reply_segments(
    text: str,
    *,
    split_by_punctuation: bool = True,
    max_segments: int = 3,
) -> list[str]:
    plain = str(text or "").strip()
    if not plain:
        return []
    segments: list[str] = []
    for line in re.split(r"[ \t]*\r?\n[ \t]*", plain):
        line = line.strip()
        if not line:
            continue
        for chunk in _split_line_at_cjk_spaces(line):
            if split_by_punctuation:
                for part in _split_line_at_sentence_endings(chunk):
                    segments.extend(_split_long_comma_segments(part))
            else:
                segments.append(chunk)
    if len(segments) <= 1:
        return [plain]
    if len(segments) > max_segments:
        return [*segments[: max_segments - 1], "\n".join(segments[max_segments - 1 :])]
    return segments


def apply_reply_postprocess(
    text: str,
    *,
    enabled: bool = False,
    typo_enabled: bool = False,
    typo_rate: float = 0.01,
    trim_terminal_period_enabled: bool = True,
    trim_terminal_period_rate: float = 0.9,
    rng_seed: int | None = None,
) -> str:
    plain = str(text or "").strip()
    if not plain:
        return ""
    processed = plain
    if trim_terminal_period_enabled:
        processed = trim_terminal_period(
            processed,
            trim_rate=trim_terminal_period_rate,
            rng_seed=rng_seed,
        )
    if not enabled:
        return processed
    if typo_enabled:
        processed = apply_chinese_typo(processed, error_rate=typo_rate, rng_seed=rng_seed)
    return processed

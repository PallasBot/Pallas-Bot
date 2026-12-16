"""工具口语打分：hints / 名称 / 描述子串匹配。"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pallas.product.llm.tools.registry import LlmToolSpec

_TOKEN_RUN_RE = re.compile(r"[\u3400-\u9fff]+|[a-z0-9_.-]{2,}")
_DISCOVERY_STOP_BIGRAMS = frozenset({
    "一个",
    "一下",
    "什么",
    "信息",
    "内容",
    "功能",
    "可以",
    "哪些",
    "告诉",
    "回复",
    "处理",
    "工具",
    "当前",
    "怎么",
    "搜索",
    "操作",
    "方法",
    "查询",
    "查找",
    "消息",
    "用户",
    "生成",
    "相关",
    "群内",
    "群聊",
    "聊天",
    "列表",
    "帮助",
    "想要",
    "问题",
    "需要",
})


def _discovery_tokens(text: str) -> frozenset[str]:
    """把口语查询切成中文二元组和英文词，供工具发现做关键词重叠。"""
    out: set[str] = set()
    for run in _TOKEN_RUN_RE.findall((text or "").lower()):
        if run[0].isascii():
            out.add(run)
            continue
        for index in range(len(run) - 1):
            bigram = run[index : index + 2]
            if bigram not in _DISCOVERY_STOP_BIGRAMS:
                out.add(bigram)
    return frozenset(out)


def discovery_token_score(
    query: str,
    *,
    name: str,
    description: str,
    hints: frozenset[str] | set[str],
) -> int:
    """长口语查询与工具文本的关键词重叠分；命中多个词才计入，避免单字误触。"""
    query_tokens = _discovery_tokens(query)
    if not query_tokens:
        return 0
    haystack = " ".join([str(name or ""), str(description or ""), *(str(item) for item in hints)])
    overlap = query_tokens.intersection(_discovery_tokens(haystack))
    if len(overlap) < 2:
        return 0
    return min(len(overlap), 4) * 2


# 达到该分才把工具域并入 selective 推断（避免单字误触）
DEFAULT_MIN_SCORE = 6

# 口语与 hint 共用的祈使词干（跨插件通用，不写死模板名）
_IMPERATIVE_STEMS: tuple[str, ...] = (
    "做个",
    "来个",
    "放首",
    "来首",
    "画个",
    "画张",
    "来张",
    "来杯",
    "整首",
)


def _text_match_variants(text: str) -> tuple[str, ...]:
    normalized = (text or "").strip().lower()
    compact = "".join(normalized.split())
    without_quantifier = compact.replace("一", "")
    return tuple(dict.fromkeys(item for item in (normalized, compact, without_quantifier) if item))


def _has_variant_match(query_variants: tuple[str, ...], hint_variants: tuple[str, ...]) -> bool:
    return any(query == hint or hint in query for query in query_variants for hint in hint_variants)


def _imperative_stem_bonus(query: str, hints: frozenset[str] | set[str] | list[str]) -> int:
    """query 与任一 hint 共享祈使词干时加分；优先点名语境，降低「做个饭」误触。"""
    query_variants = _text_match_variants(query)
    if not query_variants:
        return 0
    hint_variants = _text_match_variants(" ".join(str(h) for h in hints if str(h).strip()))
    if not hint_variants:
        return 0
    addressed = any("牛牛" in item for item in query_variants)
    for stem in _IMPERATIVE_STEMS:
        if any(stem in item for item in query_variants) and any(stem in item for item in hint_variants):
            if addressed:
                return 6
            if any(tag in item for item in query_variants for tag in ("表情", "meme", "歌", "曲", "图", "酒", "杯")):
                return 6
            return 0
    return 0


def score_tool_text(
    query: str,
    *,
    name: str,
    description: str,
    hints: frozenset[str] | set[str],
) -> int:
    query_variants = _text_match_variants(query)
    if not query_variants:
        return 0
    score = 0
    hay_name = name.lower()
    hay_desc = (description or "").lower()
    if any(item in hay_name for item in query_variants):
        score += 8
    if any(item in hay_desc for item in query_variants):
        score += 4
    for hint in hints:
        hint_variants = _text_match_variants(str(hint or ""))
        if not hint_variants:
            continue
        if _has_variant_match(query_variants, hint_variants):
            score += 6
        elif any(query in hint and len(query) >= 2 for query in query_variants for hint in hint_variants):
            score += 4
        elif any(
            part and len(part) >= 2 and part in hint
            for query in query_variants
            for part in query.split()
            for hint in hint_variants
        ):
            score += 2
    score += _imperative_stem_bonus(query, hints)
    return score


def domains_from_tool_scores(
    user_text: str,
    *,
    min_score: int = DEFAULT_MIN_SCORE,
) -> frozenset[str]:
    """对已注册工具打分，高分工具的域并入 selective。"""
    text = (user_text or "").strip().lower()
    if not text:
        return frozenset()
    from pallas.product.llm.tools.overrides import effective_tool_hints
    from pallas.product.llm.tools.registry import list_registered_tools
    from pallas.product.llm.tools.select import selective_domains

    domains: set[str] = set()
    for spec in list_registered_tools():
        hints = effective_tool_hints(spec)
        if not hints and not spec.description:
            continue
        score = score_tool_text(
            text,
            name=spec.name,
            description=spec.description,
            hints=hints,
        )
        if score < min_score:
            continue
        domains.update(selective_domains(frozenset(str(d).strip() for d in spec.domains if str(d).strip())))
    return frozenset(domains)


def score_registered_tools(user_text: str) -> list[tuple[int, LlmToolSpec]]:
    from pallas.product.llm.tools.overrides import effective_tool_hints
    from pallas.product.llm.tools.registry import list_registered_tools

    text = (user_text or "").strip().lower()
    scored: list[tuple[int, LlmToolSpec]] = []
    if not text:
        return scored
    for spec in list_registered_tools():
        hints = effective_tool_hints(spec)
        score = score_tool_text(
            text,
            name=spec.name,
            description=spec.description,
            hints=hints,
        )
        if score > 0:
            scored.append((score, spec))
    scored.sort(key=lambda item: (-item[0], item[1].name))
    return scored

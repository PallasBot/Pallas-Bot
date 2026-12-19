"""长尾工具发现：deferred 工具可经 tools.find 激活后注入后续轮次。"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from pallas.product.llm.tools.contracts import ToolCapability
from pallas.product.llm.tools.registry import LlmToolSource, LlmToolSpec, register_tool
from pallas.product.llm.tools.score import DEFAULT_MIN_SCORE

if TYPE_CHECKING:
    from pallas.product.llm.tools.context import ToolInvokeContext

TOOLS_FIND_NAME = "tools.find"


def discovery_candidates(context: ToolInvokeContext | None) -> tuple[LlmToolSpec, ...]:
    from pallas.product.llm.tools.registry import list_registered_tools, tool_can_activate

    return tuple(
        spec for spec in list_registered_tools() if spec.name != TOOLS_FIND_NAME and tool_can_activate(spec, context)
    )


def discovery_match(spec: LlmToolSpec, score: int) -> dict[str, Any]:
    from pallas.product.llm.tools.overrides import effective_tool_visibility

    return {
        "name": spec.name,
        "description": spec.description,
        "score": score,
        "domains": sorted(spec.domains),
        "visibility": effective_tool_visibility(spec),
    }


def search_deferred_tools(query: str, *, limit: int = 8) -> list[dict[str, Any]]:
    return search_tools(query, limit=limit, visibility="deferred")


def search_tools(
    query: str,
    *,
    limit: int = 8,
    visibility: str | None = "deferred",
    context: ToolInvokeContext | None = None,
) -> list[dict[str, Any]]:
    """按口语打分检索工具；visibility=None 时含 visible+deferred。"""
    from pallas.product.llm.tools.overrides import effective_tool_hints, effective_tool_visibility
    from pallas.product.llm.tools.score import discovery_token_score, score_tool_text

    want = (visibility or "").strip().lower() or None
    scored: list[tuple[int, LlmToolSpec]] = []
    for spec in discovery_candidates(context):
        vis = effective_tool_visibility(spec)
        if want == "deferred" and vis != "deferred":
            continue
        if want == "visible" and vis != "visible":
            continue
        hints = effective_tool_hints(spec)
        score = score_tool_text(query, name=spec.name, description=spec.description, hints=hints) + (
            discovery_token_score(query, name=spec.name, description=spec.description, hints=hints)
        )
        if score <= 0:
            continue
        scored.append((score, spec))
    scored.sort(key=lambda item: (-item[0], item[1].name))
    return [discovery_match(spec, score) for score, spec in scored[: max(1, limit)]]


async def semantic_matches(query: str, limit: int, context: ToolInvokeContext | None) -> list[dict[str, Any]]:
    from pallas.product.llm.config import get_llm_config
    from pallas.product.llm.tools.semantic_recall import select_semantic_recall_hits

    cfg = get_llm_config()
    if not cfg.llm_tools_soft_recall_enabled:
        return []
    hits = await asyncio.to_thread(
        select_semantic_recall_hits,
        query,
        eligible_specs=discovery_candidates(context),
        cfg=cfg,
        max_candidates=min(limit, cfg.llm_tools_soft_recall_max_candidates, 3),
        min_score=54 if len(query) >= 5 else 55,
        discovery=True,
    )
    return [discovery_match(hit.spec, hit.score) for hit in hits]


def register_discovery_tools() -> None:
    async def find_handler(args: dict, ctx: ToolInvokeContext | None) -> dict:
        query = str(args.get("query") or args.get("need") or "").strip()
        if not query:
            return {"ok": False, "error": "missing_query"}
        try:
            limit = int(args.get("limit") or 8)
        except (TypeError, ValueError):
            limit = 8
        scope = str(args.get("scope") or "deferred").strip().lower()
        matches = []
        if scope not in {"all", "any", "*"}:
            matches = search_tools(query, limit=limit, visibility="deferred", context=ctx)
        if not matches or matches[0]["score"] < DEFAULT_MIN_SCORE:
            matches = search_tools(query, limit=limit, visibility=None, context=ctx)
        source = "keyword"
        if not matches or matches[0]["score"] < DEFAULT_MIN_SCORE:
            if related := await semantic_matches(query, limit, ctx):
                matches = related
                source = "semantic"
        if not matches:
            source = "none"
            hint = "没有匹配工具；不要反复换关键词搜索，直接按现有能力回答或如实说明做不到。"
        elif source == "semantic":
            hint = "仅语义相近，请按用户原话核对工具用途和参数；不匹配就不要调用。"
        else:
            hint = "下一轮可直接调用 activate 中的工具名。"
        return {
            "matches": matches,
            "activate": [item["name"] for item in matches],
            "match_source": source,
            "hint": hint,
        }

    register_tool(
        LlmToolSpec(
            name=TOOLS_FIND_NAME,
            description=(
                "搜索可用动作工具。用户要求实际执行或发送音频、图片等，当前没有对应工具时先搜索，"
                "不要用文字模拟执行。闲聊、回忆、否定无需搜索。query 用动作关键词和同义词，省略人名、作品名等参数。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "需求关键词或简短描述",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "最多返回条数，默认 8",
                    },
                    "scope": {
                        "type": "string",
                        "description": "deferred（默认）或 all（全量工具）",
                    },
                },
                "required": ["query"],
            },
            domains=frozenset({"tools", "meta"}),
            handler=find_handler,
            source=LlmToolSource.BUILTIN,
            capabilities=frozenset({ToolCapability.READ_ONLY.value}),
            hints=frozenset({"找工具", "搜工具", "有什么工具", "能调什么"}),
            visibility="visible",
        )
    )

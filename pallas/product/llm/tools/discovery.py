"""长尾工具发现：deferred 工具可经 tools.find 激活后注入后续轮次。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pallas.product.llm.tools.contracts import ToolCapability
from pallas.product.llm.tools.registry import LlmToolSource, LlmToolSpec, register_tool

if TYPE_CHECKING:
    from pallas.product.llm.tools.context import ToolInvokeContext

TOOLS_FIND_NAME = "tools.find"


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
    from pallas.product.llm.tools.registry import list_registered_tools, tool_can_activate
    from pallas.product.llm.tools.score import discovery_token_score, score_tool_text

    want = (visibility or "").strip().lower() or None
    scored: list[tuple[int, LlmToolSpec]] = []
    for spec in list_registered_tools():
        if spec.name == TOOLS_FIND_NAME or not tool_can_activate(spec, context):
            continue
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
    out: list[dict[str, Any]] = []
    for score, spec in scored[: max(1, limit)]:
        out.append({
            "name": spec.name,
            "description": spec.description,
            "score": score,
            "domains": sorted(spec.domains),
            "visibility": effective_tool_visibility(spec),
        })
    return out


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
        if scope in {"all", "any", "*"}:
            matches = search_tools(query, limit=limit, visibility=None, context=ctx)
        else:
            matches = search_tools(query, limit=limit, visibility="deferred", context=ctx)
            if not matches:
                matches = search_tools(query, limit=limit, visibility=None, context=ctx)
        if matches:
            hint = "下一轮可直接调用 activate 中的工具名。"
        else:
            hint = "没有匹配工具；不要反复换关键词搜索，直接按现有能力回答或如实说明做不到。"
        return {
            "matches": matches,
            "activate": [item["name"] for item in matches],
            "hint": hint,
        }

    register_tool(
        LlmToolSpec(
            name=TOOLS_FIND_NAME,
            description=(
                "搜索可用动作工具。用户想找冷门玩法、或已知域工具不够用时调用；"
                "query 写需求关键词（如 点赞、基建）。默认先搜延迟工具，无结果再搜全量。"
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

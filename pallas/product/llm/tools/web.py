"""受控网络工具。"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import TYPE_CHECKING, Any

from pallas.core.foundation.logging.throttle import log_rate_limited
from pallas.product.llm.tools.contracts import ToolCapability
from pallas.product.llm.tools.registry import LlmToolSpec, register_tool

if TYPE_CHECKING:
    from pallas.product.llm.tools.context import ToolInvokeContext


_WEB_SEARCH_HINTS = frozenset({
    "搜一下",
    "搜索一下",
    "帮我搜",
    "帮我搜索",
    "联网搜",
    "网上搜",
    "上网搜",
    "百度一下",
    "google一下",
    "谷歌一下",
    "查网页",
    "搜网页",
    "搜索",
})


def register_web_tools() -> None:
    register_tool(
        LlmToolSpec(
            name="web.search",
            description="搜索公开网页，返回结构化结果。未配置时返回 web_search_unconfigured，禁止口头装作搜过。",
            parameters={
                "type": "object",
                "properties": {"query": {"type": "string", "minLength": 1}},
                "required": ["query"],
            },
            domains=frozenset({"web", "chat"}),
            handler=handle_web_search,
            capabilities=frozenset({ToolCapability.READ_ONLY.value, ToolCapability.EXTERNAL_NETWORK.value}),
            hints=_WEB_SEARCH_HINTS,
            estimated_duration_ms=3000,
            max_execution_ms=26000,
            background_ok=True,
        )
    )
    register_tool(
        LlmToolSpec(
            name="web.fetch",
            description="抓取一个 http(s) 网页并返回有限长度文本。",
            parameters={"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]},
            domains=frozenset({"web", "chat"}),
            handler=handle_web_fetch,
            capabilities=frozenset({ToolCapability.READ_ONLY.value, ToolCapability.EXTERNAL_NETWORK.value}),
            hints=frozenset({"打开网页", "抓取网页", "读取链接", "打开链接"}),
            estimated_duration_ms=5000,
            background_ok=True,
        )
    )


_logger = logging.getLogger(__name__)

KEENABLE_SEARCH_URL = "https://api.keenable.ai/v1/search"
DEEPSEEK_SEARCH_URL = "https://api.deepseek.com/v1/tools/search"
DEEPSEEK_SEARCH_MAX_QUERY_LENGTH = 128
WEB_SEARCH_BACKEND_TIMEOUT_SEC = 8.0


def _setting(key: str) -> str:
    from pallas.core.foundation.config.repo_settings import repo_env_raw_value

    stored = repo_env_raw_value(key)
    if stored is not None:
        # 面板里清空的值也算数，不再回落到进程环境变量
        return str(stored).strip()
    return str(os.environ.get(key) or "").strip()


def resolve_web_search_backends() -> list[tuple[str, str, dict[str, Any]]]:
    """按顺序返回可用的搜索后端 (endpoint, api_key, 额外请求字段)。

    Keenable 优先，DeepSeek Search API 其次，WEB_SEARCH_API_URL + TAVILY_API_KEY
    （Tavily 或其它兼容接口）最后使用。旧配置保持兼容。
    """
    backends: list[tuple[str, str, dict[str, Any]]] = []
    keenable_key = _setting("KEENABLE_API_KEY")
    if keenable_key:
        backends.append((KEENABLE_SEARCH_URL, keenable_key, {"mode": "realtime"}))
    deepseek_key = _setting("DEEPSEEK_SEARCH_API_KEY")
    if deepseek_key:
        backends.append((DEEPSEEK_SEARCH_URL, deepseek_key, {"count": 5, "need_content": False}))
    endpoint = _setting("WEB_SEARCH_API_URL")
    api_key = _setting("TAVILY_API_KEY")
    if endpoint and api_key:
        backends.append((endpoint, api_key, {}))
    return backends


async def handle_web_search(arguments: dict[str, Any], context: ToolInvokeContext | None = None) -> dict[str, Any]:
    del context
    query = str((arguments or {}).get("query") or "").strip()
    if not query:
        return {"ok": False, "error": "query_required"}
    backends = resolve_web_search_backends()
    if not backends:
        return {
            "ok": False,
            "error": "web_search_unconfigured",
            "user_hint": "联网搜索尚未配置，不要假装搜过；如实告诉用户暂时搜不了。",
        }
    try:
        import httpx
    except ImportError:
        return {"ok": False, "error": "httpx_unavailable"}

    try:
        async with httpx.AsyncClient(timeout=None) as client:
            for endpoint, api_key, extra in backends:
                if endpoint == DEEPSEEK_SEARCH_URL and len(query) > DEEPSEEK_SEARCH_MAX_QUERY_LENGTH:
                    continue
                try:
                    async with asyncio.timeout(WEB_SEARCH_BACKEND_TIMEOUT_SEC):
                        response = await client.post(
                            endpoint,
                            json={"query": query, **extra},
                            headers={"Authorization": f"Bearer {api_key}"},
                        )
                        response.raise_for_status()
                        result = response.json()
                    return {"ok": True, "result": result}
                except Exception:
                    log_rate_limited(
                        _logger,
                        "warning",
                        "llm.web_search.backend_failure",
                        "web.search backend request failed; checking fallback",
                    )
    except Exception:
        log_rate_limited(
            _logger,
            "warning",
            "llm.web_search.client_failure",
            "web.search client failed before completing configured requests",
        )
    return {"ok": False, "error": "web_search_failed"}


async def handle_web_fetch(arguments: dict[str, Any], context: ToolInvokeContext | None = None) -> dict[str, Any]:
    del context
    from urllib.parse import urlparse

    url = str((arguments or {}).get("url") or "").strip()
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return {"ok": False, "error": "http_url_required"}
    try:
        import httpx

        async with httpx.AsyncClient(timeout=8, follow_redirects=True) as client:
            response = await client.get(url)
            response.raise_for_status()
            text = response.text[:20000]
            return {
                "ok": True,
                "result": {"url": str(response.url), "text": text, "truncated": len(response.text) > len(text)},
            }
    except ImportError:
        return {"ok": False, "error": "httpx_unavailable"}
    except Exception as exc:
        return {"ok": False, "error": f"web_fetch_failed:{exc}"}

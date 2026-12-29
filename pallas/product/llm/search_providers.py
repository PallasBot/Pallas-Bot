"""联网搜索服务：运行时和控制台共用的字段与请求目标。"""

from dataclasses import dataclass
from typing import Literal

WebSearchProvider = Literal[
    "keenable",
    "deepseek",
    "tavily",
    "tinyfish",
    "anysearch",
    "firecrawl",
    "exa",
    "bocha",
    "jina",
    "brave",
    "stepsearch",
    "searchapi",
]
DEFAULT_FALLBACK = ("deepseek", "tavily", "tinyfish")


def anonymous_enabled(value: object) -> bool:
    return str(value).strip().lower() in {"true", "1", "on", "yes"}


@dataclass(frozen=True)
class SearchProvider:
    label: str
    endpoint: str
    key_field: str
    anonymous_field: str = ""
    url_field: str = ""
    query_limit: int = 0

    @property
    def fields(self) -> tuple[str, ...]:
        return tuple(filter(None, (self.url_field, self.key_field, self.anonymous_field)))


PROVIDERS: dict[WebSearchProvider, SearchProvider] = {
    "keenable": SearchProvider("Keenable", "https://api.keenable.ai/v1/search", "keenable_api_key"),
    "deepseek": SearchProvider(
        "DeepSeek 搜索", "https://api.deepseek.com/v1/tools/search", "deepseek_search_api_key", query_limit=128
    ),
    "tavily": SearchProvider("Tavily / 兼容接口", "", "tavily_api_key", url_field="web_search_api_url"),
    "tinyfish": SearchProvider("TinyFish", "https://api.search.tinyfish.ai", "tinyfish_api_key", query_limit=2000),
    "anysearch": SearchProvider(
        "AnySearch", "https://api.anysearch.com/v1/search", "anysearch_api_key", "anysearch_anonymous"
    ),
    "firecrawl": SearchProvider(
        "Firecrawl", "https://api.firecrawl.dev/v2/search", "firecrawl_api_key", "firecrawl_anonymous"
    ),
    "exa": SearchProvider("Exa", "https://api.exa.ai/search", "exa_api_key"),
    "bocha": SearchProvider("博查 Bocha", "https://api.bochaai.com/v1/web-search", "bocha_api_key"),
    "jina": SearchProvider("Jina", "https://s.jina.ai/", "jina_api_key"),
    "brave": SearchProvider("Brave Search", "https://api.search.brave.com/res/v1/web/search", "brave_api_key"),
    "stepsearch": SearchProvider("阶跃 StepSearch", "https://api.stepfun.com/v1/search", "stepsearch_api_key"),
    "searchapi": SearchProvider("SearchApi", "https://www.searchapi.io/api/v1/search", "searchapi_api_key"),
}

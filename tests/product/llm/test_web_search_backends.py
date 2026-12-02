"""web.search 后端选择：Keenable 优先，WEB_SEARCH_API_URL + TAVILY_API_KEY 作为后备。"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from pallas.product.llm.tools import web

_KEYS = ("KEENABLE_API_KEY", "WEB_SEARCH_API_URL", "TAVILY_API_KEY")
_TAVILY_URL = "https://api.tavily.com/search"


@pytest.fixture
def settings(monkeypatch):
    values: dict[str, str] = {}
    monkeypatch.setattr("pallas.core.foundation.config.repo_settings.repo_env_raw_value", lambda key: values.get(key))
    for key in _KEYS:
        monkeypatch.delenv(key, raising=False)
    return values


def _patch_transport(monkeypatch, handler) -> list[httpx.Request]:
    seen: list[httpx.Request] = []
    real_client = httpx.AsyncClient

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    def factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(record)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", factory)
    return seen


def _search(query: str = "Pallas-Bot") -> dict[str, Any]:
    return asyncio.run(web.handle_web_search({"query": query}))


def test_unconfigured_returns_hint(settings) -> None:
    out = _search()
    assert out["ok"] is False
    assert out["error"] == "web_search_unconfigured"


def test_keenable_key_alone_uses_keenable(settings, monkeypatch) -> None:
    settings["KEENABLE_API_KEY"] = "k-test"
    seen = _patch_transport(monkeypatch, lambda req: httpx.Response(200, json={"results": [{"url": "u"}]}))
    out = _search()
    assert out == {"ok": True, "result": {"results": [{"url": "u"}]}}
    assert len(seen) == 1
    assert seen[0].method == "POST"
    assert str(seen[0].url) == web.KEENABLE_SEARCH_URL
    assert seen[0].headers["Authorization"] == "Bearer k-test"
    assert seen[0].read() == b'{"query":"Pallas-Bot","mode":"realtime"}'


def test_tavily_only_is_unchanged(settings, monkeypatch) -> None:
    settings["WEB_SEARCH_API_URL"] = _TAVILY_URL
    settings["TAVILY_API_KEY"] = "tvly-test"
    seen = _patch_transport(monkeypatch, lambda req: httpx.Response(200, json={"results": []}))
    out = _search()
    assert out["ok"] is True
    assert [str(r.url) for r in seen] == [_TAVILY_URL]
    assert seen[0].method == "POST"
    assert seen[0].headers["Authorization"] == "Bearer tvly-test"
    assert seen[0].read() == b'{"query":"Pallas-Bot"}'


def test_keenable_first_then_falls_back_on_error(settings, monkeypatch) -> None:
    settings.update({"KEENABLE_API_KEY": "k-test", "WEB_SEARCH_API_URL": _TAVILY_URL, "TAVILY_API_KEY": "tvly-test"})

    def handler(req: httpx.Request) -> httpx.Response:
        if str(req.url) == web.KEENABLE_SEARCH_URL:
            return httpx.Response(429, json={"error": "rate limited"})
        return httpx.Response(200, json={"results": ["tavily"]})

    seen = _patch_transport(monkeypatch, handler)
    out = _search()
    assert out == {"ok": True, "result": {"results": ["tavily"]}}
    assert [str(r.url) for r in seen] == [web.KEENABLE_SEARCH_URL, _TAVILY_URL]
    assert [r.method for r in seen] == ["POST", "POST"]


def test_all_backends_failing_reports_error(settings, monkeypatch) -> None:
    settings["KEENABLE_API_KEY"] = "k-test"
    _patch_transport(monkeypatch, lambda req: httpx.Response(500))
    out = _search()
    assert out["ok"] is False
    assert out["error"].startswith("web_search_failed:")
    assert "500" in out["error"]


def test_cleared_panel_key_ignores_environment(settings, monkeypatch) -> None:
    settings["KEENABLE_API_KEY"] = ""
    monkeypatch.setenv("KEENABLE_API_KEY", "k-from-env")
    assert web.resolve_web_search_backends() == []


def test_environment_used_when_panel_has_no_value(settings, monkeypatch) -> None:
    monkeypatch.setenv("KEENABLE_API_KEY", "k-from-env")
    assert [b[1] for b in web.resolve_web_search_backends()] == ["k-from-env"]


def test_web_search_deadline_covers_fallback(monkeypatch) -> None:
    specs = []
    monkeypatch.setattr(web, "register_tool", specs.append)
    web.register_web_tools()
    spec = next(s for s in specs if s.name == "web.search")
    assert spec.max_execution_ms >= 16000

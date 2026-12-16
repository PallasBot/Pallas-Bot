from __future__ import annotations

import asyncio
import ipaddress
from typing import Any

import httpx
import pytest

from pallas.product.llm.tools import web


@pytest.fixture(autouse=True)
def public_dns(monkeypatch):
    monkeypatch.setattr(web, "_resolve_host_ips", lambda host, port: [ipaddress.ip_address("93.184.216.34")])


def test_extract_readable_text_removes_active_content() -> None:
    html = (
        "<html><head><title> 标题 </title><style>body{color:red}</style>"
        "<script>evil()</script></head><body><h1>主文</h1><p>第一段 &amp; 内容</p>"
        "<noscript>hidden</noscript><div>第二段</div></body></html>"
    )
    title, text = web.extract_readable_text(html)
    assert title == "标题"
    assert "主文" in text
    assert "第一段 & 内容" in text
    assert "第二段" in text
    assert "evil" not in text
    assert "color:red" not in text
    assert "hidden" not in text


def test_normalize_search_results_handles_provider_shapes() -> None:
    payload = {
        "data": {
            "items": [
                {"title": "A", "link": "https://example.test/a", "content": " 摘要  A "},
                {"name": "B", "href": "https://example.test/b", "description": "摘要B"},
                "plain",
            ]
        }
    }
    results = web.normalize_search_results(payload)
    assert results == [
        {"title": "A", "url": "https://example.test/a", "snippet": "摘要 A"},
        {"title": "B", "url": "https://example.test/b", "snippet": "摘要B"},
        {"title": "", "url": "", "snippet": "plain"},
    ]


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://localhost/",
        "http://169.254.169.254/latest/meta-data",
        "http://[::1]/",
        "http://10.0.0.1/",
        "http://example.test:8080/",
        "http://user:pass@example.test/",
        "file:///etc/passwd",
    ],
)
def test_validate_public_url_rejects_ssrf_targets(url: str) -> None:
    assert asyncio.run(web.validate_public_url(url)) is not None


def test_validate_public_url_accepts_public_host(monkeypatch) -> None:
    assert asyncio.run(web.validate_public_url("https://example.test/page")) is None


def _mock_async_client(monkeypatch, handler) -> list[httpx.Request]:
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


def test_fetch_extracts_html_and_marks_untrusted(monkeypatch) -> None:
    seen = _mock_async_client(
        monkeypatch,
        lambda req: httpx.Response(
            200,
            headers={"content-type": "text/html; charset=utf-8"},
            content=b"<html><head><title>Doc</title></head><body><p>Hello world</p><script>x()</script></body></html>",
        ),
    )
    out = asyncio.run(web.handle_web_fetch({"url": "https://example.test/doc"}))
    assert out["ok"] is True
    assert out["result"]["title"] == "Doc"
    assert "Hello world" in out["result"]["text"]
    assert "x()" not in out["result"]["text"]
    assert out["result"]["untrusted"] is True
    assert str(seen[0].url) == "https://93.184.216.34/doc"
    assert seen[0].headers["host"] == "example.test"
    assert seen[0].extensions.get("sni_hostname") == "example.test"


def test_fetch_follows_public_redirect(monkeypatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/start":
            return httpx.Response(302, headers={"location": "https://example.test/final"})
        return httpx.Response(200, headers={"content-type": "text/plain"}, content=b"final text")

    seen = _mock_async_client(monkeypatch, handler)
    out = asyncio.run(web.handle_web_fetch({"url": "https://example.test/start"}))
    assert out["ok"] is True
    assert out["result"]["url"] == "https://example.test/final"
    assert out["result"]["text"] == "final text"
    assert [request.headers["host"] for request in seen] == ["example.test", "example.test"]


def test_fetch_pins_verified_ip_instead_of_reresolving(monkeypatch) -> None:
    seen = _mock_async_client(
        monkeypatch,
        lambda req: httpx.Response(200, headers={"content-type": "text/plain"}, content=b"ok"),
    )
    out = asyncio.run(web.handle_web_fetch({"url": "https://example.test/doc"}))
    assert out["ok"] is True
    assert seen[0].url.host == "93.184.216.34"
    assert seen[0].headers["host"] == "example.test"
    assert out["result"]["url"] == "https://example.test/doc"


def test_fetch_blocks_redirect_to_private_address(monkeypatch) -> None:
    seen = _mock_async_client(
        monkeypatch,
        lambda req: httpx.Response(302, headers={"location": "http://127.0.0.1/admin"}),
    )
    out = asyncio.run(web.handle_web_fetch({"url": "https://example.test/start"}))
    assert out == {"ok": False, "error": "private_url_not_allowed"}
    assert len(seen) == 1


def test_fetch_rejects_binary_content_type(monkeypatch) -> None:
    _mock_async_client(
        monkeypatch,
        lambda req: httpx.Response(200, headers={"content-type": "application/octet-stream"}, content=b"\x00\x01"),
    )
    out = asyncio.run(web.handle_web_fetch({"url": "https://example.test/file"}))
    assert out == {"ok": False, "error": "unsupported_content_type"}


def test_fetch_truncates_large_response(monkeypatch) -> None:
    monkeypatch.setattr(web, "_MAX_FETCH_BYTES", 100)
    _mock_async_client(
        monkeypatch,
        lambda req: httpx.Response(200, headers={"content-type": "text/plain"}, content=b"a" * 500),
    )
    out = asyncio.run(web.handle_web_fetch({"url": "https://example.test/big"}))
    assert out["ok"] is True
    assert out["result"]["truncated"] is True
    assert len(out["result"]["text"]) == 100

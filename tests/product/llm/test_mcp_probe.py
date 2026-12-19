from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from pallas.product.llm.config import LlmMcpServerConfig
from pallas.product.llm.tools import mcp_bootstrap, mcp_probe


class Stream(httpx.AsyncByteStream):
    def __init__(self, data: bytes) -> None:
        self.data = data

    async def __aiter__(self):
        yield self.data


def _reply(request_id, result, *, sse=False):
    body = json.dumps({"jsonrpc": "2.0", "id": request_id, "result": result}).encode()
    if sse:
        body = b"data: " + body + b"\n\n"
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream" if sse else "application/json", "mcp-session-id": "probe-session"},
        stream=Stream(body),
    )


def _config(monkeypatch, *servers):
    monkeypatch.setattr(mcp_probe, "get_llm_config", lambda: SimpleNamespace(mcp_servers=list(servers)))


def _mock_http(monkeypatch, handler, *, allowed=True):
    client_cls = httpx.AsyncClient

    def client(**kwargs):
        assert kwargs["follow_redirects"] is False
        assert kwargs["trust_env"] is False
        return client_cls(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(mcp_probe.httpx, "AsyncClient", client)
    monkeypatch.setattr(mcp_probe, "_mcp_http_allowed", lambda _url: allowed)


@pytest.mark.asyncio
async def test_probe_saved_http_tools_only_without_registry_or_secret_output(monkeypatch):
    server = LlmMcpServerConfig(id="demo", transport="http", url="https://example.test/mcp", enabled_tools=["ping"])
    _config(monkeypatch, server)
    methods = []

    def handler(request):
        if request.method == "DELETE":
            methods.append("DELETE")
            assert request.headers["Mcp-Session-Id"] == "probe-session"
            return httpx.Response(204)
        payload = json.loads(request.content)
        methods.append(payload["method"])
        if payload["method"] == "initialize":
            return _reply(payload["id"], {"protocolVersion": "2024-11-05"})
        if payload["method"] == "notifications/initialized":
            return httpx.Response(202)
        if payload["method"] == "tools/list":
            if payload["params"]:
                return _reply(payload["id"], {"tools": [{"name": "second", "description": "SECRET"}]}, sse=True)
            return _reply(
                payload["id"],
                {
                    "tools": [
                        {"name": "ping", "description": "SECRET", "annotations": {"readOnlyHint": True}},
                        {"name": "../../SECRET"},
                    ],
                    "nextCursor": "next",
                },
            )
        pytest.fail("unexpected method")

    _mock_http(monkeypatch, handler)
    before = dict(mcp_bootstrap._SESSIONS)
    result = await mcp_probe.probe_mcp_server("demo")
    assert result["ok"]
    assert result["tools"] == [
        {"name": "ping", "enabled": True, "read_only_hint": True},
        {"name": "second", "enabled": False, "read_only_hint": False},
    ]
    assert "SECRET" not in json.dumps(result)
    assert methods == ["initialize", "notifications/initialized", "tools/list", "tools/list", "DELETE"]
    assert mcp_bootstrap._SESSIONS == before


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed, expected", [(False, "url_not_allowed"), (True, "redirect_rejected")])
async def test_probe_allowlist_and_no_redirect(monkeypatch, allowed, expected):
    _config(monkeypatch, LlmMcpServerConfig(id="demo", transport="http", url="https://example.test/mcp"))
    calls = []

    def handler(request):
        calls.append(request.url.host)
        return httpx.Response(302, headers={"location": "https://elsewhere.test/SECRET"})

    _mock_http(monkeypatch, handler, allowed=allowed)
    result = await mcp_probe.probe_mcp_server("demo")
    assert result["error_code"] == expected
    assert calls == (["example.test"] if allowed else [])
    assert "SECRET" not in json.dumps(result)


@pytest.mark.asyncio
async def test_probe_limits_pages_bytes_and_repeated_cursor(monkeypatch):
    _config(monkeypatch, LlmMcpServerConfig(id="demo", transport="http", url="https://example.test/mcp"))
    mode = "pages"
    pages = 0

    def handler(request):
        nonlocal pages
        if request.method == "DELETE":
            return httpx.Response(204)
        payload = json.loads(request.content)
        if payload["method"] == "initialize":
            return _reply(payload["id"], {"protocolVersion": "2024-11-05"})
        if payload["method"] == "notifications/initialized":
            return httpx.Response(202)
        pages += 1
        if mode == "bytes":
            return httpx.Response(200, stream=Stream(b"x" * (mcp_probe.MAX_RESPONSE_BYTES + 1)))
        if mode == "cursor":
            return _reply(payload["id"], {"tools": [], "nextCursor": "same"})
        return _reply(payload["id"], {"tools": [{"name": f"tool{pages}"}], "nextCursor": str(pages)})

    _mock_http(monkeypatch, handler)
    result = await mcp_probe.probe_mcp_server("demo")
    assert result["truncated"]
    assert len(result["tools"]) == mcp_probe.MAX_PAGES == pages
    mode = "bytes"
    assert (await mcp_probe.probe_mcp_server("demo"))["error_code"] == "response_too_large"
    mode = "cursor"
    assert (await mcp_probe.probe_mcp_server("demo"))["error_code"] == "invalid_cursor"


@pytest.mark.asyncio
async def test_probe_timeout_and_concurrency(monkeypatch):
    _config(monkeypatch, LlmMcpServerConfig(id="demo", transport="http", url="https://example.test/mcp"))
    started = asyncio.Event()

    async def handler(_):
        started.set()
        await asyncio.sleep(60)

    _mock_http(monkeypatch, handler)
    monkeypatch.setattr(mcp_probe, "PROBE_TIMEOUT", 0.1)
    first = asyncio.create_task(mcp_probe.probe_mcp_server("demo"))
    await asyncio.wait_for(started.wait(), 1)
    assert (await mcp_probe.probe_mcp_server("demo"))["error_code"] == "probe_busy"
    assert (await first)["error_code"] == "timeout"


@pytest.mark.asyncio
async def test_probe_unknown_or_duplicate_and_stdio_confirmation(monkeypatch):
    one = LlmMcpServerConfig(id="demo", command=["never-run"])
    _config(monkeypatch, one, one)
    assert (await mcp_probe.probe_mcp_server("demo"))["error_code"] == "duplicate_server_id"
    assert (await mcp_probe.probe_mcp_server("absent"))["error_code"] == "server_not_found"
    _config(monkeypatch, one)
    assert (await mcp_probe.probe_mcp_server("demo"))["error_code"] == "stdio_confirmation_required"


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "posix", reason="explicit stdio probe requires a POSIX process group")
async def test_probe_stdio_finishes_and_cleans_up(tmp_path: Path, monkeypatch):
    pid_file = tmp_path / "pid"
    script = """
import json, os, sys
from pathlib import Path
Path(sys.argv[1]).write_text(str(os.getpid()))
for line in sys.stdin:
 p=json.loads(line)
 if p["method"]=="initialize":
  print(json.dumps({"jsonrpc":"2.0","id":p["id"],"result":{"protocolVersion":"2024-11-05"}}),flush=True)
 elif p["method"]=="tools/list":
  print(json.dumps({"jsonrpc":"2.0","id":p["id"],"result":{"tools":[{"name":"ping"}]}}),flush=True)
 elif p["method"]!="notifications/initialized":
  raise RuntimeError("tool execution forbidden")
"""
    _config(monkeypatch, LlmMcpServerConfig(id="demo", command=[sys.executable, "-c", script, str(pid_file)]))
    result = await mcp_probe.probe_mcp_server("demo", confirm_stdio=True)
    assert result["ok"]
    assert result["tools"][0]["name"] == "ping"
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)


@pytest.mark.asyncio
@pytest.mark.skipif(os.name != "posix", reason="explicit stdio probe requires a POSIX process group")
async def test_probe_stdio_timeout_cleans_up(tmp_path: Path, monkeypatch):
    pid_file = tmp_path / "pid"
    script = "import os,sys,time; from pathlib import Path; Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(60)"
    _config(monkeypatch, LlmMcpServerConfig(id="demo", command=[sys.executable, "-c", script, str(pid_file)]))
    monkeypatch.setattr(mcp_probe, "PROBE_TIMEOUT", 0.5)
    result = await mcp_probe.probe_mcp_server("demo", confirm_stdio=True)
    assert result["error_code"] == "timeout"
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)


def test_probe_route_rejects_unsaved_payload_and_checks_write_auth(monkeypatch, webui_modules):
    from fastapi import APIRouter, FastAPI, HTTPException
    from fastapi.testclient import TestClient

    from packages.pb_webui import llm_product_api

    checked = []
    invoked = []

    def check(_config, *, x_pallas_token, token):
        checked.append((x_pallas_token, token))
        if x_pallas_token != "test":
            raise HTTPException(status_code=401)

    async def probe(server_id, *, confirm_stdio):
        invoked.append((server_id, confirm_stdio))
        return {
            "server_id": server_id, "transport": "http", "server_enabled": True,
            "ok": True, "error_code": "", "tools": [], "truncated": False, "elapsed_ms": 3,
        }

    monkeypatch.setattr(llm_product_api, "check_pallas_write_token", check)
    monkeypatch.setattr(mcp_probe, "probe_mcp_server", probe)
    app = FastAPI()
    router = APIRouter()
    llm_product_api.register_llm_product_router(router, x="/api", plugin_config=SimpleNamespace())
    app.include_router(router)
    path = "/api/llm/tools/mcp/probe"
    client = TestClient(app)
    assert client.post(path, json={"server_id": "demo"}).status_code == 401
    headers = {"X-Pallas-Token": "test"}
    assert client.post(path, json={"server_id": "demo", "url": "https://elsewhere.test"}, headers=headers).status_code == 422
    assert client.post(path, json={"server_id": "demo", "confirm_stdio": "true"}, headers=headers).status_code == 422
    response = client.post(path, json={"server_id": "demo"}, headers=headers)
    assert response.status_code == 200
    assert response.json()["data"]["ok"]
    assert checked == [(None, None), ("test", None)]
    assert invoked == [("demo", False)]

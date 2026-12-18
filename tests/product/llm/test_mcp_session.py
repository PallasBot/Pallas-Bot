"""MCP 常驻 session 复用。"""

from __future__ import annotations

from pallas.product.llm.config import LlmMcpServerConfig
from pallas.product.llm.tools import mcp_bootstrap


class _FakeStdioSession(mcp_bootstrap._StdioMcpSession):
    def __init__(self, server_id: str, fingerprint: str) -> None:
        super().__init__(server_id=server_id, transport="stdio", fingerprint=fingerprint)
        self.starts = 0
        self.methods: list[str] = []

    def alive(self) -> bool:
        return True

    def ensure_started(self, server: LlmMcpServerConfig) -> None:
        self.starts += 1
        self.fingerprint = mcp_bootstrap._server_fingerprint(server)

    def call(self, *, method: str, params: dict | None = None) -> dict:
        self.methods.append(method)
        self.call_count += 1
        if method == "tools/list":
            return {"tools": [{"name": "ping", "description": "p", "inputSchema": {"type": "object"}}]}
        if method == "tools/call":
            return {"content": [{"type": "text", "text": "ok"}], "isError": False}
        return {}

    def close(self) -> None:
        return


def test_stdio_session_reused_across_calls(monkeypatch) -> None:
    mcp_bootstrap.close_all_mcp_sessions()
    created: list[_FakeStdioSession] = []

    def fake_new(server: LlmMcpServerConfig):
        session = _FakeStdioSession(server.id, mcp_bootstrap._server_fingerprint(server))
        session.ensure_started(server)
        created.append(session)
        return session

    monkeypatch.setattr(mcp_bootstrap, "_new_session", fake_new)
    server = LlmMcpServerConfig(id="demo", transport="stdio", command=["fake-mcp"])

    tools1 = mcp_bootstrap.list_mcp_tools(server)
    tools2 = mcp_bootstrap.list_mcp_tools(server)
    call = mcp_bootstrap.call_mcp_tool(server, tool_name="ping", arguments={})

    assert tools1[0]["name"] == "ping"
    assert tools2[0]["name"] == "ping"
    assert call["is_error"] is False
    assert len(created) == 1
    assert created[0].call_count == 3
    assert created[0].methods == ["tools/list", "tools/list", "tools/call"]
    snap = mcp_bootstrap.mcp_registration_snapshot()
    assert snap["sessions"][0]["id"] == "demo"
    assert snap["sessions"][0]["alive"] is True
    mcp_bootstrap.close_all_mcp_sessions()


def test_session_recreated_when_fingerprint_changes(monkeypatch) -> None:
    mcp_bootstrap.close_all_mcp_sessions()
    created: list[_FakeStdioSession] = []

    def fake_new(server: LlmMcpServerConfig):
        session = _FakeStdioSession(server.id, mcp_bootstrap._server_fingerprint(server))
        session.ensure_started(server)
        created.append(session)
        return session

    monkeypatch.setattr(mcp_bootstrap, "_new_session", fake_new)
    a = LlmMcpServerConfig(id="demo", transport="stdio", command=["mcp-a"])
    b = LlmMcpServerConfig(id="demo", transport="stdio", command=["mcp-b"])

    mcp_bootstrap.list_mcp_tools(a)
    mcp_bootstrap.list_mcp_tools(b)
    assert len(created) == 2
    mcp_bootstrap.close_all_mcp_sessions()


def test_register_closes_previous_sessions(monkeypatch) -> None:
    mcp_bootstrap.close_all_mcp_sessions()
    closed: list[str] = []

    class Tracking(_FakeStdioSession):
        def close(self) -> None:
            closed.append(self.server_id)

    def fake_new(server: LlmMcpServerConfig):
        session = Tracking(server.id, mcp_bootstrap._server_fingerprint(server))
        session.ensure_started(server)
        return session

    monkeypatch.setattr(mcp_bootstrap, "_new_session", fake_new)
    monkeypatch.setattr(
        mcp_bootstrap,
        "get_llm_config",
        lambda: type(
            "C",
            (),
            {"mcp_servers": [LlmMcpServerConfig(id="demo", transport="stdio", command=["x"])]},
        )(),
    )
    # 先建一个 session
    mcp_bootstrap.list_mcp_tools(LlmMcpServerConfig(id="demo", transport="stdio", command=["x"]))
    assert mcp_bootstrap.mcp_registration_snapshot()["sessions"]
    count = mcp_bootstrap.register_mcp_tools()
    assert count == 1
    assert "demo" in closed
    # register 后会重新 list，应仍有活 session
    assert mcp_bootstrap.mcp_registration_snapshot()["sessions"]
    mcp_bootstrap.close_all_mcp_sessions()


def test_mcp_tool_spec_requires_approval_for_side_effecting_tools() -> None:
    from pallas.product.llm.config import LlmMcpServerConfig

    server = LlmMcpServerConfig(id="demo", transport="stdio", command=["x"])
    read_spec = mcp_bootstrap.build_mcp_tool_spec(
        server,
        {"name": "read", "description": "r", "annotations": {"readOnlyHint": True}},
    )
    write_spec = mcp_bootstrap.build_mcp_tool_spec(server, {"name": "write", "description": "w"})
    assert read_spec.read_only is True
    assert read_spec.approval_required is False
    assert write_spec.read_only is False
    assert write_spec.approval_required is True
    assert write_spec.max_execution_ms == 25_000


def test_http_session_initializes_and_parses_sse(monkeypatch) -> None:
    from pallas.product.llm.config import LlmMcpServerConfig

    monkeypatch.setattr(mcp_bootstrap, "_mcp_http_allowed", lambda _url: True)
    seen: list[dict] = []

    class FakeResponse:
        def __init__(self, *, body: dict | None = None, text: str = "", content_type: str = "application/json"):
            self._body = body
            self.text = text
            self.content = b"" if body is None and not text else b"x"
            self.headers = {"content-type": content_type, "mcp-session-id": "sess-1"}
            self.status_code = 200

        def raise_for_status(self) -> None:
            return

        def json(self):
            if self._body is None:
                raise ValueError("no body")
            return self._body

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def post(self, url, *, json, headers):
            seen.append({"url": url, "json": json, "headers": dict(headers)})
            method = json.get("method")
            if method == "initialize":
                return FakeResponse(
                    body={"jsonrpc": "2.0", "id": json["id"], "result": {"protocolVersion": "2025-03-26"}}
                )
            if method == "notifications/initialized":
                return FakeResponse(body=None)
            return FakeResponse(
                text='event: message\ndata: {"jsonrpc":"2.0","id":'
                + str(json["id"])
                + ',"result":{"tools":[{"name":"ping"}]}}\n\n',
                content_type="text/event-stream",
            )

        def close(self) -> None:
            return

    import httpx

    monkeypatch.setattr(httpx, "Client", FakeClient)
    session = mcp_bootstrap._HttpMcpSession(
        server_id="demo",
        transport="http",
        fingerprint="fp",
    )
    server = LlmMcpServerConfig(id="demo", transport="http", url="https://example.test/mcp")
    session.ensure_started(server)
    result = session.call(method="tools/list")

    assert result == {"tools": [{"name": "ping"}]}
    assert [item["json"].get("method") for item in seen] == ["initialize", "notifications/initialized", "tools/list"]
    assert seen[0]["json"]["params"]["protocolVersion"] == "2024-11-05"
    assert seen[2]["headers"]["Mcp-Session-Id"] == "sess-1"
    assert seen[2]["headers"]["MCP-Protocol-Version"] == "2025-03-26"
    assert "text/event-stream" in seen[2]["headers"]["Accept"]


def test_stdio_read_json_line_times_out_without_blocking() -> None:
    import queue
    from types import SimpleNamespace

    session = mcp_bootstrap._StdioMcpSession(server_id="demo", transport="stdio", fingerprint="fp")
    session.proc = SimpleNamespace(stdout=object())
    session._lines = queue.Queue()
    imports = __import__("pytest")
    with imports.raises(RuntimeError, match="timeout"):
        session._read_json_line(timeout_sec=0.01)


def test_disabled_mcp_server_is_not_registered_or_started(monkeypatch) -> None:
    from types import SimpleNamespace

    import pytest

    mcp_bootstrap.clear_mcp_tools()
    disabled = LlmMcpServerConfig(id="off", enabled=False, command=["unsafe-fixture-never-run"])
    legacy = LlmMcpServerConfig(id="legacy", command=["fake"], enabled_tools=["ping"])
    assert legacy.enabled
    duplicate = legacy.model_copy(update={"enabled": False})
    config = SimpleNamespace(mcp_servers=[disabled, legacy, duplicate])
    monkeypatch.setattr(mcp_bootstrap, "get_llm_config", lambda: config)
    monkeypatch.setattr(
        mcp_bootstrap, "_new_session", lambda _server: pytest.fail("disabled/duplicate server must not start")
    )
    assert mcp_bootstrap.register_mcp_tools() == 0
    assert mcp_bootstrap.list_mcp_tools(disabled) == []
    with pytest.raises(RuntimeError, match="mcp_server_disabled"):
        mcp_bootstrap.get_or_create_mcp_session(disabled)
    snapshot = mcp_bootstrap.mcp_registration_snapshot()
    assert snapshot["server_toggle_supported"]
    assert [row["enabled"] for row in snapshot["servers"]] == [False, True, False]
    assert snapshot["sessions"] == []
    assert snapshot["errors"] == [{"server_id": "legacy", "error": "duplicate_server_id"}]
    mcp_bootstrap.clear_mcp_tools()


def test_disabled_mcp_stale_spec_cannot_execute_or_retry(monkeypatch) -> None:
    import asyncio
    from types import SimpleNamespace

    import pytest

    from pallas.product.llm.tools import registry

    mcp_bootstrap.clear_mcp_tools()
    enabled = LlmMcpServerConfig(id="demo", command=["fake"], enabled_tools=["ping"])
    disabled = enabled.model_copy(update={"enabled": False})
    config = SimpleNamespace(mcp_servers=[disabled], llm_tools_enabled=True, llm_tools_blacklist=[])
    monkeypatch.setattr(mcp_bootstrap, "get_llm_config", lambda: config)
    monkeypatch.setattr(registry, "get_llm_config", lambda: config)
    monkeypatch.setattr(registry, "tool_override_disabled", lambda _name: False)
    spec = mcp_bootstrap.build_mcp_tool_spec(enabled, {"name": "ping"})
    monkeypatch.setattr(mcp_bootstrap, "_new_session", lambda _server: pytest.fail("disabled server must never start"))
    assert not registry.tool_spec_is_eligible(spec)
    assert asyncio.run(mcp_bootstrap.execute_mcp_tool_async(spec, {})) == {"ok": False, "error": "mcp_server_disabled"}

    # A call that failed while the administrator changed config must not retry
    # and reopen the now disabled transport.
    config.mcp_servers = [enabled]
    starts = []

    class DisablingSession(_FakeStdioSession):
        def call(self, *, method, params=None):
            config.mcp_servers = [disabled]
            raise RuntimeError("fake transport interrupted")

    def fake_new(server):
        starts.append(server.id)
        return DisablingSession(server.id, mcp_bootstrap._server_fingerprint(server))

    monkeypatch.setattr(mcp_bootstrap, "_new_session", fake_new)
    with pytest.raises(RuntimeError, match="mcp_server_changed_or_disabled"):
        asyncio.run(mcp_bootstrap.execute_mcp_tool_async(spec, {}))
    assert starts == ["demo"]
    mcp_bootstrap.clear_mcp_tools()

"""Explicit, bounded MCP discovery without registering or calling tools."""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlsplit

import httpx

from pallas.product.llm.config import LlmMcpServerConfig, get_llm_config
from pallas.product.llm.tools.mcp_bootstrap import _mcp_http_allowed

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

PROBE_TIMEOUT = 20.0
MAX_RESPONSE_BYTES = 256 * 1024
MAX_PAGES = 4
MAX_TOOLS = 100
_TOOL_NAME = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_PROBE_LOCK = asyncio.Lock()


class ProbeError(Exception):
    """Only controlled error codes cross the console boundary."""


def _resolve_server(server_id: str) -> LlmMcpServerConfig:
    matches = [server for server in get_llm_config().mcp_servers if server.id == server_id]
    if len(matches) != 1:
        raise ProbeError("server_not_found" if not matches else "duplicate_server_id")
    return matches[0]


def _validate_current(server: LlmMcpServerConfig) -> None:
    if _resolve_server(server.id) != server:
        raise ProbeError("configuration_changed")


def _check_http_url(url: str) -> None:
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
        ):
            raise ProbeError("invalid_url")
        # Check both the saved URL and the normalized URL actually sent by httpx.
        # Reject ambiguous path traversal rather than bypassing path-scoped allowlists.
        path = unquote(parsed.path)
        if "\\" in path or any(segment in {".", ".."} for segment in path.split("/")):
            raise ProbeError("invalid_url")
        normalized = str(httpx.URL(url))
        if not _mcp_http_allowed(url) or not _mcp_http_allowed(normalized):
            raise ProbeError("url_not_allowed")
    except ValueError:
        raise ProbeError("invalid_url") from None


class _Budget:
    def __init__(self) -> None:
        self.remaining = MAX_RESPONSE_BYTES

    def consume(self, raw: bytes) -> None:
        self.remaining -= len(raw)
        if self.remaining < 0:
            raise ProbeError("response_too_large")


def _decode(raw: bytes, request_id: int) -> dict[str, Any] | None:
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        return None
    if not isinstance(value, dict) or value.get("id") != request_id:
        return None
    if value.get("jsonrpc") != "2.0" or "error" in value or not isinstance(value.get("result"), dict):
        raise ProbeError("protocol_error")
    return value["result"]


async def _discover(
    call: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
    server: LlmMcpServerConfig,
) -> tuple[list[dict[str, Any]], bool]:
    result = await call({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "pallas-mcp-probe", "version": "1.0"},
        },
    })
    if not isinstance(result.get("protocolVersion"), str):
        raise ProbeError("protocol_error")
    await call({"jsonrpc": "2.0", "method": "notifications/initialized"})
    cursor: str | None = None
    seen_cursors: set[str] = set()
    tools: dict[str, dict[str, Any]] = {}
    permitted = set(server.enabled_tools)
    for page in range(MAX_PAGES):
        result = await call({
            "jsonrpc": "2.0",
            "id": page + 2,
            "method": "tools/list",
            "params": {"cursor": cursor} if cursor else {},
        })
        rows = result.get("tools")
        if not isinstance(rows, list):
            raise ProbeError("protocol_error")
        for row in rows:
            if not isinstance(row, dict):
                continue
            name = row.get("name")
            if not isinstance(name, str) or not _TOOL_NAME.fullmatch(name):
                continue
            if name in tools:
                continue
            annotations = row.get("annotations")
            tools[name] = {
                "name": name,
                "enabled": not permitted or name in permitted,
                "read_only_hint": isinstance(annotations, dict) and annotations.get("readOnlyHint") is True,
            }
            if len(tools) >= MAX_TOOLS:
                return list(tools.values()), True
        raw_cursor = result.get("nextCursor")
        if raw_cursor in (None, ""):
            return list(tools.values()), False
        if not isinstance(raw_cursor, str) or len(raw_cursor) > 1024 or raw_cursor in seen_cursors:
            raise ProbeError("invalid_cursor")
        cursor = raw_cursor
        seen_cursors.add(cursor)
    return list(tools.values()), True


async def _http_probe(server: LlmMcpServerConfig) -> tuple[list[dict[str, Any]], bool]:
    url = server.url
    _check_http_url(url)
    budget = _Budget()
    session_id = ""
    protocol = "2024-11-05"
    async with httpx.AsyncClient(timeout=PROBE_TIMEOUT, follow_redirects=False, trust_env=False) as client:

        async def call(payload: dict[str, Any]) -> dict[str, Any]:
            nonlocal session_id, protocol
            _validate_current(server)
            _check_http_url(url)
            headers = {
                "Accept": "application/json, text/event-stream",
                "Accept-Encoding": "identity",
                "Content-Type": "application/json",
                "MCP-Protocol-Version": protocol,
            }
            if session_id:
                headers["Mcp-Session-Id"] = session_id
            async with client.stream("POST", url, json=payload, headers=headers) as response:
                if response.is_redirect:
                    raise ProbeError("redirect_rejected")
                if not response.is_success:
                    raise ProbeError("http_error")
                sid = response.headers.get("mcp-session-id")
                if sid:
                    if len(sid) > 256 or any(not 32 <= ord(char) < 127 for char in sid):
                        raise ProbeError("protocol_error")
                    session_id = sid
                if "id" not in payload:
                    return {}
                encoding = response.headers.get("content-encoding", "identity").lower()
                if encoding not in {"", "identity"}:
                    raise ProbeError("unsupported_encoding")
                content_type = response.headers.get("content-type", "").lower()
                body = b""
                events: list[bytes] = []
                result = None
                async for chunk in response.aiter_raw():
                    budget.consume(chunk)
                    body += chunk
                    if "text/event-stream" not in content_type:
                        continue
                    while b"\n" in body:
                        line, body = body.split(b"\n", 1)
                        line = line.rstrip(b"\r")
                        if line.startswith(b"data:"):
                            events.append(line[5:].lstrip())
                        elif not line and events:
                            result = _decode(b"\n".join(events), payload["id"])
                            events.clear()
                            if result is not None:
                                break
                    if result is not None:
                        break
                if result is None:
                    result = _decode(b"\n".join(events) if "text/event-stream" in content_type else body, payload["id"])
                if result is None:
                    raise ProbeError("protocol_error")
                if payload["method"] == "initialize":
                    version = result.get("protocolVersion")
                    if not isinstance(version, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", version):
                        raise ProbeError("protocol_error")
                    protocol = version
                return result

        try:
            return await _discover(call, server)
        finally:
            if session_id:
                # Best-effort protocol cleanup; no redirect or new destination.
                try:
                    _check_http_url(url)
                    async with asyncio.timeout(1):
                        async with client.stream(
                            "DELETE", url, headers={"Mcp-Session-Id": session_id, "MCP-Protocol-Version": protocol}
                        ):
                            pass
                except Exception:  # noqa: BLE001
                    pass


async def _stdio_probe(server: LlmMcpServerConfig) -> tuple[list[dict[str, Any]], bool]:
    if os.name != "posix":
        raise ProbeError("stdio_unsupported_platform")
    if not server.command:
        raise ProbeError("missing_command")
    _validate_current(server)
    proc = await asyncio.create_subprocess_exec(
        *server.command,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
        limit=MAX_RESPONSE_BYTES,
    )
    budget = _Budget()
    try:

        async def call(payload: dict[str, Any]) -> dict[str, Any]:
            _validate_current(server)
            assert proc.stdin is not None
            assert proc.stdout is not None
            proc.stdin.write(json.dumps(payload, ensure_ascii=False).encode() + b"\n")
            await proc.stdin.drain()
            if "id" not in payload:
                return {}
            while True:
                try:
                    line = await proc.stdout.readline()
                except ValueError:
                    raise ProbeError("response_too_large") from None
                budget.consume(line)
                if not line:
                    raise ProbeError("protocol_error")
                result = _decode(line, payload["id"])
                if result is not None:
                    return result

        return await _discover(call, server)
    finally:
        # Explicitly approved saved command only; kill the isolated process group.
        # This is not a sandbox for a malicious executable that daemonizes itself.
        if proc.stdin:
            proc.stdin.close()
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=2)
        except TimeoutError:
            pass


async def probe_mcp_server(server_id: str, *, confirm_stdio: bool = False) -> dict[str, Any]:
    """Manual probe of uniquely saved configuration. Never modifies the registry."""
    start = time.monotonic()
    transport = ""
    server_enabled: bool | None = None
    tools: list[dict[str, Any]] = []
    truncated = False
    error_code = ""
    if _PROBE_LOCK.locked():
        error_code = "probe_busy"
    else:
        async with _PROBE_LOCK:
            try:
                async with asyncio.timeout(PROBE_TIMEOUT):
                    server = _resolve_server(server_id)
                    transport = server.transport.lower()
                    server_enabled = getattr(server, "enabled", True)
                    if transport in {"http", "sse"}:
                        tools, truncated = await _http_probe(server)
                    elif transport == "stdio":
                        if not confirm_stdio:
                            raise ProbeError("stdio_confirmation_required")
                        tools, truncated = await _stdio_probe(server)
                    else:
                        raise ProbeError("unsupported_transport")
            except ProbeError as exc:
                error_code = str(exc)
            except TimeoutError:
                error_code = "timeout"
            except Exception:  # noqa: BLE001
                error_code = "connection_failed"
    return {
        "server_id": server_id,
        "transport": transport,
        "server_enabled": server_enabled,
        "ok": not error_code,
        "error_code": error_code,
        "tools": tools,
        "truncated": truncated,
        "elapsed_ms": round((time.monotonic() - start) * 1000),
    }

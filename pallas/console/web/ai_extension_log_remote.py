"""Bot 通过 AI HTTP API 拉取扩展日志（远端 / 本机文件不可用时的回退）。"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable

AI_EXTENSION_REMOTE_LOG_API_PATH = "ops/logs"

LOG_ERRORS: dict[str, str] = {
    "auth_failed": "AI 服务鉴权失败；请核对 Bot 与 AI 的 Bearer Token",
    "unsupported_source": "远端 AI 版本不支持该日志来源；请升级 AI 服务",
    "remote_unavailable": "无法读取远端日志；请检查服务连接后重试",
    "log_missing": "对应日志文件不存在；请检查服务是否启动并写入日志",
    "path_denied": "日志路径越界，已拒绝",
    "log_unreadable": "无法读取日志文件；请检查文件权限及类型",
}


class AiExtensionHttpJson(Protocol):
    def __call__(
        self,
        *,
        method: str,
        path: str,
        body: dict[str, Any] | None = ...,
    ) -> Awaitable[dict[str, Any]]: ...


def log_error(kind: str, path: str, source: str, code: str, *, retryable: bool = False) -> dict[str, Any]:
    return {
        "kind": kind,
        "path": path,
        "lines": [],
        "error": LOG_ERRORS[code],
        "source": source,
        "code": code,
        "retryable": retryable,
    }


def parse_remote_log_payload(
    payload: dict[str, Any] | None,
    *,
    kind: str,
    fallback_url: str = "",
) -> dict[str, Any]:
    data = payload if isinstance(payload, dict) else {}
    path = str(data.get("path") or fallback_url)
    lines = data.get("lines")
    if (
        data.get("kind") not in (None, kind)
        or not isinstance(lines, list)
        or not all(isinstance(line, str) for line in lines)
    ):
        return log_error(kind, "", "remote", "remote_unavailable", retryable=True)
    if data.get("error"):
        code = data.get("code")
        if not isinstance(code, str) or code not in {"log_missing", "path_denied", "log_unreadable"}:
            # 旧版 AI 未提供结构化原因，不回显原异常或凭据。
            code = "log_missing" if data.get("error") == "日志文件不存在" else "log_unreadable"
        return log_error(kind, path, "remote", code)
    return {
        "kind": kind,
        "path": path,
        "lines": lines,
        "error": None,
        "source": "remote",
    }


def remote_log_error_from_http_result(result: dict[str, Any], *, kind: str) -> dict[str, Any] | None:
    if result.get("ok"):
        return None
    status = result.get("status_code")
    if status in (404, 422):
        return log_error(kind, "", "remote", "unsupported_source")
    if status in (401, 403):
        return log_error(kind, "", "remote", "auth_failed")
    return log_error(kind, "", "remote", "remote_unavailable", retryable=True)


async def fetch_remote_ai_extension_logs(
    cfg: dict[str, Any],
    kind: str,
    n: int,
    *,
    http_json: AiExtensionHttpJson,
) -> dict[str, Any]:
    """调用 AI 日志接口；区分终止性与可重试失败。"""
    limit = max(1, min(int(n), 2000))
    try:
        result = await http_json(
            method="GET",
            path=f"{AI_EXTENSION_REMOTE_LOG_API_PATH}?kind={kind}&n={limit}",
        )
    except (OSError, RuntimeError, ValueError):
        return log_error(kind, "", "remote", "remote_unavailable", retryable=True)
    error = remote_log_error_from_http_result(result, kind=kind)
    if error is not None:
        return error
    data = result.get("data")
    if not isinstance(data, dict):
        return log_error(kind, "", "remote", "remote_unavailable", retryable=True)
    parsed = parse_remote_log_payload(data, kind=kind, fallback_url="/api/ops/logs")
    parsed["lines"] = parsed["lines"][-limit:]
    return parsed


async def iter_remote_ai_extension_logs_sse(
    cfg: dict[str, Any],
    kind: str,
    *,
    http_json: AiExtensionHttpJson,
    poll_interval_sec: float = 1.0,
    poll_lines: int = 300,
) -> AsyncIterator[str]:
    from pallas.console.web.ai_log_sse import _sse_data

    previous: list[str] = []
    previous_path = ""
    first = True

    while True:
        payload = await fetch_remote_ai_extension_logs(
            cfg,
            kind,
            poll_lines,
            http_json=http_json,
        )
        if payload.get("error"):
            yield _sse_data({"type": "error", **{k: v for k, v in payload.items() if k != "lines"}})
            return
        lines = payload["lines"]
        path = payload["path"]
        if not first and path != previous_path:
            # A remote source changed (e.g. an empty launcher alias filled).
            # Reconnect to deliver the correct ready/path and reset the window.
            return
        if first:
            yield _sse_data({
                "type": "ready",
                "kind": kind,
                "path": payload["path"],
                "source": "remote",
            })
            first = False
            previous_path = path
        # A full tail keeps the same length as new lines displace old ones.
        overlap = min(len(previous), len(lines))
        while overlap and previous[-overlap:] != lines[:overlap]:
            overlap -= 1
        if previous and lines and not overlap:
            yield _sse_data({
                "type": "warning",
                "kind": kind,
                "path": path,
                "source": "remote",
                "code": "window_gap",
                "message": "远端日志窗口未重合，期间可能遗漏日志",
            })
        if len(lines) > overlap:
            for line in lines[overlap:]:
                yield _sse_data(
                    {"type": "line", "kind": kind, "path": path, "line": line, "source": "remote"},
                )
        else:
            yield ": heartbeat\n\n"
        previous = lines
        await asyncio.sleep(poll_interval_sec)

"""Bot 侧 AI 扩展日志读取（本机文件优先，HTTP 回退）。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from pallas.console.web.ai_extension_log_remote import (
    AiExtensionHttpJson,
    fetch_remote_ai_extension_logs,
    log_error,
)
from pallas.console.web.ai_extension_logs import resolve_log_path_for_kind
from pallas.console.web.ai_log_sse import read_ai_log_chunk


async def read_ai_extension_logs_payload(
    cfg: dict[str, Any],
    kind: str,
    n: int,
    *,
    http_json: AiExtensionHttpJson,
    is_allowed_log_path: Any,
) -> dict[str, Any]:
    limit = max(1, min(int(n), 2000))
    path_s = resolve_log_path_for_kind(cfg, kind)
    if path_s:
        if not is_allowed_log_path(path_s):
            return log_error(kind, path_s, "local", "path_denied")
        try:
            _, lines = await asyncio.to_thread(
                read_ai_log_chunk,
                Path(path_s),
                offset=0,
                initial_tail_bytes=256_000,
                allowed=is_allowed_log_path,
            )
            return {"kind": kind, "path": path_s, "lines": lines[-limit:], "error": None, "source": "local"}
        except FileNotFoundError:
            pass
        except (OSError, RuntimeError, ValueError) as exc:
            code = (
                "path_denied"
                if isinstance(exc, PermissionError) and not is_allowed_log_path(path_s)
                else "log_unreadable"
            )
            return log_error(kind, path_s, "local", code)

    return await fetch_remote_ai_extension_logs(cfg, kind, limit, http_json=http_json)

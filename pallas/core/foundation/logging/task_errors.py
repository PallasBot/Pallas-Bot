"""任务失败结构化归档，供控制台「日志报错」读取。"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from pallas.core.foundation.logging.log_error_archives import (
    append_log_archive_entry,
    clear_log_archive,
    log_archive_path,
    read_log_archive_entries,
)

if TYPE_CHECKING:
    from pathlib import Path

_MAX_DETAIL = 12_000


def task_error_archive_path() -> Path:
    return log_archive_path("task_errors", create=True)


def _clip(value: Any, limit: int) -> str:
    text = str(value or "").strip()
    return text if len(text) <= limit else text[:limit] + "…"


def record_task_error(
    *,
    kind: str,
    task_id: str,
    title: str,
    error_code: str = "",
    reason: str = "",
    detail: str = "",
    bot_id: int | None = None,
    group_id: int | None = None,
    replace_existing: bool = False,
) -> bool:
    """归档任务失败。正式回调可更正同一媒体任务的观测结果。"""
    clean_id = _clip(task_id, 120)
    if not clean_id:
        return False
    task_kind = "media" if kind == "media" else "ai"
    clean_title = _clip(title or ("媒体任务" if kind == "media" else "AI 任务"), 120)
    clean_code = _clip(error_code or "task_failed", 160)
    summary = f"{clean_title}失败 [任务 {clean_id}]：{clean_code}"
    lines = [
        f"任务类型：[{clean_title}]",
        f"任务 ID：[{clean_id}]",
        f"错误类别：[{clean_code}]",
    ]
    if reason:
        clean_reason = _clip(reason, 240)
        summary += f" · {clean_reason}"
        lines.append(f"失败原因：{clean_reason}")
    if bot_id is not None:
        lines.append(f"Bot：[{bot_id}]")
    if group_id is not None:
        lines.append(f"群：[{group_id}]")
    clean_detail = str(detail or "").strip()
    if clean_detail:
        lines.extend(("", clean_detail[:_MAX_DETAIL]))
    return append_log_archive_entry(
        "task_errors",
        {
            **({"event_id": f"media:{task_id}"} if task_kind == "media" else {}),
            "at": int(time.time()),
            "plugin": f"task/{task_kind}",
            "exc_type": "TaskError",
            "message": summary,
            "traceback": "\n".join(lines),
        },
        replace_existing=replace_existing,
    )


def read_task_errors(*, limit: int = 120) -> list[dict[str, Any]]:
    return read_log_archive_entries("task_errors", limit=limit)


def clear_task_errors() -> None:
    clear_log_archive("task_errors")

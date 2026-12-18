"""Durable records for explicitly backgroundable LLM tools."""

from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pallas.core.foundation.fs_lock import atomic_write_text, interprocess_file_lock
from pallas.core.foundation.paths import plugin_data_dir

if TYPE_CHECKING:
    from pallas.product.llm.tools.context import ToolInvokeContext

_RECOVERABLE_STATUSES = frozenset({"pending", "running"})
_TERMINAL_STATUSES = frozenset({"completed", "failed", "timeout"})


def background_tool_tasks_path() -> Path:
    env_dir = str(os.environ.get("PALLAS_DATA_DIR") or "").strip()
    root = Path(env_dir) / "pallas_llm" if env_dir else plugin_data_dir("pb_webui", create=True) / "pallas_llm"
    root.mkdir(parents=True, exist_ok=True)
    return root / "background_tool_tasks.json"


def _load_unlocked(path: Path) -> list[dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError):
        return []
    return [dict(item) for item in data if isinstance(item, dict)] if isinstance(data, list) else []


def _save_unlocked(path: Path, rows: list[dict[str, Any]]) -> None:
    atomic_write_text(path, json.dumps(rows, ensure_ascii=False, separators=(",", ":")) + "\n")


def _context_matches(task: dict[str, Any], context: ToolInvokeContext) -> bool:
    return (
        int(task.get("bot_id") or 0) == int(context.bot_id)
        and task.get("group_id") == context.group_id
        and int(task.get("user_id") or 0) == int(context.user_id)
    )


def create_background_tool_task(
    *,
    tool_name: str,
    arguments: dict[str, Any],
    context: ToolInvokeContext,
    max_execution_ms: int,
    idempotency_key: str = "",
) -> dict[str, Any]:
    path = background_tool_tasks_path()
    now = int(time.time())
    task = {
        "task_id": f"tool-{uuid.uuid4().hex[:12]}",
        "tool_name": str(tool_name or "").strip(),
        "arguments": dict(arguments),
        "bot_id": int(context.bot_id),
        "group_id": context.group_id,
        "user_id": int(context.user_id),
        "approval_granted": context.is_tool_approved(tool_name),
        "idempotency_key": str(idempotency_key or "").strip(),
        "status": "pending",
        "result": None,
        "error": "",
        "event_pending": False,
        "created_at": now,
        "started_at": 0,
        "completed_at": 0,
        "max_execution_ms": max(0, int(max_execution_ms)),
    }
    with interprocess_file_lock(path.with_suffix(path.suffix + ".lock")):
        rows = _load_unlocked(path)
        if task["idempotency_key"]:
            for row in rows:
                if (
                    str(row.get("idempotency_key") or "").strip() == task["idempotency_key"]
                    and str(row.get("tool_name") or "") == task["tool_name"]
                    and _context_matches(row, context)
                ):
                    return dict(row)
        rows.append(task)
        _save_unlocked(path, rows)
    return dict(task)


def _update_background_tool_task(
    task_id: str, mutate, *, expected: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    path = background_tool_tasks_path()
    with interprocess_file_lock(path.with_suffix(path.suffix + ".lock")):
        rows = _load_unlocked(path)
        for index, row in enumerate(rows):
            if str(row.get("task_id") or "") != str(task_id):
                continue
            if expected is not None and (
                row.get("status") not in _RECOVERABLE_STATUSES
                or any(row.get(key) != expected.get(key) for key in ("task_id", "status", "attempt_id"))
            ):
                return None
            updated = mutate(dict(row))
            rows[index] = updated
            _save_unlocked(path, rows)
            return dict(updated)
    return None


def mark_background_tool_task_running(task_id: str, *, expected: dict[str, Any] | None = None) -> dict[str, Any] | None:
    def mutate(task: dict[str, Any]) -> dict[str, Any]:
        if str(task.get("status") or "") in _RECOVERABLE_STATUSES:
            task["status"] = "running"
            task["attempt_id"] = uuid.uuid4().hex
            task["started_at"] = int(time.time())
        return task

    return _update_background_tool_task(task_id, mutate, expected=expected)


def save_research_progress(attempt: dict[str, Any], progress: list[dict[str, Any]]) -> bool:
    def mutate(task):
        task["progress"] = progress
        return task

    return _update_background_tool_task(attempt["task_id"], mutate, expected=attempt) is not None


def _log_background_tool_failure(task: dict[str, Any]) -> None:
    if str(task.get("status") or "") not in {"failed", "timeout"}:
        return
    from pallas.core.foundation.logging.task_errors import record_task_error

    tool = str(task.get("tool_name") or "后台工具")
    error = str(task.get("error") or task.get("status") or "tool_failed")
    detail = [
        "任务类型：[后台工具]",
        f"工具：[{tool}]",
        f"失败原因：[{error}]",
    ]
    progress = task.get("progress")
    if isinstance(progress, list) and progress:
        steps = [
            f"{item.get('status') or 'unknown'}: {item.get('reason') or item.get('error') or ''}".strip()
            for item in progress[:8]
            if isinstance(item, dict)
        ]
        if steps:
            detail.extend(("", "调研步骤：", *steps))
    record_task_error(
        kind="ai",
        task_id=str(task.get("task_id") or ""),
        title=f"AI 后台任务 · {tool}",
        error_code=error,
        detail="\n".join(detail),
        bot_id=int(task.get("bot_id") or 0) or None,
        group_id=task.get("group_id") if isinstance(task.get("group_id"), int) else None,
    )


def complete_background_tool_task(
    task_id: str, raw: dict[str, Any], *, expected: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    def mutate(task: dict[str, Any]) -> dict[str, Any]:
        if str(task.get("status") or "") not in _RECOVERABLE_STATUSES:
            return task
        ok = bool(raw.get("ok", True))
        task.pop("progress", None)
        result = raw.get("result")
        task["status"] = "completed" if ok else "failed"
        task["result"] = dict(result) if isinstance(result, dict) else {"value": result} if result is not None else None
        task["error"] = str(raw.get("error") or "")
        task["event_pending"] = True
        task["completed_at"] = int(time.time())
        if not ok:
            _log_background_tool_failure(task)
        return task

    return _update_background_tool_task(task_id, mutate, expected=expected)


def fail_background_tool_task(
    task_id: str, *, error: str, timeout: bool = False, expected: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    def mutate(task: dict[str, Any]) -> dict[str, Any]:
        if str(task.get("status") or "") not in _RECOVERABLE_STATUSES:
            return task
        task["status"] = "timeout" if timeout else "failed"
        task.pop("progress", None)
        task["error"] = str(error or "tool_failed")
        task["event_pending"] = True
        task["completed_at"] = int(time.time())
        _log_background_tool_failure(task)
        return task

    return _update_background_tool_task(task_id, mutate, expected=expected)


def list_recoverable_background_tool_tasks() -> list[dict[str, Any]]:
    path = background_tool_tasks_path()
    return [row for row in _load_unlocked(path) if str(row.get("status") or "") in _RECOVERABLE_STATUSES]


def drain_background_tool_events(context: ToolInvokeContext | None) -> list[dict[str, Any]]:
    if context is None:
        return []
    path = background_tool_tasks_path()
    events: list[dict[str, Any]] = []
    with interprocess_file_lock(path.with_suffix(path.suffix + ".lock")):
        rows = _load_unlocked(path)
        changed = False
        for task in rows:
            if (
                str(task.get("status") or "") not in _TERMINAL_STATUSES
                or not task.get("event_pending")
                or not _context_matches(task, context)
            ):
                continue
            events.append({
                "task_id": str(task.get("task_id") or ""),
                "tool": str(task.get("tool_name") or ""),
                "status": str(task.get("status") or "failed"),
                "result": task.get("result") if isinstance(task.get("result"), dict) else None,
                "error": str(task.get("error") or ""),
            })
            task["event_pending"] = False
            task["delivered_at"] = int(time.time())
            changed = True
        if changed:
            _save_unlocked(path, rows)
    return events


def acknowledge_background_tool_event(task_id: str) -> bool:
    target = str(task_id or "").strip()
    if not target:
        return False

    def mutate(task: dict[str, Any]) -> dict[str, Any]:
        if str(task.get("task_id") or "") != target:
            return task
        if task.get("event_pending"):
            task["event_pending"] = False
            task["delivered_at"] = int(time.time())
        return task

    return _update_background_tool_task(target, mutate) is not None


def clear_background_tool_tasks() -> None:
    path = background_tool_tasks_path()
    with interprocess_file_lock(path.with_suffix(path.suffix + ".lock")):
        _save_unlocked(path, [])

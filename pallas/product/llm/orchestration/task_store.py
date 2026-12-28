from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path  # noqa: TC003
from typing import TYPE_CHECKING, Any

from pallas.core.foundation.fs_lock import atomic_write_text, interprocess_file_lock
from pallas.core.foundation.paths import plugin_data_dir

from .models import Artifact, TaskRecord

if TYPE_CHECKING:
    from collections.abc import Generator


class TaskStoreError(RuntimeError):
    """Task storage could not be read or safely updated."""


_poll_cache_lock = threading.Lock()
WAKE_NAMES = frozenset({"task.wait", "task.schedule"})
REMINDER_NAMES = frozenset({"reminder", "background_result"})
FOLLOWUP_NAMES = frozenset({"followup"})
DELIVERABLE_TASK_NAMES = WAKE_NAMES | REMINDER_NAMES | FOLLOWUP_NAMES
PAUSABLE_TASK_NAMES = WAKE_NAMES | {"reminder", "followup"}
OPEN_TASK_STATES = frozenset({"pending", "paused", "running"})
WAKE_STALE_SEC = 300
_poll_cache: tuple[tuple[str, int, int, int, int, int], int | None] | None = None


def _path() -> Path:
    env_dir = str(os.environ.get("PALLAS_DATA_DIR") or "").strip()
    if env_dir:
        path = Path(env_dir) / "pallas_llm" / "tasks.json"
    else:
        path = plugin_data_dir("pb_webui", create=True) / "pallas_llm" / "tasks.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


@contextmanager
def _locked_store() -> Generator[Path, None, None]:
    try:
        path = _path()
        with interprocess_file_lock(path.with_suffix(".lock")):
            yield path
    except TaskStoreError:
        raise
    except OSError as exc:
        raise TaskStoreError("Task storage is unavailable") from exc


def _load_unlocked(path: Path) -> list[TaskRecord]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except UnicodeDecodeError as exc:
        raise TaskStoreError("Task storage is not valid UTF-8") from exc
    except OSError as exc:
        raise TaskStoreError("Task storage could not be read") from exc

    try:
        raw = json.loads(text)
        if not isinstance(raw, list):
            raise TypeError("task store must contain a list")
        return [TaskRecord.model_validate(item) for item in raw]
    except (ValueError, TypeError) as exc:
        raise TaskStoreError("Task storage contains invalid data") from exc


def _save_unlocked(path: Path, rows: list[TaskRecord]) -> None:
    try:
        body = json.dumps([item.model_dump(mode="json") for item in rows], ensure_ascii=False, indent=2) + "\n"
        atomic_write_text(path, body)
    except (OSError, TypeError, ValueError) as exc:
        raise TaskStoreError("Task storage could not be written") from exc


def _owner_matches(task: TaskRecord, owner: tuple[int, int, int]) -> bool:
    return (
        _has_valid_owner(task)
        and len(owner) == 3
        and type(owner[0]) is int
        and owner[0] > 0
        and type(owner[1]) is int
        and owner[1] >= 0
        and type(owner[2]) is int
        and owner[2] > 0
        and (task.bot_id, task.group_id, task.user_id) == owner
    )


def _has_valid_owner(task: TaskRecord) -> bool:
    return (
        type(task.bot_id) is int
        and task.bot_id > 0
        and type(task.group_id) is int
        and task.group_id >= 0
        and type(task.user_id) is int
        and task.user_id > 0
    )


def _file_identity(path: Path) -> tuple[str, int, int, int, int, int] | None:
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return (str(path), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _earliest_pending_deadline(rows: list[TaskRecord]) -> int | None:
    deadlines = []
    for task in rows:
        if task.name not in DELIVERABLE_TASK_NAMES:
            continue
        if task.status == "running":
            deadlines.append(task.updated_at + WAKE_STALE_SEC)
        elif task.status == "pending" and task.run_at is not None:
            deadlines.append(task.run_at)
    return min(deadlines, default=None)


def _clear_poll_cache() -> None:
    global _poll_cache
    # Store lock is always acquired before the cache lock.
    with _poll_cache_lock:
        _poll_cache = None


def _remember_poll_cache(identity: tuple[str, int, int, int, int, int], due_at: int | None) -> None:
    global _poll_cache
    with _poll_cache_lock:
        _poll_cache = (identity, due_at)


def sensitive_reminder(text: str) -> bool:
    from pallas.product.llm.secret_guard import check_outbound_leak

    # 中文与 ASCII 都是正则单词字符，保留原文查配置值，同时为格式检测补齐边界。
    separated = re.sub(r"[^\x00-\x7f]+", " ", text)
    return check_outbound_leak(f"{text}\n{separated}")[0]


def create_task(
    name: str,
    payload: dict[str, Any] | None = None,
    *,
    bot_id: int | None = None,
    group_id: int | None = None,
    user_id: int | None = None,
    run_at: int | None = None,
    expires_at: int | None = None,
    interval_sec: int = 0,
    wake_request_id: str = "",
) -> TaskRecord:
    if bot_id is not None:
        if type(bot_id) is not int or bot_id <= 0:
            raise ValueError("bot_id must be a positive integer")
        if type(user_id) is not int or user_id <= 0:
            raise ValueError("owned tasks require a positive user_id")
        if group_id is None:
            group_id = 0
        elif type(group_id) is not int or group_id < 0:
            raise ValueError("group_id must be a non-negative integer")
    if name in DELIVERABLE_TASK_NAMES and payload and sensitive_reminder(str(payload.get("text") or "")):
        raise ValueError("reminder contains sensitive information")
    task_id = f"task-{uuid.uuid4().hex[:12]}"
    if name in DELIVERABLE_TASK_NAMES and wake_request_id:
        scope = f"wake:{bot_id}:{group_id}:{user_id}:{wake_request_id}"
        task_id = f"task-{uuid.uuid5(uuid.NAMESPACE_URL, scope).hex}"
    task = TaskRecord(
        task_id=task_id,
        name=name,
        payload=payload or {},
        bot_id=bot_id,
        group_id=group_id,
        user_id=user_id,
        run_at=run_at,
        expires_at=expires_at,
        interval_sec=max(0, interval_sec),
    )
    with _locked_store() as path:
        rows = _load_unlocked(path)
        if wake_request_id and any(row.task_id == task_id for row in rows):
            raise ValueError("wake already scheduled for this turn")
        rows.append(task)
        _save_unlocked(path, rows)
    return task


def create_reminder(
    *,
    bot_id: int,
    group_id: int | None,
    user_id: int,
    text: str,
    run_at: int,
    name: str = "reminder",
    wake_request_id: str = "",
    repeat_sec: int = 0,
) -> TaskRecord:
    if name not in DELIVERABLE_TASK_NAMES:
        raise ValueError("unsupported task name")
    if (name in WAKE_NAMES or name in FOLLOWUP_NAMES) and (not group_id or not bot_id):
        raise ValueError("session wake requires a group and bot")
    if not isinstance(text, str):
        raise ValueError("text must be a string")
    normalized_text = text.strip()
    if not 1 <= len(normalized_text) <= 200:
        raise ValueError("text must contain 1 to 200 characters")
    if isinstance(run_at, bool) or not isinstance(run_at, int):
        raise ValueError("run_at must be an integer timestamp")
    if name == "followup":
        if isinstance(repeat_sec, bool) or not isinstance(repeat_sec, int) or repeat_sec < 0:
            raise ValueError("repeat_sec must be a non-negative integer")
        if repeat_sec and not 3600 <= repeat_sec <= 7 * 24 * 60 * 60:
            raise ValueError("repeat_sec must be zero or between 1 and 7 days")
    elif repeat_sec:
        raise ValueError("repeat_sec is only supported for followup")

    now = int(time.time())
    if not now < run_at <= now + 7 * 24 * 60 * 60:
        raise ValueError("run_at must be within the next 7 days")
    payload: dict[str, Any] = {"text": normalized_text}
    if repeat_sec:
        payload["repeat_sec"] = repeat_sec
    expires_at = run_at + (7 * 24 * 60 * 60 if name == "followup" and repeat_sec else 24 * 60 * 60)
    return create_task(
        name,
        payload,
        bot_id=bot_id,
        group_id=group_id,
        user_id=user_id,
        run_at=run_at,
        expires_at=expires_at,
        wake_request_id=wake_request_id,
    )


def create_background_result(
    *,
    bot_id: int,
    group_id: int | None,
    user_id: int,
    source_task_id: str,
    tool_name: str,
    status: str,
    summary: str,
    result: dict[str, Any] | None = None,
    error: str = "",
) -> TaskRecord:
    now = int(time.time())
    normalized_summary = str(summary or "").strip()[:500] or f"后台工具 {tool_name} 已完成"
    return create_task(
        "background_result",
        {
            "text": normalized_summary[:200],
            "source_task_id": str(source_task_id or ""),
            "tool": str(tool_name or ""),
            "status": str(status or "completed"),
            "summary": normalized_summary,
            "result": result if isinstance(result, dict) else None,
            "error": str(error or ""),
        },
        bot_id=bot_id,
        group_id=group_id,
        user_id=user_id,
        run_at=now + 1,
        expires_at=now + 24 * 60 * 60,
        wake_request_id=f"background:{source_task_id}",
    )


def list_tasks(*, status: str | None = None) -> list[TaskRecord]:
    with _locked_store() as path:
        rows = _load_unlocked(path)
    return [task for task in rows if status is None or task.status == status]


def cancel_background_result_wake(source_task_id: str) -> bool:
    target = str(source_task_id or "").strip()
    if not target:
        return False
    with _locked_store() as path:
        rows = _load_unlocked(path)
        changed = False
        now = int(time.time())
        for index, task in enumerate(rows):
            if (
                task.name == "background_result"
                and task.status == "pending"
                and str((task.payload or {}).get("source_task_id") or "") == target
            ):
                rows[index] = task.model_copy(update={"status": "cancelled", "updated_at": now})
                changed = True
        if changed:
            _save_unlocked(path, rows)
        return changed


def list_owner_tasks(
    owner: tuple[int, int, int], *, limit: int = 20, include_finished: bool = False
) -> list[TaskRecord]:
    rows = [
        task
        for task in list_tasks()
        if _owner_matches(task, owner)
        and task.name in DELIVERABLE_TASK_NAMES
        and (include_finished or task.status in OPEN_TASK_STATES)
    ]
    rows.sort(key=lambda task: (int(task.updated_at or 0), task.task_id), reverse=True)
    return rows[: max(1, min(int(limit), 100))]


def get_task(task_id: str, *, owner: tuple[int, int, int] | None = None) -> TaskRecord | None:
    with _locked_store() as path:
        task = next((item for item in _load_unlocked(path) if item.task_id == task_id), None)
        if task is None or (owner is not None and not _owner_matches(task, owner)):
            return None
        return task


def _log_ai_task_failure(task: TaskRecord) -> None:
    if task.status != "failed":
        return
    from pallas.core.foundation.logging.task_errors import record_task_error

    labels = {
        "reminder": "提醒",
        "followup": "主动跟进",
        "task.wait": "定时等待",
        "task.schedule": "定时任务",
        "background_result": "后台结果投递",
    }
    lines = [f"任务类型：[{task.name}]", f"失败原因：[{task.error or 'failed'}]"]
    if task.name == "background_result" and isinstance(task.payload, dict):
        payload = task.payload
        lines.extend((
            f"后台工具：[{payload.get('tool') or '未知'}]",
            f"源任务：[{payload.get('source_task_id') or '未知'}]",
            f"后台状态：[{payload.get('status') or '未知'}]",
            f"后台错误：[{payload.get('error') or '无'}]",
        ))
    record_task_error(
        kind="ai",
        task_id=task.task_id,
        title=f"AI 任务 · {labels.get(task.name, task.name)}",
        error_code=task.error or "failed",
        detail="\n".join(lines),
        bot_id=task.bot_id,
        group_id=task.group_id,
    )


def update_task_status(task_id: str, status: str) -> TaskRecord | None:
    if status not in {"pending", "running", "done", "failed", "cancelled"}:
        raise ValueError("invalid task status")
    now = int(time.time())
    with _locked_store() as path:
        rows = _load_unlocked(path)
        for index, task in enumerate(rows):
            if task.task_id == task_id and task.status in {"pending", "running"}:
                if task.name in DELIVERABLE_TASK_NAMES:
                    return None
                updated = task.model_copy(update={"status": status, "updated_at": now})
                rows[index] = updated
                _save_unlocked(path, rows)
                if status == "failed":
                    _log_ai_task_failure(updated)
                return updated
    return None


def set_task_paused(task_id: str, *, owner: tuple[int, int, int], paused: bool) -> TaskRecord | None:
    with _locked_store() as path:
        rows = _load_unlocked(path)
        now = int(time.time())
        for index, task in enumerate(rows):
            if task.task_id != task_id or not _owner_matches(task, owner):
                continue
            checkpoint = now if paused else task.updated_at
            if (
                task.name not in PAUSABLE_TASK_NAMES
                or task.status != ("pending" if paused else "paused")
                or task.run_at is None
                or task.expires_at is None
                or not 0 < task.run_at - checkpoint <= 7 * 86400
                or timed_task_error(task, checkpoint)
            ):
                return None
            delay = now - checkpoint
            updated = task.model_copy(
                update={
                    "status": "paused" if paused else "pending",
                    "updated_at": now,
                    "run_at": task.run_at + delay,
                    "expires_at": task.expires_at + delay,
                }
            )
            rows[index] = updated
            _save_unlocked(path, rows)
            return updated
    return None


def cancel_task(task_id: str, *, owner: tuple[int, int, int] | None = None) -> TaskRecord | None:
    now = int(time.time())
    with _locked_store() as path:
        rows = _load_unlocked(path)
        for index, task in enumerate(rows):
            if task.task_id != task_id or task.status not in OPEN_TASK_STATES:
                continue
            if task.name in DELIVERABLE_TASK_NAMES and task.status == "running":
                return None
            if owner is not None and not _owner_matches(task, owner):
                return None
            updated = task.model_copy(update={"status": "cancelled", "updated_at": now})
            rows[index] = updated
            _save_unlocked(path, rows)
            return updated
    return None


def finish_wake(task: TaskRecord, error: str | None, *, next_run_at: int | None = None) -> None:
    now = int(time.time())
    with _locked_store() as path:
        rows = _load_unlocked(path)
        for row in rows:
            if row == task and row.status == "running" and row.name in DELIVERABLE_TASK_NAMES:
                if (
                    error is None
                    and next_run_at is not None
                    and row.name in FOLLOWUP_NAMES
                    and row.expires_at is not None
                    and next_run_at < row.expires_at
                ):
                    row.status = "pending"
                    row.run_at = next_run_at
                    row.updated_at = now
                    row.error = None
                    row.artifacts = []
                    _save_unlocked(path, rows)
                    return
                row.error = error
                row.status = "failed" if error else "done"
                row.updated_at = now
                if row.name == "reminder" and not error:
                    text = str(row.payload.get("text") or "")
                    row.artifacts = [Artifact(kind="reminder", content=text, created_at=now)]
                elif row.name == "followup" and not error:
                    text = str(row.payload.get("text") or "")
                    row.artifacts = [Artifact(kind="followup", content=text, created_at=now)]
                elif row.name == "background_result" and not error:
                    text = str(row.payload.get("summary") or row.payload.get("text") or "")
                    row.artifacts = [Artifact(kind="text", content=text, created_at=now)]
                _save_unlocked(path, rows)
                if error:
                    _log_ai_task_failure(row)
                return


def claim_due_wake(*, now: int | None = None) -> TaskRecord | None:
    _, claimed = poll_timed_tasks(now=now, claim_wake=True)
    return claimed


def settle_due_reminders(*, now: int | None = None) -> int:
    """兼容旧调用：清理旧任务类型并结算已过期/无效的投递任务，不投递。"""
    settled, _ = poll_timed_tasks(now=now, claim_wake=False)
    return settled


def _payload_error(task: TaskRecord) -> str | None:
    if task.name == "background_result":
        payload = task.payload
        if not isinstance(payload.get("text"), str) or not 1 <= len(payload["text"]) <= 200:
            return "task_invalid"
        if not isinstance(payload.get("summary"), str):
            return "task_invalid"
        if not str(payload.get("source_task_id") or "").strip():
            return "task_invalid"
        if task.expires_at is None or task.run_at is None or task.interval_sec != 0 or task.artifacts:
            return "task_invalid"
        if task.expires_at <= task.run_at:
            return "task_invalid"
        return None
    if task.name in FOLLOWUP_NAMES:
        payload = task.payload
        if set(payload) not in ({"text"}, {"text", "repeat_sec"}):
            return "task_invalid"
        repeat_sec = payload.get("repeat_sec", 0)
        if isinstance(repeat_sec, bool) or not isinstance(repeat_sec, int) or repeat_sec < 0:
            return "task_invalid"
        if repeat_sec and not 3600 <= repeat_sec <= 7 * 24 * 60 * 60:
            return "task_invalid"
        text = payload.get("text")
    else:
        text = task.payload.get("text") if set(task.payload) == {"text"} else None
    if (
        task.expires_at is None
        or task.run_at is None
        or task.expires_at <= task.run_at
        or task.interval_sec != 0
        or task.artifacts
        or not isinstance(text, str)
        or text != text.strip()
        or not 1 <= len(text) <= 200
    ):
        return "task_invalid"
    return None


def timed_task_error(task: TaskRecord, current: int) -> str | None:
    if task.name not in DELIVERABLE_TASK_NAMES:
        return "task_unsupported"
    if not _has_valid_owner(task):
        return "task_invalid"
    if (task.name in WAKE_NAMES or task.name in FOLLOWUP_NAMES) and not task.group_id:
        return "task_invalid"
    if task.expires_at is not None and current >= task.expires_at:
        return "task_expired"
    return _payload_error(task)


def poll_timed_tasks(*, now: int | None, claim_wake: bool) -> tuple[int, TaskRecord | None]:
    current = int(time.time()) if now is None else int(now)
    settled = 0
    claimed = None
    failed_tasks: list[TaskRecord] = []
    with _locked_store() as path:
        try:
            identity = _file_identity(path)
        except Exception:
            _clear_poll_cache()
            raise
        with _poll_cache_lock:
            cached = _poll_cache
        if (
            identity is not None
            and cached is not None
            and cached[0] == identity
            and (cached[1] is None or current < cached[1])
        ):
            return 0, None

        _clear_poll_cache()
        rows = _load_unlocked(path)
        try:
            read_identity = _file_identity(path)
        except Exception:
            _clear_poll_cache()
            raise
        read_stable = identity is not None and read_identity == identity
        changed = False
        for index, task in enumerate(rows):
            if task.status == "pending" and task.name not in DELIVERABLE_TASK_NAMES:
                rows[index] = task.model_copy(
                    update={"status": "failed", "error": "task_unsupported", "updated_at": current}
                )
                failed_tasks.append(rows[index])
                settled += 1
                changed = True
                continue
            deliver = task.name in DELIVERABLE_TASK_NAMES
            if not deliver:
                continue
            if task.status == "running" and current >= task.updated_at + WAKE_STALE_SEC:
                rows[index] = task.model_copy(
                    update={"status": "failed", "error": "wake_interrupted", "updated_at": current}
                )
                failed_tasks.append(rows[index])
                settled += 1
                changed = True
                continue
            if task.status != "pending":
                continue
            if task.run_at is None:
                rows[index] = task.model_copy(
                    update={"status": "failed", "error": "task_invalid", "updated_at": current}
                )
                failed_tasks.append(rows[index])
                settled += 1
                changed = True
                continue
            if task.run_at > current:
                continue
            error = timed_task_error(task, current)
            if error is not None:
                rows[index] = task.model_copy(update={"status": "failed", "error": error, "updated_at": current})
                failed_tasks.append(rows[index])
                settled += 1
                changed = True
                continue
            if not claim_wake:
                continue
            if claimed is not None:
                continue
            updated = task.model_copy(update={"status": "running", "updated_at": current})
            rows[index] = updated
            claimed = updated
            settled += 1
            changed = True
        if changed:
            _save_unlocked(path, rows)
        elif read_stable and read_identity is not None:
            _remember_poll_cache(read_identity, _earliest_pending_deadline(rows))
    for failed in failed_tasks:
        _log_ai_task_failure(failed)
    return settled, claimed

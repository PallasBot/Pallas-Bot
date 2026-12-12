from __future__ import annotations

import json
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
_poll_cache: tuple[tuple[str, int, int, int, int, int], int | None] | None = None


def _path() -> Path:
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


def _earliest_pending_reminder(rows: list[TaskRecord]) -> int | None:
    return min(
        (
            task.run_at
            for task in rows
            if task.status == "pending"
            and task.name == "reminder"
            and task.run_at is not None
            and _has_valid_owner(task)
        ),
        default=None,
    )


def _clear_poll_cache() -> None:
    global _poll_cache
    # Store lock is always acquired before the cache lock.
    with _poll_cache_lock:
        _poll_cache = None


def _remember_poll_cache(identity: tuple[str, int, int, int, int, int], due_at: int | None) -> None:
    global _poll_cache
    with _poll_cache_lock:
        _poll_cache = (identity, due_at)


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
    task = TaskRecord(
        task_id=f"task-{uuid.uuid4().hex[:12]}",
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
) -> TaskRecord:
    if not isinstance(text, str):
        raise ValueError("text must be a string")
    normalized_text = text.strip()
    if not 1 <= len(normalized_text) <= 200:
        raise ValueError("text must contain 1 to 200 characters")
    if isinstance(run_at, bool) or not isinstance(run_at, int):
        raise ValueError("run_at must be an integer timestamp")

    now = int(time.time())
    if not now < run_at <= now + 7 * 24 * 60 * 60:
        raise ValueError("run_at must be within the next 7 days")
    return create_task(
        "reminder",
        {"text": normalized_text},
        bot_id=bot_id,
        group_id=group_id,
        user_id=user_id,
        run_at=run_at,
        expires_at=run_at + 24 * 60 * 60,
    )


def list_tasks(*, status: str | None = None) -> list[TaskRecord]:
    with _locked_store() as path:
        rows = _load_unlocked(path)
    return [task for task in rows if status is None or task.status == status]


def get_task(task_id: str, *, owner: tuple[int, int, int] | None = None) -> TaskRecord | None:
    with _locked_store() as path:
        task = next((item for item in _load_unlocked(path) if item.task_id == task_id), None)
        if task is None or (owner is not None and not _owner_matches(task, owner)):
            return None
        return task


def update_task_status(task_id: str, status: str) -> TaskRecord | None:
    if status not in {"pending", "running", "done", "failed", "cancelled"}:
        raise ValueError("invalid task status")
    now = int(time.time())
    with _locked_store() as path:
        rows = _load_unlocked(path)
        for index, task in enumerate(rows):
            if task.task_id == task_id and task.status in {"pending", "running"}:
                if task.name == "reminder" and status == "done":
                    return None
                updated = task.model_copy(update={"status": status, "updated_at": now})
                rows[index] = updated
                _save_unlocked(path, rows)
                return updated
    return None


def cancel_task(task_id: str, *, owner: tuple[int, int, int] | None = None) -> TaskRecord | None:
    now = int(time.time())
    with _locked_store() as path:
        rows = _load_unlocked(path)
        for index, task in enumerate(rows):
            if task.task_id != task_id or task.status not in {"pending", "running"}:
                continue
            if owner is not None and not _owner_matches(task, owner):
                return None
            updated = task.model_copy(update={"status": "cancelled", "updated_at": now})
            rows[index] = updated
            _save_unlocked(path, rows)
            return updated
    return None


def settle_due_reminders(*, now: int | None = None) -> int:
    current = int(time.time()) if now is None else int(now)
    settled = 0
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
            return 0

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
            if (
                task.status != "pending"
                or task.name != "reminder"
                or task.run_at is None
                or task.run_at > current
                or not _has_valid_owner(task)
            ):
                continue
            error = None
            text = task.payload.get("text") if set(task.payload) == {"text"} else None
            if task.expires_at is not None and current >= task.expires_at:
                error = "task_expired"
            elif (
                task.expires_at is None
                or task.expires_at <= task.run_at
                or task.interval_sec != 0
                or task.artifacts
                or not isinstance(text, str)
                or text != text.strip()
                or not 1 <= len(text) <= 200
            ):
                error = "task_invalid"
            if error:
                updated = task.model_copy(update={"status": "failed", "error": error, "updated_at": current})
            else:
                updated = task.model_copy(
                    update={
                        "status": "done",
                        "error": None,
                        "updated_at": current,
                        "artifacts": [Artifact(kind="reminder", content=text, created_at=current)],
                    }
                )
            rows[index] = updated
            settled += 1
            changed = True
        if changed:
            _save_unlocked(path, rows)
        elif read_stable and read_identity is not None:
            _remember_poll_cache(read_identity, _earliest_pending_reminder(rows))
    return settled

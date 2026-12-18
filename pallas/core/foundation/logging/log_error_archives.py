"""日志报错归档文件的共享读写与生命周期维护。"""

from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Literal

from pallas.core.foundation.fs_lock import atomic_write_text, interprocess_file_lock
from pallas.core.foundation.paths import plugin_data_dir

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path

LogArchiveName = Literal["log_errors", "task_errors"]

_ARCHIVE_FILES: dict[LogArchiveName, str] = {
    "log_errors": "log_errors.jsonl",
    "task_errors": "task_errors.jsonl",
}
_MAX_BYTES = 2 * 1024 * 1024
_KEEP_LINES = 300
_LOCK_FILE = ".log_error_archives.lock"
_THREAD_LOCK = threading.Lock()
_MUTATION_LISTENERS: list[Callable[[], None]] = []


def log_archive_dir() -> Path:
    return plugin_data_dir("pb_webui", create=False)


def log_archive_path(name: LogArchiveName, *, create: bool = False) -> Path:
    path = log_archive_dir() / _ARCHIVE_FILES[name]
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    return path


@contextmanager
def _archive_lock() -> Generator[None]:
    log_archive_dir().mkdir(parents=True, exist_ok=True)
    with _THREAD_LOCK, interprocess_file_lock(log_archive_dir() / _LOCK_FILE):
        yield


def register_log_archive_listener(callback: Callable[[], None]) -> None:
    if callback not in _MUTATION_LISTENERS:
        _MUTATION_LISTENERS.append(callback)


def _notify_mutated() -> None:
    for callback in _MUTATION_LISTENERS:
        try:
            callback()
        except Exception:  # noqa: BLE001
            pass


def _trim_archive(path: Path) -> None:
    try:
        if path.stat().st_size <= _MAX_BYTES:
            return
        rows = path.read_text(encoding="utf-8").splitlines()
        atomic_write_text(path, "\n".join(rows[-_KEEP_LINES:]) + ("\n" if rows else ""))
    except OSError:
        pass


def append_log_archive_entry(name: LogArchiveName, entry: dict[str, Any]) -> bool:
    clean = {key: value for key, value in entry.items() if key != "raw_line"}
    line = json.dumps(clean, ensure_ascii=False) + "\n"
    try:
        with _archive_lock():
            path = log_archive_path(name, create=True)
            with path.open("a", encoding="utf-8") as stream:
                stream.write(line)
            _trim_archive(path)
        return True
    except Exception:  # noqa: BLE001
        return False


def read_log_archive_entries(name: LogArchiveName, *, limit: int = 120) -> list[dict[str, Any]]:
    path = log_archive_path(name)
    try:
        rows = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for line in rows[-max(limit * 2, limit, 1) :]:
        try:
            item = json.loads(line)
        except (TypeError, ValueError):
            continue
        if isinstance(item, dict):
            out.append(item)
    return out[-max(1, limit) :]


def clear_log_archive(name: LogArchiveName) -> bool:
    path = log_archive_path(name)
    if not path.exists() and not path.is_symlink():
        return True
    try:
        with _archive_lock():
            path.unlink(missing_ok=True)
    except OSError:
        return False
    _notify_mutated()
    return True


def log_archive_object_stats() -> list[tuple[str, int, int]]:
    stats: list[tuple[str, int, int]] = []
    for name in _ARCHIVE_FILES:
        path = log_archive_path(name)
        try:
            if not path.is_file():
                continue
            raw = path.read_text(encoding="utf-8")
            stats.append((name, sum(1 for line in raw.splitlines() if line.strip()), path.stat().st_size))
        except OSError:
            continue
    return stats


def _load_archive_rows() -> dict[LogArchiveName, list[tuple[str, int]]]:
    loaded: dict[LogArchiveName, list[tuple[str, int]]] = {}
    for name in _ARCHIVE_FILES:
        path = log_archive_path(name)
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            lines = []
        rows: list[tuple[str, int]] = []
        for raw in lines:
            if not raw.strip():
                continue
            try:
                item = json.loads(raw)
                at = int(item.get("at") or 0) if isinstance(item, dict) else 0
            except (TypeError, ValueError):
                at = 0
            rows.append((raw + "\n", at))
        loaded[name] = rows
    return loaded


def _archive_selection(
    rows: dict[LogArchiveName, list[tuple[str, int]]],
    *,
    retention_days: int | None,
    max_bytes: int | None,
    now: float | None = None,
) -> dict[LogArchiveName, set[int]]:
    removed: dict[LogArchiveName, set[int]] = {name: set() for name in _ARCHIVE_FILES}
    if retention_days is not None:
        cutoff = (time.time() if now is None else now) - retention_days * 86400
        for name, items in rows.items():
            for index, (_raw, at) in enumerate(items):
                if at < cutoff:
                    removed[name].add(index)
    if max_bytes is not None:
        total = sum(
            len(raw.encode("utf-8"))
            for name, items in rows.items()
            for index, (raw, _at) in enumerate(items)
            if index not in removed[name]
        )
        if total > max_bytes:
            ordered = sorted(
                (at, name, index)
                for name, items in rows.items()
                for index, (_raw, at) in enumerate(items)
                if index not in removed[name]
            )
            for _at, name, index in ordered:
                if total <= max_bytes:
                    break
                removed[name].add(index)
                total -= len(rows[name][index][0].encode("utf-8"))
    return removed


def preview_log_error_archive_cleanup(*, retention_days: int | None, max_bytes: int | None) -> tuple[int, int]:
    rows = _load_archive_rows()
    removed = _archive_selection(rows, retention_days=retention_days, max_bytes=max_bytes)
    count = sum(len(indexes) for indexes in removed.values())
    size = sum(len(rows[name][index][0].encode("utf-8")) for name, indexes in removed.items() for index in indexes)
    return count, size


def prune_log_error_archive_cleanup(*, retention_days: int | None, max_bytes: int | None) -> tuple[int, int]:
    try:
        with _archive_lock():
            rows = _load_archive_rows()
            removed = _archive_selection(rows, retention_days=retention_days, max_bytes=max_bytes)
            count = 0
            size = 0
            for name, items in rows.items():
                indexes = removed[name]
                if not indexes:
                    continue
                kept = [raw for index, (raw, _at) in enumerate(items) if index not in indexes]
                atomic_write_text(log_archive_path(name, create=True), "".join(kept))
                count += len(indexes)
                size += sum(len(items[index][0].encode("utf-8")) for index in indexes)
        if count:
            _notify_mutated()
        return count, size
    except OSError:
        return 0, 0

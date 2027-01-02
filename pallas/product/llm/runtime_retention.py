"""Calendar-day retention for LLM snapshots, traces, and turn telemetry."""

from __future__ import annotations

import os
import re
import stat
from datetime import date, timedelta
from typing import TYPE_CHECKING

from nonebot import logger

from pallas.core.foundation.fs_lock import try_interprocess_file_lock
from pallas.core.foundation.paths import plugin_data_dir

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

FileSignature = tuple[int, int, int, int, int]

_SNAPSHOT_NAME = re.compile(r"request_snapshots-(\d{4}-\d{2}-\d{2})-v2-[a-zA-Z0-9_-]+\.jsonl")
_TELEMETRY_NAME = re.compile(r"turn_events-(\d{4}-\d{2}-\d{2})-v2-[a-zA-Z0-9_-]+\.jsonl")
_TELEMETRY_REPORT_NAME = re.compile(r"turn_report-(\d{4}-\d{2}-\d{2})-v2\.json")
_TRACE_NAME = re.compile(r"runtime_traces-(\d{4}-\d{2}-\d{2})-v2-[a-zA-Z0-9_-]+\.jsonl")
_DIRECTORY_FLAGS = (
    os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
)


def prune_llm_observability_files(
    *,
    snapshot_root: Path | None = None,
    telemetry_root: Path | None = None,
    trace_root: Path | None = None,
    today: date | None = None,
) -> dict[str, int]:
    """Keep snapshot files for 7 days and telemetry/trace files for 14 days."""
    data_root = plugin_data_dir("pb_webui", create=False)
    snapshot_root = snapshot_root or data_root / "llm_runtime"
    telemetry_root = telemetry_root or data_root / "llm_telemetry"
    trace_root = trace_root or snapshot_root / "runtime_traces" / "v2"
    current_day = today or date.today()
    snapshot_cutoff = current_day - timedelta(days=6)
    telemetry_cutoff = current_day - timedelta(days=13)

    snapshots = _prune_files(
        snapshot_root,
        _SNAPSHOT_NAME,
        snapshot_cutoff,
        lock_name=".shards.lock",
    )
    snapshots += _prune_files(snapshot_root, "request_snapshots.jsonl", snapshot_cutoff, lock_name=".shards.lock")
    versioned_telemetry_root = telemetry_root / "v2"
    telemetry = _prune_files(
        versioned_telemetry_root,
        _TELEMETRY_NAME,
        telemetry_cutoff,
        lock_name=".shards.lock",
    )
    telemetry += _prune_files(
        versioned_telemetry_root,
        _TELEMETRY_REPORT_NAME,
        telemetry_cutoff,
        lock_name=".turn_reports.lock",
    )
    traces = _prune_files(trace_root, _TRACE_NAME, telemetry_cutoff, lock_name=".shards.lock")
    traces += _prune_files(snapshot_root, "runtime_traces.jsonl", telemetry_cutoff, lock_name=".shards.lock")
    return {"snapshots": snapshots, "telemetry": telemetry, "traces": traces}


def _log_skip(path: Path, exc: Exception) -> None:
    logger.warning(
        "LLM observability retention skipped [{}], exception [{}]",
        path.name,
        type(exc).__name__,
    )


def _supports_secure_directory_ops() -> bool:
    if (
        os.name != "posix"
        or not hasattr(os, "O_DIRECTORY")
        or not hasattr(os, "O_NOFOLLOW")
        or os.open not in os.supports_dir_fd
        or os.stat not in os.supports_dir_fd
        or os.stat not in os.supports_follow_symlinks
        or os.unlink not in os.supports_dir_fd
        or os.scandir not in os.supports_fd
    ):
        return False
    try:
        import fcntl  # noqa: F401
    except ImportError:
        return False
    return True


def _open_directory_path(path: Path) -> int:
    absolute_path = path.absolute()
    components: list[str] = []
    for name in absolute_path.parts:
        if name == absolute_path.anchor:
            continue
        if name == "..":
            if components:
                components.pop()
        elif name != ".":
            components.append(name)
    fd = os.open(os.sep, _DIRECTORY_FLAGS)
    try:
        for name in components:
            next_fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        return fd
    except BaseException:
        os.close(fd)
        raise


def _directory_matches_path(path: Path, directory_fd: int) -> bool:
    try:
        current_fd = _open_directory_path(path)
    except OSError:
        return False
    try:
        expected = os.fstat(directory_fd)
        current = os.fstat(current_fd)
        return (expected.st_dev, expected.st_ino) == (current.st_dev, current.st_ino)
    finally:
        os.close(current_fd)


def _file_signature(info: os.stat_result) -> FileSignature:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _unlink_at(name: str, directory_fd: int) -> None:
    os.unlink(name, dir_fd=directory_fd)


def observe_candidates(
    root: Path, directory_fd: int, selector: str | re.Pattern[str], cutoff: date
) -> Iterator[tuple[str, FileSignature]]:
    if isinstance(selector, str):
        names = [selector]
    else:
        try:
            with os.scandir(directory_fd) as entries:
                names = [entry.name for entry in entries]
        except OSError as exc:
            _log_skip(root, exc)
            return
    for name in names:
        try:
            if isinstance(selector, re.Pattern):
                match = selector.fullmatch(name)
                if match is None or date.fromisoformat(match.group(1)) >= cutoff:
                    continue
            observed = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            if not stat.S_ISREG(observed.st_mode):
                raise OSError("not a regular file")
            if isinstance(selector, str) and date.fromtimestamp(observed.st_mtime) >= cutoff:
                continue
        except (FileNotFoundError, ValueError):
            continue
        except (OSError, OverflowError) as exc:
            _log_skip(root / name, exc)
            continue
        yield name, _file_signature(observed)


def _remove_candidate(
    root: Path,
    directory_fd: int,
    name: str,
    observed_signature: FileSignature,
    lock_name: str,
) -> bool | None:
    if not _directory_matches_path(root, directory_fd):
        _log_skip(root, OSError("directory changed after enumeration"))
        return None
    try:
        with try_interprocess_file_lock(lock_name, dir_fd=directory_fd) as acquired:
            if not acquired:
                return False
            if not _directory_matches_path(root, directory_fd):
                _log_skip(root, OSError("directory changed before deletion"))
                return None
            current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            if not stat.S_ISREG(current.st_mode) or _file_signature(current) != observed_signature:
                return False
            if not _directory_matches_path(root, directory_fd):
                _log_skip(root, OSError("directory changed before deletion"))
                return None
            _unlink_at(name, directory_fd)
    except FileNotFoundError:
        return False
    except OSError as exc:
        _log_skip(root / name, exc)
        return False
    return True


def _prune_files(
    root: Path,
    selector: str | re.Pattern[str],
    cutoff: date,
    *,
    lock_name: str,
) -> int:
    if not _supports_secure_directory_ops():
        _log_skip(root, OSError("secure directory operations are unavailable"))
        return 0
    try:
        directory_fd = _open_directory_path(root)
    except FileNotFoundError:
        return 0
    except OSError as exc:
        _log_skip(root, exc)
        return 0

    try:
        if not _directory_matches_path(root, directory_fd):
            _log_skip(root, OSError("directory changed while opening"))
            return 0
        removed = 0
        candidates = list(observe_candidates(root, directory_fd, selector, cutoff))
        for name, observed_signature in candidates:
            result = _remove_candidate(root, directory_fd, name, observed_signature, lock_name)
            if result is None:
                break
            removed += result
        return removed
    finally:
        os.close(directory_fd)

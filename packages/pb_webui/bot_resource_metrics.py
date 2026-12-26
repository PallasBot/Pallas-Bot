"""Bounded local Bot resource measurements, independent of other services."""

from __future__ import annotations

import os
import stat
import threading
import time
from pathlib import Path
from typing import Any

import psutil

from pallas.core.foundation.paths import DATA_ROOT

_DISK_TTL_SECONDS = 60.0
_SCAN_SECONDS = 0.5
_SCAN_ENTRIES = 100_000
_CACHE_LOCK = threading.Lock()
_disk_cache: tuple[tuple[Path, ...], float, dict[str, Any]] | None = None
_disk_scan: threading.Thread | None = None


def bot_process_metrics() -> dict[str, int | float | None]:
    """USS is private resident memory; never sum shared RSS from other processes."""
    result: dict[str, int | float | None] = {"started_at": None, "memory_uss": None}
    try:
        process = psutil.Process()
        result["started_at"] = process.create_time()
    except (OSError, psutil.Error):
        return result
    try:
        uss = getattr(process.memory_full_info(), "uss", None)
        if isinstance(uss, int) and uss >= 0:
            result["memory_uss"] = uss
    except (OSError, psutil.Error, NotImplementedError):
        pass
    return result


def _mount_points() -> tuple[set[Path], tuple[Path, ...]]:
    """Identify common network mounts without opening any data files."""
    try:
        partitions = psutil.disk_partitions(all=True)
    except (OSError, psutil.Error):
        return set(), ()
    remote = tuple(
        Path(part.mountpoint)
        for part in partitions
        if part.fstype.lower() in {"nfs", "nfs4", "cifs", "smb", "smbfs", "9p", "ceph", "afs", "davfs"}
        or part.fstype.lower().startswith(("fuse.sshfs", "fuse.rclone", "fuse.s3fs"))
        or "remote" in part.opts.lower().split(",")
    )
    return {Path(part.mountpoint) for part in partitions}, remote


def _scan_data_roots(
    roots: tuple[Path, ...], disk_root: Path, *, seconds: float = _SCAN_SECONDS, entry_limit: int = _SCAN_ENTRIES
) -> dict[str, Any]:
    """Count regular files once, ignoring links and nested mount devices.

    A configured data directory may be on a separate volume; its size remains
    useful, but cannot be shown as a share of the root filesystem.
    Incomplete scans report the observed size and explicitly mark it partial;
    it is never drawn as a share of the root disk. Platforms without
    allocated-block metadata return logical size.
    """
    started = time.monotonic()
    result: dict[str, Any] = {
        "bytes": None,
        "allocated": False,
        "same_disk": False,
        "complete": False,
        "sampled_at": time.time(),
    }
    seen: set[tuple[int, int]] = set()
    logical = allocated = count = 0
    allocation_known = True
    same_disk = True
    found = False
    complete = True
    mount_points, remote_mounts = _mount_points()
    excluded = [root / "runtimes" for root in roots]
    # Managed AI/runtime directories may live under the Bot data tree, but
    # their models, environments and Redis data are not Bot-owned files.
    ai_root = os.environ.get("PALLAS_AI_ROOT", "").strip()
    if ai_root:
        ai_path = Path(ai_root).expanduser().absolute()
        if any(ai_path != root and ai_path.is_relative_to(root) for root in roots):
            excluded.append(ai_path)

    def check_budget() -> None:
        nonlocal count
        count += 1
        if count > entry_limit or time.monotonic() - started > seconds:
            raise TimeoutError

    def visit(path: Path, info: os.stat_result, device: int, scan_root: Path) -> None:
        nonlocal logical, allocated, allocation_known, same_disk, complete
        check_budget()
        if any(path.is_relative_to(directory) for directory in excluded) or path.name in {".venv", ".git"}:
            return
        if (
            info.st_dev != device
            or (path != scan_root and path in mount_points)
            or any(path.is_relative_to(mount) for mount in remote_mounts)
        ):
            # Don't wander into unrelated or mounted remote filesystems.
            same_disk = False
            complete = False
            return
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & getattr(
            stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0
        ):
            return
        identity = (info.st_dev, info.st_ino)
        if info.st_ino:
            if identity in seen:
                return
            seen.add(identity)
        if stat.S_ISREG(info.st_mode):
            if not info.st_ino and info.st_nlink > 1:
                complete = False
                return
            logical += info.st_size
            blocks = getattr(info, "st_blocks", None)
            if blocks is None or not info.st_ino:
                allocation_known = False
            else:
                allocated += blocks * 512
        elif stat.S_ISDIR(info.st_mode):
            with os.scandir(path) as entries:
                for entry in entries:
                    # Windows DirEntry.stat() can omit device and inode IDs.
                    child = Path(entry.path)
                    child_info = child.lstat() if os.name == "nt" else entry.stat(follow_symlinks=False)
                    visit(child, child_info, device, scan_root)

    try:
        disk_device = disk_root.stat().st_dev
        for root in roots:
            if str(root).startswith(("\\\\", "//")) or any(root.is_relative_to(mount) for mount in remote_mounts):
                complete = False
                continue
            try:
                info = root.lstat()
            except FileNotFoundError:
                continue
            if (
                not stat.S_ISDIR(info.st_mode)
                or root.resolve() != root.absolute()
                or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
            ):
                complete = False
                continue
            found = True
            same_disk &= info.st_dev == disk_device
            visit(root, info, info.st_dev, root)
    except (OSError, RuntimeError):
        complete = False
    if found:
        result.update(
            bytes=allocated if allocation_known else logical,
            allocated=allocation_known,
            same_disk=same_disk,
            complete=complete,
        )
    return result


def _refresh_disk(roots: tuple[Path, ...]) -> None:
    global _disk_cache
    result = _scan_data_roots(roots, Path("/"))
    with _CACHE_LOCK:
        _disk_cache = roots, time.monotonic() + _DISK_TTL_SECONDS, result


def bot_disk_metrics() -> dict[str, Any]:
    """Single-flight background scan; runtime polling never waits for disk IO."""
    global _disk_scan
    configured = os.environ.get("PALLAS_DATA_DIR", "").strip()
    roots = (DATA_ROOT, Path(configured).absolute()) if configured else (DATA_ROOT,)
    with _CACHE_LOCK:
        now = time.monotonic()
        if _disk_cache is not None and _disk_cache[0] == roots and now < _disk_cache[1]:
            return _disk_cache[2]
        if _disk_scan is None or not _disk_scan.is_alive():
            _disk_scan = threading.Thread(target=_refresh_disk, args=(roots,), daemon=True, name="bot-disk-metrics")
            _disk_scan.start()
        # Keep the last complete or partial sample while refreshing it, but
        # don't serve measurements from different roots or indefinitely stale IO.
        if _disk_cache is not None and _disk_cache[0] == roots and now < _disk_cache[1] + _DISK_TTL_SECONDS:
            return _disk_cache[2]
        return {"bytes": None, "pending": True}

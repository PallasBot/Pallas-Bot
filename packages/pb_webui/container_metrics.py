"""Read only the current process's cgroup v2 resource counters."""

from __future__ import annotations

import platform
import threading
import time
from pathlib import Path, PurePosixPath
from typing import Any

import psutil

from pallas.console.cli.ai_supervisor import running_in_docker
from pallas.core.foundation.bot_version import get_bot_image_version, get_runtime_overlay_version

_CGROUP = Path("/sys/fs/cgroup")
_SAMPLE_LOCK = threading.Lock()
_sample: tuple[Path, float, int] | None = None


def read_text(path: Path) -> str:
    try:
        with path.open(encoding="utf-8") as f:
            return f.read(65536).strip()
    except (OSError, UnicodeError):
        return ""


def cgroup_dir(membership: str, mountinfo: str, mount: Path = _CGROUP) -> Path | None:
    """Translate our membership relative to the cgroup2 mount root."""
    member = next((line[3:] for line in membership.splitlines() if line.startswith("0::")), "")
    group = PurePosixPath(member)
    if not group.is_absolute() or ".." in group.parts:
        return None
    for line in mountinfo.splitlines():
        before, sep, after = line.partition(" - ")
        fields = before.split()
        if not sep or not after.startswith("cgroup2 ") or len(fields) < 5 or fields[4] != str(_CGROUP):
            continue
        root = PurePosixPath(fields[3])
        try:
            relative = group.relative_to(root)
            target = (mount / relative).resolve()
            if target.is_relative_to(mount.resolve()) and target.is_dir():
                return target
        except (ValueError, OSError):
            continue
    return None


def nonnegative(raw: str) -> int | None:
    try:
        value = int(raw)
        return value if value >= 0 else None
    except ValueError:
        return None


def cpu_sample(directory: Path, usage: int | None) -> float | None:
    global _sample
    if usage is None:
        return None
    with _SAMPLE_LOCK:
        now = time.monotonic()
        previous = _sample
        _sample = (directory, now, usage)
        if previous is None or previous[0] != directory or usage < previous[2] or now <= previous[1]:
            return None
        return round((usage - previous[2]) / (now - previous[1]) / 1_000_000, 3)


def read_cgroup_metrics(directory: Path) -> dict[str, Any]:
    cpu_max = read_text(directory / "cpu.max").split()
    memory_max = read_text(directory / "memory.max")
    quota = None
    if len(cpu_max) == 2:
        amount, period = map(nonnegative, cpu_max)
        if amount and period:
            quota = amount / period
    usage = next(
        (
            nonnegative(line.split()[1])
            for line in read_text(directory / "cpu.stat").splitlines()
            if line.startswith("usage_usec ") and len(line.split()) == 2
        ),
        None,
    )
    cores = cpu_sample(directory, usage)
    memory_used = nonnegative(read_text(directory / "memory.current"))
    memory_limit = nonnegative(memory_max)
    return {
        "cpu_used_cores": cores,
        "cpu_limit_cores": quota,
        "cpu_unlimited": len(cpu_max) == 2 and cpu_max[0] == "max" and bool(nonnegative(cpu_max[1])),
        "cpu_percent": round(cores / quota * 100, 2) if cores is not None and quota else None,
        "memory_used": memory_used,
        "memory_limit": memory_limit,
        "memory_unlimited": memory_max == "max",
        "memory_percent": round(memory_used / memory_limit * 100, 2)
        if memory_used is not None and memory_limit
        else None,
    }


def docker_runtime_metrics() -> dict[str, Any] | None:
    if not running_in_docker():
        return None
    directory = cgroup_dir(read_text(Path("/proc/self/cgroup")), read_text(Path("/proc/self/mountinfo")))
    started_at = None
    try:
        started_at = psutil.Process().create_time()
    except (OSError, psutil.Error):
        pass
    distro = None
    try:
        info = platform.freedesktop_os_release()
        distro = info.get("PRETTY_NAME") or info.get("NAME")
    except OSError:
        pass
    image = get_bot_image_version()
    return {
        "image_version": image or None,
        "runtime_version": get_runtime_overlay_version() or image or None,
        "os": distro,
        "architecture": platform.machine() or None,
        "started_at": started_at,
        **(
            read_cgroup_metrics(directory)
            if directory is not None
            else {
                "cpu_used_cores": None,
                "cpu_limit_cores": None,
                "cpu_unlimited": False,
                "cpu_percent": None,
                "memory_used": None,
                "memory_limit": None,
                "memory_unlimited": False,
                "memory_percent": None,
            }
        ),
    }

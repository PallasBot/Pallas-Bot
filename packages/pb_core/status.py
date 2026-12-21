"""牛牛核心：进程与版本摘要。"""

from __future__ import annotations

import platform
import re
import time
from pathlib import Path

from pallas.core.foundation.bot_version import get_bot_current_version, get_pallas_bot_version_for_reporting

_PROCESS_STARTED_AT = time.monotonic()
_GIT_DESCRIBE_RE = re.compile(r"^(?P<version>.+)-\d+-g[0-9a-f]{4,40}(?P<dirty>-dirty)?$", re.IGNORECASE)


def running_in_docker() -> bool:
    return Path("/.dockerenv").is_file()


def _format_uptime(elapsed_sec: float) -> str:
    total = max(0, int(elapsed_sec))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, seconds = divmod(rem, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}天")
    if days or hours:
        parts.append(f"{hours}小时")
    if days or hours or minutes:
        parts.append(f"{minutes}分")
    parts.append(f"{seconds}秒")
    return "".join(parts)


def _compact_version(raw: str) -> tuple[str, bool]:
    value = (raw or "").strip()
    match = _GIT_DESCRIBE_RE.match(value)
    if match:
        return match.group("version"), bool(match.group("dirty"))
    if value.lower().endswith("-dirty"):
        return value[:-6], True
    return value, False


def format_runtime_status_text(*, self_id: str | int | None = None) -> str:
    lines: list[str] = ["【牛牛状态】"]
    version, dirty = _compact_version(get_pallas_bot_version_for_reporting())
    lines.append(f"版本：{version or 'unknown'}")

    git_info = get_bot_current_version()
    commit = (git_info.get("commit") or "").strip()
    tag = (git_info.get("tag") or "").strip()
    if commit:
        notes = []
        if dirty:
            notes.append("dirty")
        if tag:
            notes.append(tag)
        suffix = f"（{'，'.join(notes)}）" if notes else ""
        lines.append(f"Git：{commit}{suffix}")

    if self_id is not None and str(self_id).strip():
        lines.append(f"本机 QQ：{self_id}")

    system = platform.system() or "unknown"
    if system == "Linux" and running_in_docker():
        system = "Docker"
    elif system == "Linux":
        try:
            system = platform.freedesktop_os_release().get("NAME") or system
        except OSError:
            pass
    machine = platform.machine() or "unknown"
    machine = {"x86_64": "x64", "aarch64": "ARM64"}.get(machine, machine)
    lines.extend((
        f"运行时长：{_format_uptime(time.monotonic() - _PROCESS_STARTED_AT)}",
        f"系统：{system}_{machine}",
    ))

    return "\n".join(lines)

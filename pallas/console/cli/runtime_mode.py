"""unified Bot 运行态摘要。"""

from __future__ import annotations

from pallas.console.cli.process_util import pid_alive, read_pid_file
from pallas.core.foundation.paths import PROJECT_ROOT

UNIFIED_PID_FILE = PROJECT_ROOT / "data" / "pallas_unified" / "run" / "bot.pid"

__all__ = [
    "UNIFIED_PID_FILE",
    "pid_alive",
    "read_pid_file",
    "runtime_instance_summary",
    "unified_bot_running",
]


def unified_bot_running() -> bool:
    pid = read_pid_file(UNIFIED_PID_FILE)
    return pid is not None and pid_alive(pid)


def runtime_instance_summary() -> dict[str, object]:
    pid = read_pid_file(UNIFIED_PID_FILE)
    running = pid is not None and pid_alive(pid)
    return {
        "mode": "unified",
        "label": "统一运行时（单实例）",
        "running_instances": int(running),
        "instances": [
            {
                "name": "消息实例",
                "kind": "message",
                "running": running,
                "pid": pid,
            }
        ],
    }

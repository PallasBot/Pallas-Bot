"""包装 unified Bot 启停。"""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from collections.abc import Sequence  # noqa: TC003

from pallas.console.cli.unified_lifecycle import run_unified_action
from pallas.core.foundation.config.repo_settings import restart_environment
from pallas.core.foundation.paths import PROJECT_ROOT


def bot_lifecycle_available() -> bool:
    return True


def run_bot_lifecycle(
    action: str,
    *,
    extra_args: Sequence[str] | None = None,
) -> int:
    from pallas.console.cli.source_supervisor import active_session, request_restart
    from pallas.console.cli.source_update import enrolled

    if enrolled(PROJECT_ROOT):
        if not active_session(PROJECT_ROOT):
            print("受管源码部署请使用独立 supervisor 的命令入口。", file=sys.stderr)
            return 1
        if action == "restart":
            return 0 if request_restart(PROJECT_ROOT) else 1
    extra = list(extra_args or ())
    skip_port_sync = action == "restart" or "--skip-port-sync" in extra
    detach = "--detach" in extra
    return run_unified_action(action, skip_port_sync=skip_port_sync, detach=detach)


def restart_after_delay(delay_s: float) -> None:
    time.sleep(delay_s)
    raise SystemExit(run_bot_lifecycle("restart"))


def watch_restart_process(pid: int) -> None:
    from packages.pb_webui.restart_state import clear_restart_requested, restart_runtime_fields
    from pallas.console.cli.process_util import pid_alive

    for _ in range(180):
        time.sleep(1)
        if not restart_runtime_fields()["restarting"]:
            return
        if not pid_alive(pid):
            clear_restart_requested(failed=True)
            return


def schedule_bot_restart(
    *,
    delay_s: float = 2.0,
) -> bool:
    try:
        from packages.pb_webui.api import invalidate_health_snapshot
        from packages.pb_webui.restart_state import mark_restart_requested

        mark_restart_requested()
        invalidate_health_snapshot()
    except Exception:
        pass
    from pallas.console.cli.source_supervisor import request_restart
    from pallas.console.cli.source_update import enrolled

    if enrolled(PROJECT_ROOT):
        if request_restart(PROJECT_ROOT, delay_s):
            return True
        from packages.pb_webui.restart_state import clear_restart_requested

        clear_restart_requested(failed=True)
        return False
    py = f"from pallas.console.cli.bot_process import restart_after_delay; restart_after_delay({delay_s!r})"
    try:
        # spawn_detached 合并父环境，会重新带入已移除的配置键。
        flags = 0
        if sys.platform == "win32":
            flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        pid = subprocess.Popen(  # noqa: S603
            [sys.executable, "-c", py],
            cwd=PROJECT_ROOT,
            env=restart_environment(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=sys.platform != "win32",
            creationflags=flags,
        ).pid
    except OSError:
        from packages.pb_webui.restart_state import clear_restart_requested

        clear_restart_requested(failed=True)
        return False
    threading.Thread(target=watch_restart_process, args=(pid,), daemon=True).start()
    return True

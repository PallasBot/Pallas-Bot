"""包装 unified Bot 启停。"""

from __future__ import annotations

import sys
import time
from collections.abc import Sequence  # noqa: TC003

from pallas.console.cli.process_util import spawn_detached
from pallas.console.cli.unified_lifecycle import run_unified_action
from pallas.core.foundation.paths import PROJECT_ROOT


def bot_lifecycle_available() -> bool:
    return True


def run_bot_lifecycle(
    action: str,
    *,
    extra_args: Sequence[str] | None = None,
) -> int:
    extra = list(extra_args or ())
    skip_port_sync = action == "restart" or "--skip-port-sync" in extra
    detach = "--detach" in extra
    return run_unified_action(action, skip_port_sync=skip_port_sync, detach=detach)


def restart_after_delay(delay_s: float) -> None:
    time.sleep(delay_s)
    raise SystemExit(run_bot_lifecycle("restart"))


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
    py = f"from pallas.console.cli.bot_process import restart_after_delay; restart_after_delay({delay_s!r})"
    try:
        spawn_detached(
            [sys.executable, "-c", py],
            cwd=PROJECT_ROOT,
        )
    except OSError:
        return False
    return True

"""持久化后台任务辅进程启停。"""

from __future__ import annotations

import sys
import time
from contextlib import suppress

from pallas.console.cli.log_paths import WORK_AUX_LOG
from pallas.console.cli.process_util import (
    clear_pid_file,
    pid_alive,
    read_pid_file,
    report_process_stop,
    spawn_detached,
    stop_pid,
    uv_run_python_cmd,
    write_pid_file,
)
from pallas.core.foundation.paths import PROJECT_ROOT

RUN_DIR = PROJECT_ROOT / "data" / "pallas_work" / "run"
PID_FILE = RUN_DIR / "work.pid"
LOG_FILE = WORK_AUX_LOG
LOG_DIR = LOG_FILE.parent
BOOTSTRAP_LOG_FILE = LOG_DIR / "work_bootstrap.log"
BOOTSTRAP_LOG_MAX_BYTES = 5 * 1024 * 1024


def work_aux_should_run() -> bool:
    try:
        from pallas.core.foundation.config.repo_settings import apply_repo_settings_to_environ
        from pallas.core.foundation.db import get_db_backend

        apply_repo_settings_to_environ()
        backend = str(get_db_backend() or "").strip().lower()
        return backend in {"postgresql", "mongodb", "sqlite"}
    except Exception:
        return False


def work_aux_running() -> bool:
    pid = read_pid_file(PID_FILE)
    return pid is not None and pid_alive(pid)


def start_work_aux(*, dry_run: bool = False) -> int:
    from pallas.core.foundation.config.repo_settings import original_repo_env_value

    if not work_aux_should_run():
        print("  · work 辅进程：跳过（需 PostgreSQL / MongoDB / SQLite）")
        return 0
    if work_aux_running():
        print("  · work 辅进程：已在运行")
        return 0
    if dry_run:
        print("  · work 辅进程：将启动（预览）")
        return 0
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    try:
        with suppress(FileNotFoundError):
            if BOOTSTRAP_LOG_FILE.stat().st_size > BOOTSTRAP_LOG_MAX_BYTES:
                BOOTSTRAP_LOG_FILE.replace(BOOTSTRAP_LOG_FILE.with_suffix(".log.1"))
        env = {"PALLAS_BOT_ROLE": "work"}
        if original_repo_env_value("PALLAS_MESSAGE_SCRUB_ENABLED") is None:
            env["PALLAS_WORK_SCRUB_INJECTED"] = "1"
        pid = spawn_detached(
            uv_run_python_cmd("-m", "pallas.core.platform.work_jobs.entrypoint"),
            cwd=PROJECT_ROOT,
            env=env,
            log_path=BOOTSTRAP_LOG_FILE,
        )
    except OSError as err:
        print(f"  · work 辅进程：启动失败 {err}", file=sys.stderr)
        return 1
    write_pid_file(PID_FILE, pid)
    print(f"  · work 辅进程：已启动（业务日志 {LOG_FILE}，启动日志 {BOOTSTRAP_LOG_FILE}）")
    return 0


def stop_work_aux(*, force: bool = False, dry_run: bool = False) -> None:
    if not work_aux_running():
        clear_pid_file(PID_FILE)
        print("  · work 辅进程：未在运行")
        return
    if dry_run:
        print("  · work 辅进程：将停止（预览）")
        return
    pid = read_pid_file(PID_FILE)
    if pid is not None:
        started = time.monotonic()
        stop_pid(pid, timeout_s=15.0, force=force)
        report_process_stop("work", pid, time.monotonic() - started)
    clear_pid_file(PID_FILE)


def print_work_aux_status() -> None:
    if work_aux_running():
        from pallas.core.platform.work_jobs.observability import work_aux_status

        print(f"  · work 辅进程：运行中 pid={read_pid_file(PID_FILE)} 日志 {LOG_FILE}")
        status = work_aux_status()
        if not status["available"]:
            print("    暂无队列心跳，请稍后再查")
        elif status["heartbeat_age_sec"] > 30:
            print(f"    队列状态已超过 {int(status['heartbeat_age_sec'])} 秒未更新，请检查日志")
        else:
            for kind, queue in status.get("queue_by_kind", {}).items():
                if queue["pending"]:
                    print(f"    {kind}：等待 {queue['pending']}，最早入队于 {queue['oldest_pending_age_sec']} 秒前")
    elif work_aux_should_run():
        print("  · work 辅进程：未运行（配置可用但进程不在）")
    else:
        print("  · work 辅进程：不需要（需 PostgreSQL / MongoDB / SQLite）")

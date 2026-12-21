"""单进程 unified 启停（Python 实现，跨平台；替代 run_unified_bot.sh 核心逻辑）。"""

from __future__ import annotations

import argparse
import os
import runpy
import sys
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

from pallas.console.cli.process_util import (
    clear_pid_file,
    pid_alive,
    read_pid_file,
    spawn_detached,
    stop_pid,
    uv_run_python_cmd,
    write_pid_file,
)
from pallas.core.foundation.legacy_shard_process_guard import (
    guard_legacy_shard_processes as detect_legacy_shard_processes,
)
from pallas.core.foundation.paths import PROJECT_ROOT
from pallas.core.platform.shard.registry.sync_unified_protocol_ports import (
    format_unified_sync_user_message,
    resolve_unified_listen_port,
    sync_accounts_ws_urls_unified,
)

RUN_DIR = PROJECT_ROOT / "data" / "pallas_unified" / "run"
LOG_DIR = PROJECT_ROOT / "data" / "pallas_unified" / "logs"
LEGACY_SHARD_RUN_DIR = PROJECT_ROOT / "data" / "pallas_shard" / "run"
ACCOUNTS_JSON = PROJECT_ROOT / "data" / "pallas_protocol" / "accounts.json"
PID_FILE = RUN_DIR / "bot.pid"
LOG_FILE = LOG_DIR / "bot.log"
LOG_RETENTION_DAYS = 14
STARTUP_TIMEOUT_S = 60.0
STARTUP_POLL_INTERVAL_S = 0.25
ENV_PATH = PROJECT_ROOT / ".env"


def start_aux_services() -> int:
    from pallas.console.cli.embedding_aux import start_embed_aux, stop_embed_aux
    from pallas.console.cli.work_aux import start_work_aux

    if start_embed_aux() != 0:
        return 1
    if start_work_aux() == 0:
        return 0
    stop_embed_aux()
    return 1


def stop_aux_services() -> None:
    from concurrent.futures import ThreadPoolExecutor

    from pallas.console.cli.embedding_aux import stop_embed_aux
    from pallas.console.cli.work_aux import stop_work_aux

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(stop_embed_aux), pool.submit(stop_work_aux)]
        for future in futures:
            future.result()


def print_aux_services_status() -> None:
    from pallas.console.cli.embedding_aux import print_embed_aux_status
    from pallas.console.cli.work_aux import print_work_aux_status

    print_embed_aux_status()
    print_work_aux_status()


def is_bot_running() -> bool:
    pid = read_pid_file(PID_FILE)
    return pid is not None and pid_alive(pid)


def guard_legacy_shard_processes() -> bool:
    return detect_legacy_shard_processes(
        repo_root=PROJECT_ROOT,
        run_dir=LEGACY_SHARD_RUN_DIR,
    )


def read_listen_port() -> int:
    raw = os.environ.get("PORT", "").strip()
    if raw.isdigit():
        return int(raw)
    env_path = ENV_PATH if ENV_PATH.is_file() else None
    return resolve_unified_listen_port(env_path=env_path)


def prepare_unified_ports(port: int, *, skip_port_sync: bool) -> int:
    if skip_port_sync or not ACCOUNTS_JSON.is_file():
        return 0
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    backup = RUN_DIR / "accounts.json.pre_sync"
    env_path = ENV_PATH if ENV_PATH.is_file() else None
    try:
        result = sync_accounts_ws_urls_unified(
            ACCOUNTS_JSON,
            env_path=env_path,
            backup_path=backup,
            port=port,
        )
    except (FileNotFoundError, ValueError, OSError) as err:
        print("unified 协议端端口同步失败", file=sys.stderr)
        print(f"  {err}", file=sys.stderr)
        return 1
    if result.changed_count or result.onebot_drift_count:
        msg = format_unified_sync_user_message(result, backup_path=backup)
        for line in msg.splitlines():
            print(f"  {line}")
    return 0


def bot_environment(port: int) -> dict[str, str]:
    return {
        "PALLAS_BOT_ROLE": "unified",
        "PORT": str(port),
    }


def launcher_log_path() -> Path:
    stamp = datetime.now(UTC).strftime("%Y-%m-%d_%H-%M-%S_%f")
    return LOG_DIR / f"bot_{stamp}.log"


def cleanup_launcher_logs() -> None:
    cutoff = time.time() - LOG_RETENTION_DAYS * 24 * 60 * 60
    for path in LOG_DIR.glob("bot_*.log"):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
        except OSError:
            continue


def wait_for_bot_startup(log_path: Path) -> bool | None:
    deadline = time.monotonic() + STARTUP_TIMEOUT_S
    while True:
        try:
            log = log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            log = ""
        if "Application startup failed. Exiting." in log:
            return False
        if "Application startup complete." in log:
            return True
        if not is_bot_running():
            return False
        if time.monotonic() >= deadline:
            return None
        time.sleep(STARTUP_POLL_INTERVAL_S)


def read_startup_version(log_path: Path) -> str:
    """读取本次子进程启动摘要，不用父进程当前 Git 版本冒充。"""
    try:
        with log_path.open(encoding="utf-8", errors="replace") as log:
            for line in log:
                _, marker, tail = line.partition("[初始化] 版本 [")
                if marker:
                    value, closing, _ = tail.partition("]")
                    value = value.strip()
                    if closing and value.isprintable() and value and value.casefold() not in {"unknown", "—"}:
                        return value
    except OSError:
        pass
    return "未取得"


def print_startup_failure(log_path: Path) -> None:
    print(f"unified 启动失败，启动器日志 {log_path}", file=sys.stderr)
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return
    errors = [line for line in lines if "[ERROR" in line and "Traceback" not in line]
    details = errors[:5] if errors else lines[-8:]
    for line in details:
        print(f"  {line}", file=sys.stderr)


def start_bot(*, skip_port_sync: bool = False, detach: bool = False) -> int:
    if guard_legacy_shard_processes():
        return 1
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    if is_bot_running():
        print(f"unified 已在运行 (pid {read_pid_file(PID_FILE)})")
        return start_aux_services()
    port = read_listen_port()
    sync_rc = prepare_unified_ports(port, skip_port_sync=skip_port_sync)
    if sync_rc != 0:
        return sync_rc

    env = bot_environment(port)
    old_env = {key: os.environ.get(key) for key in env}
    os.environ.update(env)
    try:
        if not detach:
            print(f"unified 前台运行 · port {port}")
            print(f"控制台 http://127.0.0.1:{port}/pallas/")
            print("提示：保持当前终端查看实时日志；需后台运行请使用 uv run pallas -d。")
            print("按 Ctrl+C 停止 Bot 与本次自动启动的辅进程。")
            if start_aux_services() != 0:
                return 1
            write_pid_file(PID_FILE, os.getpid())
            from pallas.core.foundation.asgi_runner import (
                clear_process_shutdown_callback,
                register_process_shutdown_callback,
            )

            def cleanup_foreground_runtime() -> None:
                clear_pid_file(PID_FILE)
                stop_aux_services()

            register_process_shutdown_callback(cleanup_foreground_runtime)
            try:
                runpy.run_path(str(PROJECT_ROOT / "bot.py"), run_name="__main__")
            except KeyboardInterrupt:
                print("\nunified 正在停止…")
            finally:
                clear_process_shutdown_callback()
                clear_pid_file(PID_FILE)
                stop_aux_services()
            return 0

        cleanup_launcher_logs()
        cmd = uv_run_python_cmd("bot.py")
        log_path = launcher_log_path()
        try:
            pid = spawn_detached(cmd, cwd=PROJECT_ROOT, env=env, log_path=log_path)
        except OSError as err:
            print(f"unified 启动失败: {err}", file=sys.stderr)
            return 1
        write_pid_file(PID_FILE, pid)
        time.sleep(2)
        if not is_bot_running():
            clear_pid_file(PID_FILE)
            print_startup_failure(log_path)
            return 1
        if start_aux_services() != 0:
            stop_bot()
            return 1

        startup = wait_for_bot_startup(log_path)
        if startup is False:
            stop_bot()
            print_startup_failure(log_path)
            return 1
        if startup is True:
            print(f"unified 已转入后台 · pid {read_pid_file(PID_FILE)} · port {port}")
            print(f"Bot 启动版本 {read_startup_version(log_path)}")
            print(f"控制台 http://127.0.0.1:{port}/pallas/")
            print(f"启动器日志 {log_path}")
        else:
            print(f"unified 仍在后台启动，尚未确认就绪；启动器日志 {log_path}")
        return 0
    finally:
        for key, value in old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def stop_bot() -> int:
    if guard_legacy_shard_processes():
        return 1
    stop_aux_services()
    pid = read_pid_file(PID_FILE)
    if pid is None or not pid_alive(pid):
        clear_pid_file(PID_FILE)
        print("unified 未运行")
        return 0
    stop_pid(pid, timeout_s=30.0)
    clear_pid_file(PID_FILE)
    print("unified 已停止")
    return 0


def status_bot() -> int:
    port = read_listen_port()
    print("Pallas · 统一运行时")
    print(f"  监听端口   {port}")
    if is_bot_running():
        print(f"  消息实例   运行中 · pid {read_pid_file(PID_FILE)}")
        print(f"  控制台     http://127.0.0.1:{port}/pallas/")
    else:
        print("  消息实例   未运行")
    print(f"  业务日志   {PROJECT_ROOT / 'data' / 'bot'}")
    print_aux_services_status()
    print("  更多日志   uv run pallas logs")
    return 0


def observability_bot() -> int:
    if not is_bot_running():
        print("unified 未运行，无法读取 dispatch 指标", file=sys.stderr)
        return 1
    script = PROJECT_ROOT / "scripts" / "ingress_dispatch_status.py"
    if not script.is_file():
        print(f"缺少 {script}", file=sys.stderr)
        return 1
    import subprocess

    proc = subprocess.run(  # noqa: S603
        uv_run_python_cmd(str(script)),
        cwd=str(PROJECT_ROOT),
        check=False,
    )
    return int(proc.returncode or 0)


def run_unified_action(
    action: str,
    *,
    skip_port_sync: bool = False,
    detach: bool = False,
) -> int:
    normalized = (action or "status").strip().lower()
    if normalized == "start":
        return start_bot(skip_port_sync=skip_port_sync, detach=detach)
    if normalized == "stop":
        return stop_bot()
    if normalized == "restart":
        stop_rc = stop_bot()
        if stop_rc != 0:
            return stop_rc
        return start_bot(skip_port_sync=skip_port_sync, detach=detach)
    if normalized == "status":
        return status_bot()
    if normalized == "observability":
        return observability_bot()
    print(
        f"未知动作: {action}（期望 start|stop|restart|status|observability）",
        file=sys.stderr,
    )
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Pallas unified 启停（Python）")
    parser.add_argument(
        "action",
        nargs="?",
        default="status",
        choices=("start", "stop", "restart", "status", "observability"),
    )
    parser.add_argument(
        "--skip-port-sync",
        action="store_true",
        help="启动前不同步协议端 ws_url",
    )
    args = parser.parse_args(argv)
    return run_unified_action(args.action, skip_port_sync=args.skip_port_sync)


if __name__ == "__main__":
    raise SystemExit(main())

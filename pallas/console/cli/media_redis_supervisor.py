"""Graceful stop proof for the dedicated media broker; no host process takeover."""

from __future__ import annotations

import os
import time
from contextlib import nullcontext
from pathlib import Path
from typing import TYPE_CHECKING

import psutil

from pallas.console.cli.ai_supervisor import (
    resolve_ai_listen_port,
    resolve_configured_ai_endpoint,
    running_in_docker,
)
from pallas.console.cli.media_redis_runtime import MediaRedisError, MediaRedisRuntime
from pallas.console.webui.media_install_preflight import listener_check, owned_service_process

if TYPE_CHECKING:
    from pallas.console.cli.media_redis_runtime import MediaRedisConnection

_SERVICES = ("api", "media", "fast")


def _owned_services(root: Path) -> dict[str, psutil.Process]:
    processes: dict[str, psutil.Process] = {}
    for role in _SERVICES:
        path = root / "logs" / f"{role}.pid"
        if not path.exists():
            continue
        try:
            if path.is_symlink():
                raise ValueError
            raw = path.read_text().strip()
            if not raw.isdigit():
                raise ValueError
            proc = psutil.Process(int(raw))
            if proc.status() == psutil.STATUS_ZOMBIE:
                continue
            if not owned_service_process(root, role, proc):
                raise ValueError
            processes[role] = proc
        except psutil.NoSuchProcess:
            continue
        except (OSError, ValueError, psutil.Error):
            raise MediaRedisError("ai_process_ownership_unknown") from None
    return processes


def service_processes(root: Path, role: str, proc: psutil.Process) -> list[psutil.Process]:
    """Include ctl.sh's direct uv launcher for attribution and waiting only."""
    processes = [proc, *proc.children(recursive=True)]
    parent = proc.parent()
    if parent is None or Path(parent.exe()).name != "uv" or parent.cwd() != str(root.resolve()):
        return processes
    args = parent.cmdline()
    command = ["python", "-m", "app.run_api_with_pid"] if role == "api" else ["celery", "-A", "app.core.celery"]
    if args[1:6] != ["run", "--no-sync", *command]:
        return processes
    child_args = proc.cmdline()
    # Celery's console script can have a Python interpreter before its path.
    if child_args[1:] == args[4:] or (
        role != "api" and len(child_args) > 1 and Path(child_args[1]).name == "celery" and child_args[2:] == args[4:]
    ):
        processes.append(parent)
    return processes


def _untracked_ai_processes(root: Path, known: dict[str, psutil.Process]) -> bool:
    """Do not trust PID files alone: include workers' real child process tree."""
    try:
        allowed = {item.pid for role, proc in known.items() for item in service_processes(root, role, proc)}
        for proc in psutil.process_iter(["pid", "uids", "status"]):
            if proc.pid in allowed or proc.pid == os.getpid() or proc.info["status"] == psutil.STATUS_ZOMBIE:
                continue
            # A foreign user cannot be an owned AI service. A reachable foreign
            # listener is checked separately, and broker clients block final stop.
            uids = proc.info.get("uids")
            if uids is not None and uids.effective != os.geteuid():
                continue
            try:
                if proc.cwd() != str(root.resolve()):
                    continue
                args = proc.cmdline()
                if any(
                    "celery" in arg
                    or "uvicorn" in arg
                    or "app.run_api_with_pid" in arg
                    or "ctl.sh" in arg
                    or "ai_bootstrap.sh" in arg
                    for arg in args
                ):
                    return True
            except psutil.NoSuchProcess:
                continue
            except (OSError, psutil.AccessDenied):
                return True
        return False
    except (OSError, psutil.Error):
        return True


def _api_listener_free(root: Path) -> bool:
    row, revision = listener_check(root, resolve_ai_listen_port(root), required=True)
    return row.status == "ok" and len(revision) == 2 and revision[1] == "free"


def ai_quiescent(root: Path) -> bool:
    try:
        return not _owned_services(root) and not _untracked_ai_processes(root, {}) and _api_listener_free(root)
    except (MediaRedisError, OSError):
        return False


def _runtime(root: Path) -> MediaRedisRuntime:
    host, _ = resolve_configured_ai_endpoint(read_only=True)
    return MediaRedisRuntime(root, host=host, docker=running_in_docker())


def _graceful_exit(root: Path, role: str, proc: psutil.Process, *, timeout: float = 20) -> None:
    try:
        if not owned_service_process(root, role, proc):
            raise MediaRedisError("ai_process_ownership_unknown")
        processes = service_processes(root, role, proc)
        proc.terminate()
        _, live = psutil.wait_procs(processes, timeout=timeout)
        if any(item.is_running() and item.status() != psutil.STATUS_ZOMBIE for item in live):
            raise MediaRedisError("ai_graceful_stop_timeout")
    except psutil.NoSuchProcess:
        return
    except psutil.Error:
        raise MediaRedisError("ai_process_ownership_unknown") from None


def stop_managed_media_redis(root: Path, expected: MediaRedisConnection) -> None:
    service = _runtime(root)
    with service.install_lock():
        inspection = service.inspect()
        if inspection.connection != expected or expected.source != "managed":
            raise MediaRedisError("redis_managed_recheck")
        processes = _owned_services(root)
        if _untracked_ai_processes(root, processes):
            raise MediaRedisError("ai_process_ownership_unknown")
        if "api" in processes:
            _graceful_exit(root, "api", processes["api"])
        if not _api_listener_free(root) or "api" in _owned_services(root):
            raise MediaRedisError("ai_not_quiesced")
        if not inspection.running:
            if not ai_quiescent(root):
                raise MediaRedisError("ai_not_quiesced")
            return
        # The API is now unable to accept work. Let current workers finish
        # queued jobs. Unknown Redis shapes and timeouts fail closed.
        deadline = time.monotonic() + 20
        while True:
            state = service._read_state()
            if state is None:
                raise MediaRedisError("redis_managed_recheck")
            with service._client(state) as client:
                service._verify(state, client)
                try:
                    service._verify_drained(client, check_clients=False)
                    break
                except MediaRedisError as exc:
                    if str(exc) not in {"redis_tasks_pending", "redis_gpu_lock_active"} or time.monotonic() >= deadline:
                        raise
            time.sleep(0.5)
        workers = _owned_services(root)
        if "api" in workers or _untracked_ai_processes(root, workers) or not _api_listener_free(root):
            raise MediaRedisError("ai_not_quiesced")
        for role, proc in workers.items():
            _graceful_exit(root, role, proc)
        # Re-evaluate process/port evidence from the host at the actual stop.
        # Runtime itself also verifies identity, persistence, keys and no clients.
        service.stop(quiesced=lambda: ai_quiescent(root))


def rollback_created_redis(root: Path, expected: MediaRedisConnection, *, coordinator_locked: bool = False) -> bool:
    """Never stop a previous/external instance or interrupt an in-flight install."""
    try:
        service = _runtime(root)
        with nullcontext() if coordinator_locked else service.install_lock():
            inspection = service.inspect()
            if inspection.connection != expected or not inspection.running or not ai_quiescent(root):
                return False
            service.stop(quiesced=lambda: ai_quiescent(root))
            return True
    except (MediaRedisError, OSError):
        return False

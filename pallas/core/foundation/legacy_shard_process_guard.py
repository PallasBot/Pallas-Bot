"""Read-only detection of legacy shard processes in this repository."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from pallas.core.foundation.paths import PROJECT_ROOT

_SHARD_ENTRYPOINTS = {
    "bot_hub.py": "hub",
    "bot_worker.py": "worker",
}
_SHARD_MODULES = {
    "pallas.core.platform.hub_process": "hub",
    "pallas.core.platform.worker_process": "worker",
}


class _ProcessInfoUnverifiableError(OSError):
    pass


def _pid_file_pids(run_dir: Path) -> set[int]:
    if not run_dir.is_dir():
        return set()
    paths = [run_dir / "hub.pid", *run_dir.glob("worker-*.pid")]
    pids: set[int] = set()
    for path in paths:
        try:
            value = path.read_bytes().strip()
        except OSError:
            continue
        if value.isdigit() and int(value) > 0:
            pids.add(int(value))
    return pids


def _process_state_from_stat(raw_stat: bytes) -> bytes | None:
    try:
        return raw_stat.rsplit(b") ", 1)[1].split(maxsplit=1)[0]
    except IndexError:
        return None


def _resolve_process_cwd(path: Path) -> Path:
    try:
        return path.resolve(strict=True)
    except (OSError, RuntimeError) as err:
        raise _ProcessInfoUnverifiableError(f"Unable to resolve process cwd [{path}]") from err


def _process_ids() -> set[int]:
    proc_dir = Path("/proc")
    if sys.platform == "linux" and proc_dir.is_dir():
        try:
            return {int(path.name) for path in proc_dir.iterdir() if path.name.isdigit()}
        except OSError:
            pass

    try:
        import psutil
    except ImportError:
        return set()

    pids: set[int] = set()
    try:
        for process in psutil.process_iter(["pid"]):
            try:
                pids.add(int(process.info["pid"]))
            except (psutil.Error, TypeError, ValueError):
                continue
    except psutil.Error:
        return pids
    return pids


def _process_info(pid: int) -> tuple[Path, list[str]] | None:
    if sys.platform == "linux":
        proc_dir = Path("/proc") / str(pid)
        try:
            raw_stat = (proc_dir / "stat").read_bytes()
        except FileNotFoundError:
            return None
        except OSError as err:
            raise _ProcessInfoUnverifiableError(f"Unable to read process stat for pid [{pid}]") from err

        state = _process_state_from_stat(raw_stat)
        if state is None:
            raise _ProcessInfoUnverifiableError(f"Malformed process stat for pid [{pid}]")
        if state in {b"Z", b"X"}:
            return None

        try:
            cwd = _resolve_process_cwd(proc_dir / "cwd")
            raw_cmdline = (proc_dir / "cmdline").read_bytes()
        except _ProcessInfoUnverifiableError:
            raise
        except FileNotFoundError:
            return None
        except OSError as err:
            raise _ProcessInfoUnverifiableError(f"Unable to read process metadata for pid [{pid}]") from err

        argv = [os.fsdecode(part) for part in raw_cmdline.split(b"\0") if part]
        if not argv:
            raise _ProcessInfoUnverifiableError(f"Empty process command line for pid [{pid}]")
        return cwd, argv

    try:
        import psutil
    except ImportError:
        raise _ProcessInfoUnverifiableError("psutil is unavailable for process inspection") from None

    try:
        process = psutil.Process(pid)
        if process.status() == psutil.STATUS_ZOMBIE:
            return None
        cwd = _resolve_process_cwd(Path(process.cwd()))
        argv = [str(value) for value in process.cmdline()]
    except psutil.NoSuchProcess:
        return None
    except (psutil.AccessDenied, _ProcessInfoUnverifiableError) as err:
        raise _ProcessInfoUnverifiableError(f"Unable to inspect process pid [{pid}]") from err
    except (psutil.Error, OSError, TypeError, ValueError) as err:
        raise _ProcessInfoUnverifiableError(f"Unable to inspect process pid [{pid}]") from err
    if not argv:
        raise _ProcessInfoUnverifiableError(f"Empty process command line for pid [{pid}]")
    return cwd, argv


def _shard_process_role(argv: list[str]) -> str | None:
    if not argv:
        return None
    executable = Path(argv[0].replace("\\", "/")).name.lower()
    if not executable.startswith("python") and executable not in {"uv", "uv.exe"}:
        return None

    for index, argument in enumerate(argv[1:], start=1):
        interpreter = Path(argv[index - 1].replace("\\", "/")).name.lower()
        if not interpreter.startswith("python"):
            continue
        script = Path(argument.replace("\\", "/")).name
        if script in _SHARD_ENTRYPOINTS:
            return _SHARD_ENTRYPOINTS[script]
        if argument == "-m" and index + 1 < len(argv):
            role = _SHARD_MODULES.get(argv[index + 1])
            if role is not None:
                return role
    return None


def legacy_shard_processes(
    *,
    repo_root: Path | None = None,
    run_dir: Path | None = None,
) -> list[tuple[str, int]]:
    root = (repo_root or PROJECT_ROOT).resolve(strict=True)
    pid_dir = run_dir or root / "data" / "pallas_shard" / "run"
    pid_file_pids = _pid_file_pids(pid_dir)
    candidate_pids = _process_ids() | pid_file_pids
    found: list[tuple[str, int]] = []
    for pid in sorted(candidate_pids):
        try:
            info = _process_info(pid)
        except (PermissionError, _ProcessInfoUnverifiableError):
            if pid in pid_file_pids:
                found.append(("unverified", pid))
            continue
        if info is None:
            continue
        cwd, argv = info
        if cwd != root:
            continue
        role = _shard_process_role(argv)
        if role is not None:
            found.append((role, pid))
    return found


def guard_legacy_shard_processes(
    *,
    repo_root: Path | None = None,
    run_dir: Path | None = None,
) -> bool:
    running = legacy_shard_processes(repo_root=repo_root, run_dir=run_dir)
    if not running:
        return False

    print(
        "检测到旧分片进程或无法核验的分片 PID，已拒绝操作；请先手动核对进程并完成迁移。",
        file=sys.stderr,
    )
    for role, pid in running:
        if role == "unverified":
            print(f"  pid {pid}: 无法验证 cwd/命令行，可能是旧分片进程", file=sys.stderr)
        else:
            print(f"  {role}: pid {pid}", file=sys.stderr)
    return True

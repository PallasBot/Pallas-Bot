"""Independent, opt-in Linux source deployment supervisor.

Run this file with base Python, not a replaceable virtual environment.
The running supervisor never imports Pallas or the active virtualenv.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import signal
import subprocess
import sys
import time
import urllib.request
import uuid
from pathlib import Path

MANAGED_ENV = "PALLAS_SOURCE_SUPERVISOR"
BOOT_ENV = "PALLAS_SOURCE_BOOT_ID"
PROTOCOL = 1
PID_FILES = (
    "data/pallas_unified/run/bot.pid",
    "data/pallas_work/run/work.pid",
    "data/pallas_embed/run/embed.pid",
)


def state_dir(root: Path) -> Path:
    return root / "data" / "pallas_source_update"


def interpreter(environment: Path) -> Path:
    return environment / "bin" / "python"


def read_state(root: Path) -> dict:
    return json.loads((state_dir(root) / "state.json").read_text(encoding="utf-8"))


def write_state(root: Path, state: dict) -> None:
    path = state_dir(root) / "state.json"
    temp = path.with_name(f".{uuid.uuid4().hex}.tmp")
    try:
        with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as stream:
            json.dump(state, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        temp.replace(path)
        fd = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        temp.unlink(missing_ok=True)


@contextlib.contextmanager
def file_lock(root: Path, name: str):
    import fcntl

    with (state_dir(root) / name).open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def clean_env(environment: Path | None = None) -> dict[str, str]:
    env = dict(os.environ)
    for key in ("VIRTUAL_ENV", "UV_PROJECT", "UV_PROJECT_ENVIRONMENT", "PYTHONHOME", "PYTHONPATH"):
        env.pop(key, None)
    if environment is not None:
        env["VIRTUAL_ENV"] = str(environment)
        env["UV_PROJECT_ENVIRONMENT"] = str(environment)
        env["PATH"] = str(environment / "bin") + os.pathsep + env.get("PATH", "")
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def command(root: Path, *args: str, timeout: int = 60, env: dict | None = None) -> str:
    result = subprocess.run(
        args,
        cwd=root,
        env=env or clean_env(),
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if result.returncode:
        # Don't disclose index URL credentials or plugin install command output.
        raise RuntimeError(f"{args[0]} 执行失败（退出码 {result.returncode}）")
    return result.stdout.strip()


def git(root: Path, *args: str) -> str:
    return command(root, "git", *args)


def package_snapshot(root: Path, environment: Path) -> list[dict]:
    probe = """
import importlib.metadata as m, json
items = [{"name": d.metadata["Name"], "version": d.version,
          "direct": bool(d.read_text("direct_url.json"))} for d in m.distributions()]
print(json.dumps(sorted(items, key=lambda d: (d["name"], d["version"]))))
"""
    return json.loads(command(root, str(interpreter(environment)), "-I", "-c", probe))


def require_clean(root: Path) -> None:
    if git(root, "status", "--porcelain") or git(root, "ls-files", "--unmerged"):
        raise RuntimeError("受管依赖更新要求干净工作树；本地改动请先提交或暂存。")


def process_identity(pid: int) -> str:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
        fields = raw.rsplit(") ", 1)[1].split()
        return "" if fields[0] == "Z" else fields[19]
    except (OSError, IndexError):
        return ""


def pid_live(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # An inaccessible /proc or unrecognized process must not be treated as dead.
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
        return raw.rsplit(") ", 1)[1].split()[0] != "Z"
    except (OSError, IndexError):
        return True


def assert_stopped(root: Path) -> None:
    for name in PID_FILES:
        path = root / name
        if not path.exists():
            continue
        pid = path.read_text().strip()
        if not pid.isdecimal() or pid_live(int(pid)):
            raise RuntimeError(f"仍存在运行中或无法确认的进程记录：{name}；请先手动停止并检查。")


def active_session(root: Path) -> bool:
    if sys.platform != "linux" or not (state_dir(root) / "state.json").is_file():
        return False
    state = read_state(root)
    pid = state.get("supervisor_pid", 0)
    token = state.get("session")
    return (
        isinstance(pid, int)
        and bool(token)
        and os.environ.get(MANAGED_ENV) == token
        and process_identity(pid) == state.get("supervisor_identity")
        and bool(process_identity(pid))
    )


def managed_environment(root: Path, state: dict, key: str = "environment") -> Path:
    candidate = Path(state[key])
    base = state_dir(root) / "environments"
    if candidate != root / ".venv" and candidate.parent != base:
        raise RuntimeError("受管环境路径非法")
    if candidate.is_symlink() or not interpreter(candidate).is_file():
        raise RuntimeError("受管环境不存在")
    return candidate


def request_restart(root: Path, delay: float = 3.0) -> bool:
    if not active_session(root):
        return False
    with file_lock(root, "transaction.lock") as locked:
        if not locked:
            return False
        state = read_state(root)
        if state["phase"] not in {"idle", "prepared"}:
            return False
        state["phase"] = "requested" if state["phase"] == "prepared" else "restart"
        state["restart_at"] = time.time() + delay
        write_state(root, state)
        return True


def child_env(root: Path, state: dict, key: str = "environment") -> dict[str, str]:
    env = clean_env(managed_environment(root, state, key))
    env[MANAGED_ENV] = state["session"]
    env[BOOT_ENV] = state.get("boot_nonce", "")
    return env


def health(root: Path, env: dict, commit: str, child: subprocess.Popen, timeout: float = 90) -> bool:
    python = str(Path(env["VIRTUAL_ENV"]) / "bin/python")
    port = command(
        root,
        python,
        "-c",
        "from pallas.console.cli.unified_lifecycle import read_listen_port; print(read_listen_port())",
        env=env,
    ).splitlines()[-1]
    version = command(root, python, "-c", "from importlib.metadata import version; print(version('nonebot2'))", env=env)
    if not port.isdecimal() or not 0 < int(port) < 65536:
        return False
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + timeout
    consecutive = 0
    while child.poll() is None and time.monotonic() < deadline:
        try:
            with opener.open(f"http://127.0.0.1:{port}/pallas/api/health", timeout=2) as response:
                payload = json.load(response)
            if (
                payload.get("ok")
                and payload.get("pallas_commit") == commit
                and payload.get("nonebot2") == version
                and bool(env.get(BOOT_ENV))
                and payload.get("managed_boot_id") == env[BOOT_ENV]
            ):
                consecutive += 1
                if consecutive >= 3:
                    return True
            else:
                consecutive = 0
        except (OSError, ValueError):
            consecutive = 0
        time.sleep(0.5)
    return False


def start_child(root: Path, state: dict) -> subprocess.Popen:
    assert_stopped(root)
    require_clean(root)
    expected = state["target_commit"] if state["phase"] == "testing" else state["active_commit"]
    if git(root, "rev-parse", "HEAD") != expected:
        raise RuntimeError("启动前 Git 提交已变化，拒绝启动")
    state["boot_nonce"] = uuid.uuid4().hex
    env = child_env(root, state)
    python = str(interpreter(managed_environment(root, state)))
    return subprocess.Popen(
        [python, "-m", "pallas.console.cli.main", "run", "unified", "--skip-port-sync"],
        cwd=root,
        env=env,
        start_new_session=True,
    )


def stop_child(root: Path, child: subprocess.Popen) -> None:
    owned = []
    for name in PID_FILES:
        record = root / name
        if record.exists():
            raw = record.read_text().strip()
            if raw.isdecimal() and pid_live(int(raw)):
                owned.append((int(raw), process_identity(int(raw))))
    if child.poll() is None:
        child.send_signal(signal.SIGINT)
        try:
            child.wait(timeout=60)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Bot 未能正常停止；已停止自动切换，需手动检查 Bot 与辅进程") from exc
    deadline = time.monotonic() + 10
    while any(pid_live(pid) and (not identity or process_identity(pid) == identity) for pid, identity in owned):
        if time.monotonic() > deadline:
            raise RuntimeError("原 Bot/辅进程尚未全部退出，拒绝切换")
        time.sleep(0.25)
    assert_stopped(root)


def rollback(root: Path, state: dict) -> None:
    assert_stopped(root)
    require_clean(root)
    previous = managed_environment(root, state, "previous_environment")
    if package_snapshot(root, previous) != state["previous_packages"]:
        raise RuntimeError("原依赖环境已被外部修改，拒绝自动回退")
    head = git(root, "rev-parse", "HEAD")
    if head not in {state["previous_commit"], state["target_commit"]}:
        raise RuntimeError("提交已被外部修改，拒绝自动回退")
    git(root, "checkout", "--no-overwrite-ignore", "--detach", state["previous_commit"])
    if state.get("previous_branch"):
        try:
            branch_commit = git(root, "rev-parse", "--verify", f"refs/heads/{state['previous_branch']}")
        except RuntimeError:
            branch_commit = ""
        if branch_commit == state["previous_commit"]:
            git(root, "checkout", "--no-overwrite-ignore", state["previous_branch"])
    state["environment"] = state["previous_environment"]
    state["active_commit"] = state["previous_commit"]
    state["phase"] = "rollback_testing"
    state["last_result"] = "rollback_pending"
    write_state(root, state)


def run(root: Path) -> int:
    if sys.platform != "linux" or sys.prefix != sys.base_prefix:
        raise RuntimeError("受管模式仅支持 Linux 独立 Python；不能从 Bot 虚拟环境启动。")
    root = root.resolve()
    directory = state_dir(root)
    directory.mkdir(parents=True, exist_ok=True)
    with file_lock(root, "supervisor.lock") as locked:
        if not locked:
            raise RuntimeError("受管 supervisor 已在运行")
        assert_stopped(root)
        if (directory / "state.json").exists():
            state = read_state(root)
        else:
            state = {
                "phase": "idle",
                "environment": str(root / ".venv"),
                "protocol": PROTOCOL,
                "active_commit": git(root, "rev-parse", "HEAD"),
            }
        if state.get("protocol") != PROTOCOL:
            raise RuntimeError("受管更新协议版本不匹配")
        state.update(
            session=uuid.uuid4().hex, supervisor_pid=os.getpid(), supervisor_identity=process_identity(os.getpid())
        )
        managed_environment(root, state)
        # If the supervisor died after beginning cutover, recover before boot.
        if state["phase"] in {"switching", "testing"}:
            rollback(root, state)
        elif state["phase"] in {"requested", "restart"}:
            state["phase"] = "prepared" if state["phase"] == "requested" else "idle"
        if git(root, "rev-parse", "HEAD") != state["active_commit"]:
            raise RuntimeError("当前提交与受管环境不匹配，拒绝启动。")
        require_clean(root)
        write_state(root, state)
        stopping = False

        def stop(_sig, _frame):
            nonlocal stopping
            stopping = True

        signal.signal(signal.SIGINT, stop)
        signal.signal(signal.SIGTERM, stop)
        child = start_child(root, state)
        try:
            if not health(root, child_env(root, state), state["active_commit"], child):
                raise RuntimeError("初始 Bot 健康检查失败，请检查启动日志")
            if state["phase"] == "rollback_testing":
                state["phase"] = "idle"
                state["last_result"] = "rolled_back"
                write_state(root, state)
            while not stopping:
                if child.poll() is not None:
                    raise RuntimeError("Bot 已意外退出；请检查日志")
                with file_lock(root, "transaction.lock") as locked:
                    if locked:
                        state = read_state(root)
                        if state["phase"] in {"requested", "restart"} and time.time() >= state["restart_at"]:
                            update = state["phase"] == "requested"
                            if update:
                                try:
                                    require_clean(root)
                                    if git(root, "rev-parse", "HEAD") != state["previous_commit"]:
                                        raise RuntimeError("Git 提交已变更，拒绝切换")
                                    previous = managed_environment(root, state)
                                    candidate = managed_environment(root, state, "candidate_environment")
                                    if (
                                        package_snapshot(root, previous) != state["previous_packages"]
                                        or package_snapshot(root, candidate) != state["candidate_packages"]
                                    ):
                                        raise RuntimeError("依赖环境已变更，拒绝切换")
                                except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
                                    print(f"候选已失效：{exc}", file=sys.stderr)
                                    state["phase"] = "idle"
                                    state["last_result"] = "rejected"
                                    write_state(root, state)
                                    continue
                                state["phase"] = "switching"
                                write_state(root, state)
                            stop_child(root, child)
                            if update:
                                try:
                                    require_clean(root)
                                    if git(root, "rev-parse", "HEAD") != state["previous_commit"]:
                                        raise RuntimeError("停机期间 Git 提交已变更，拒绝切换")
                                    git(root, "checkout", "--no-overwrite-ignore", "--detach", state["target_commit"])
                                    state["environment"] = state["candidate_environment"]
                                    state["phase"] = "testing"
                                    write_state(root, state)
                                    child = start_child(root, state)
                                    if not health(root, child_env(root, state), state["target_commit"], child):
                                        raise RuntimeError("候选 Bot 健康或版本检查失败")
                                    state["phase"] = "idle"
                                    state["active_commit"] = state["target_commit"]
                                    state["last_result"] = "activated"
                                    write_state(root, state)
                                except (RuntimeError, OSError, subprocess.SubprocessError, ValueError) as exc:
                                    print(f"候选启动失败，回退：{exc}", file=sys.stderr)
                                    stop_child(root, child)
                                    rollback(root, state)
                                    child = start_child(root, state)
                                    if not health(root, child_env(root, state), state["previous_commit"], child):
                                        raise RuntimeError("旧 Bot 健康检查失败，需人工恢复") from exc
                                    state["phase"] = "idle"
                                    state["last_result"] = "rolled_back"
                                    write_state(root, state)
                            else:
                                state["phase"] = "idle"
                                write_state(root, state)
                                child = start_child(root, state)
                time.sleep(0.25)
        finally:
            stop_child(root, child)
        return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("run", "cli", "status", "cancel"))
    parser.add_argument("args", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    root = Path.cwd().resolve()
    try:
        if args.action == "run":
            return run(root)
        state = read_state(root)
        if args.action == "status":
            print(
                json.dumps(
                    {
                        k: v
                        for k, v in state.items()
                        if k not in {"session", "boot_nonce", "previous_packages", "candidate_packages"}
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
        if args.action == "cancel":
            with file_lock(root, "transaction.lock") as locked:
                if not locked:
                    raise RuntimeError("正在更新，请稍后")
                state = read_state(root)
                if state["phase"] != "prepared":
                    raise RuntimeError("只有尚未请求重启的候选更新可以取消")
                state["phase"] = "idle"
                state["last_result"] = "cancelled"
                write_state(root, state)
                return 0
        if not args.args or args.args[0] not in {"update", "status", "restart"}:
            raise RuntimeError("受管 CLI 仅支持 update、status、restart")
        env = child_env(root, state)
        return subprocess.run(
            [str(interpreter(managed_environment(root, state))), "-m", "pallas.console.cli.main", *args.args],
            cwd=root,
            env=env,
            check=False,
        ).returncode
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        print(f"受管源码更新：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

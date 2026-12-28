"""Real Git, uv candidates and supervisor processes, minimal HTTP Bot fixture."""

import asyncio
import json
import os
import signal
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
import zipfile
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or shutil.which("uv") is None, reason="Linux managed source requires uv"
)


def git(repo, *args):
    return subprocess.check_output(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
        cwd=repo,
        text=True,
        stderr=subprocess.PIPE,
    ).strip()


def write(root, name, data):
    p = root / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(data)


def wheel(directory, name, version, requirement=None):
    normalized = name.replace("-", "_")
    dist = f"{normalized}-{version}.dist-info"
    files = {
        f"{normalized}/__init__.py": "VALUE = 'plugin-kept'\n",
        f"{dist}/METADATA": f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
        + (f"Requires-Dist: {requirement}\n" if requirement else ""),
        f"{dist}/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    files[f"{dist}/RECORD"] = "".join(f"{path},,\n" for path in (*files, f"{dist}/RECORD"))
    with zipfile.ZipFile(directory / f"{normalized}-{version}-py3-none-any.whl", "w") as archive:
        for path, data in files.items():
            archive.writestr(path, data)


async def wait_for(fn, *, timeout=25):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if result := fn():
                return result
        except (OSError, ValueError):
            pass
        await asyncio.sleep(0.1)
    raise AssertionError("supervisor did not reach expected state")


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["activated", "rolled_back", "rejected", "schema_blocked", "crash_recovery"])
async def test_managed_git_update_transaction(tmp_path, monkeypatch, webui_modules, outcome):
    from packages.pb_webui import bot_git_manage as manage
    from packages.pb_webui import manager
    from pallas.console.cli import source_supervisor as supervisor

    wheels = tmp_path / "wheels"
    wheels.mkdir()
    wheel(wheels, "nonebot2", "2.5.0")
    wheel(wheels, "nonebot2", "2.6.0")
    wheel(wheels, "pallas-probe-plugin", "0.1", "nonebot2>=2.4.4")
    monkeypatch.setenv("UV_OFFLINE", "true")
    monkeypatch.setenv("UV_NO_INDEX", "true")
    monkeypatch.setenv("UV_FIND_LINKS", str(wheels))
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-b", "dev")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    write(origin, ".gitignore", "data/\n.venv/\n__pycache__/\nuv.lock\n")
    pyproject = """
[project]
name = "fixture"
version = "0.1.0"
requires-python = ">=3.12"
dependencies = ["nonebot2>=2.4.4"]
[tool.pallas.update]
recommended-nonebot = "2.6.0"
source-supervisor-protocol = 1
"""
    write(origin, "pyproject.toml", pyproject)
    write(origin, "pallas/console/cli/unified_lifecycle.py", f"def read_listen_port(): return {port}\n")
    write(origin, "pallas/console/cli/source_supervisor.py", "# protocol fixture\n")
    write(
        origin,
        "pallas/core/shared/utils/update_preflight.py",
        """
from importlib.metadata import version
def check_runtime(root):
    assert version("nonebot2") == "2.6.0"
    import pallas_probe_plugin
    assert pallas_probe_plugin.VALUE == "plugin-kept"
""",
    )
    server = f"""
import json, os, subprocess
from pathlib import Path
from http.server import BaseHTTPRequestHandler, HTTPServer
from importlib.metadata import version
commit = subprocess.check_output(["git","rev-parse","HEAD"], text=True).strip()
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps({{"ok": True, "pallas_commit": commit,
            "nonebot2": version("nonebot2"), "managed_boot_id": os.environ.get("PALLAS_SOURCE_BOOT_ID")}}).encode())
pid = Path("data/pallas_unified/run/bot.pid")
pid.parent.mkdir(parents=True, exist_ok=True)
pid.write_text(str(os.getpid()))
try:
    HTTPServer(("127.0.0.1", {port}), Handler).serve_forever()
except KeyboardInterrupt:
    pass
finally:
    pid.unlink(missing_ok=True)
"""
    write(origin, "pallas/console/cli/main.py", server)
    git(origin, "add", ".")
    git(origin, "commit", "-m", "old")
    old = git(origin, "rev-parse", "HEAD")
    if outcome == "rolled_back":
        write(origin, "pallas/console/cli/main.py", "raise SystemExit(5)\n")
    else:
        write(origin, "pallas/console/cli/main.py", server + "\n# new\n")
    if outcome == "schema_blocked":
        write(origin, "pallas/core/foundation/db/repository_pg/schema.py", "# migrated")
    git(origin, "add", ".")
    git(origin, "commit", "-m", "new")
    target = git(origin, "rev-parse", "HEAD")
    root = tmp_path / "deployment"
    git(tmp_path, "clone", str(origin), str(root))
    git(root, "checkout", "--detach", old)
    subprocess.run(["uv", "venv", "--python", sys._base_executable, str(root / ".venv")], check=True, cwd=root)
    old_python = root / ".venv/bin/python"
    subprocess.run(
        ["uv", "pip", "install", "--python", str(old_python), "nonebot2==2.5.0", "pallas-probe-plugin==0.1"],
        check=True,
        cwd=root,
    )
    monkeypatch.setattr(manage, "bot_repo_root", lambda: root)
    monkeypatch.setattr(manage, "resolve_bot_upstream_ref", lambda **_: "origin/dev")
    monkeypatch.setattr(manager, "pb_webui_data_dir", lambda: tmp_path)
    command = [sys._base_executable, str(Path(supervisor.__file__).resolve()), "run"]
    with (tmp_path / "supervisor.log").open("w+") as logs:
        process = subprocess.Popen(command, cwd=root, stdout=logs, stderr=logs)
        try:

            def get_health():
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/pallas/api/health", timeout=1) as response:
                    return json.load(response)

            initial = await wait_for(get_health)
            assert initial["pallas_commit"] == old and initial["nonebot2"] == "2.5.0"
            monkeypatch.setenv(supervisor.MANAGED_ENV, supervisor.read_state(root)["session"])
            if outcome == "schema_blocked":
                with pytest.raises(manage.BotGitUpdateError, match="数据库"):
                    await manage.apply_bot_git_target(mode="commit", preferred_branch="dev", target_ref=target)
                assert get_health() == initial
                return
            with supervisor.file_lock(root, "transaction.lock") as locked:
                assert locked
                with pytest.raises(manage.BotGitUpdateError, match="进行中"):
                    await manage.apply_bot_git_target(mode="commit", preferred_branch="dev", target_ref=target)
            result = await manage.apply_bot_git_target(mode="commit", preferred_branch="dev", target_ref=target)
            assert result["source_dependencies"]["status"] == "prepared"
            assert git(root, "rev-parse", "HEAD") == old
            assert get_health() == initial
            if outcome == "crash_recovery":
                # Kill only the fixture supervisor: its Bot remains alive.
                process.kill()
                process.wait(timeout=10)
                duplicate = subprocess.run(command, cwd=root, capture_output=True, timeout=5)
                assert duplicate.returncode != 0
                assert get_health() == initial
                pid_file = root / "data/pallas_unified/run/bot.pid"
                os.kill(int(pid_file.read_text()), signal.SIGINT)
                await wait_for(lambda: not pid_file.exists())

                # Emulate interruption after Git and environment selection, before health confirmation.
                interrupted = supervisor.read_state(root)
                git(root, "checkout", "--detach", target)
                interrupted["environment"] = interrupted["candidate_environment"]
                interrupted["phase"] = "testing"
                supervisor.write_state(root, interrupted)
                process = subprocess.Popen(command, cwd=root, stdout=logs, stderr=logs)
                await wait_for(lambda: supervisor.read_state(root).get("last_result") == "rolled_back")
                assert get_health()["pallas_commit"] == old
                assert get_health()["nonebot2"] == "2.5.0"
                return
            if outcome == "rejected":
                write(root, "untracked.txt", "must not be deleted")
            assert supervisor.request_restart(root, delay=0)
            await wait_for(lambda: supervisor.read_state(root).get("last_result") == outcome)
            final = await wait_for(get_health)
            assert final["pallas_commit"] == (target if outcome == "activated" else old)
            assert final["nonebot2"] == ("2.6.0" if outcome == "activated" else "2.5.0")
            assert (
                subprocess.check_output(
                    [str(old_python), "-c", "from importlib.metadata import version; print(version('nonebot2'))"],
                    text=True,
                ).strip()
                == "2.5.0"
            )
            if outcome == "rejected":
                assert (root / "untracked.txt").read_text() == "must not be deleted"
        finally:
            process.terminate()
            try:
                process.wait(timeout=70)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            logs.seek(0)
            print(logs.read())

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

from pallas.console.cli.shard_guard import kill_script_orphans, repo_python_script_pids


def _write_fake_module_root(root: Path, module_name: str) -> None:
    module = root.joinpath(*module_name.split(".")).with_suffix(".py")
    module.parent.mkdir(parents=True, exist_ok=True)
    module.write_text("import time\nwhile True:\n    time.sleep(1)\n", encoding="utf-8")
    for package in (root / "pallas", root / "pallas" / "core", root / "pallas" / "core" / "platform"):
        (package / "__init__.py").touch()


def test_module_process_guard_matches_module_and_scopes_by_repo_cwd(tmp_path: Path) -> None:
    repo_root = tmp_path / "pallas-one"
    other_root = tmp_path / "pallas-two"
    repo_root.mkdir()
    other_root.mkdir()
    for script_name, module_name in (
        ("bot_hub.py", "pallas.core.platform.hub_process"),
        ("bot_worker.py", "pallas.core.platform.worker_process"),
    ):
        _write_fake_module_root(repo_root, module_name)
        _write_fake_module_root(other_root, module_name)
        repo_process = subprocess.Popen([sys.executable, "-m", module_name], cwd=repo_root)
        other_process = subprocess.Popen([sys.executable, "-m", module_name], cwd=other_root)
        try:
            time.sleep(0.2)
            pids = repo_python_script_pids(repo_root, script_name)

            assert repo_process.pid in pids
            assert other_process.pid not in pids
        finally:
            repo_process.kill()
            other_process.kill()
            repo_process.wait(timeout=5)
            other_process.wait(timeout=5)


def test_module_process_guard_stops_new_entrypoint(tmp_path: Path) -> None:
    module_name = "pallas.core.platform.hub_process"
    _write_fake_module_root(tmp_path, module_name)
    process = subprocess.Popen([sys.executable, "-m", module_name], cwd=tmp_path)
    try:
        time.sleep(0.2)
        kill_script_orphans(tmp_path, "bot_hub.py")
        process.wait(timeout=5)

        assert process.returncode is not None
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


def test_shard_shell_starts_package_modules() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    source = (repo_root / "scripts" / "lib" / "shard_lib.sh").read_text(encoding="utf-8")

    assert '"${START_CMD[@]}" -m pallas.core.platform.hub_process' in source
    assert source.count('"${START_CMD[@]}" -m pallas.core.platform.worker_process') == 4

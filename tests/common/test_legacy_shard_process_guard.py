from __future__ import annotations

import subprocess
import sys
from typing import TYPE_CHECKING

import pytest

from pallas.console.cli import unified_lifecycle
from pallas.core.foundation import legacy_shard_process_guard
from pallas.core.foundation.legacy_shard_process_guard import _shard_process_role

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path


@pytest.fixture
def python_process_factory() -> Iterator[Callable[..., subprocess.Popen[bytes]]]:
    processes: list[subprocess.Popen[bytes]] = []

    def start(cwd: Path, *args: str) -> subprocess.Popen[bytes]:
        process = subprocess.Popen(
            [sys.executable, *args],
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        processes.append(process)
        return process

    yield start

    for process in processes:
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


def configure_guard(monkeypatch: pytest.MonkeyPatch, repo_root: Path) -> Path:
    run_dir = repo_root / "data" / "pallas_shard" / "run"
    monkeypatch.setattr(unified_lifecycle, "PROJECT_ROOT", repo_root, raising=False)
    monkeypatch.setattr(unified_lifecycle, "LEGACY_SHARD_RUN_DIR", run_dir)
    return run_dir


def write_sleeper(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("import time\nwhile True:\n    time.sleep(1)\n", encoding="utf-8")


@pytest.mark.parametrize("script_name", ["bot_hub.py", "bot_worker.py"])
def test_guard_finds_process_without_pid_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    python_process_factory: Callable[..., subprocess.Popen[bytes]],
    script_name: str,
) -> None:
    run_dir = configure_guard(monkeypatch, tmp_path)
    write_sleeper(tmp_path / script_name)
    process = python_process_factory(tmp_path, script_name)

    assert unified_lifecycle.guard_legacy_shard_processes() is True
    assert process.poll() is None
    assert not run_dir.exists()


def test_guard_finds_worker_with_corrupt_pid_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    python_process_factory: Callable[..., subprocess.Popen[bytes]],
) -> None:
    run_dir = configure_guard(monkeypatch, tmp_path)
    run_dir.mkdir(parents=True)
    (run_dir / "worker-0.pid").write_text("not-a-pid\n", encoding="utf-8")
    write_sleeper(tmp_path / "bot_worker.py")
    process = python_process_factory(tmp_path, "bot_worker.py")

    assert unified_lifecycle.guard_legacy_shard_processes() is True
    assert process.poll() is None


def test_guard_finds_child_when_shard_pid_file_points_to_exited_launcher(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    python_process_factory: Callable[..., subprocess.Popen[bytes]],
) -> None:
    run_dir = configure_guard(monkeypatch, tmp_path)
    run_dir.mkdir(parents=True)
    exited_launcher = python_process_factory(tmp_path, "-c", "pass")
    exited_launcher.wait(timeout=5)
    (run_dir / "hub.pid").write_text(f"{exited_launcher.pid}\n", encoding="utf-8")
    write_sleeper(tmp_path / "bot_worker.py")
    worker = python_process_factory(tmp_path, "bot_worker.py")

    assert unified_lifecycle.guard_legacy_shard_processes() is True
    assert worker.poll() is None


@pytest.mark.parametrize("pid_filename", ["worker-test.pid", "worker-test2.pid"])
def test_guard_does_not_exclude_test_workers(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    python_process_factory: Callable[..., subprocess.Popen[bytes]],
    pid_filename: str,
) -> None:
    run_dir = configure_guard(monkeypatch, tmp_path)
    run_dir.mkdir(parents=True)
    write_sleeper(tmp_path / "bot_worker.py")
    process = python_process_factory(tmp_path, "bot_worker.py", "--test")
    (run_dir / pid_filename).write_text(f"{process.pid}\n", encoding="utf-8")

    assert unified_lifecycle.guard_legacy_shard_processes() is True
    assert process.poll() is None


@pytest.mark.parametrize("pid_filename", ["worker-test.pid", "worker-test2.pid"])
def test_pid_file_scan_includes_test_workers(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    pid_filename: str,
) -> None:
    run_dir = tmp_path / "data" / "pallas_shard" / "run"
    run_dir.mkdir(parents=True)
    (run_dir / pid_filename).write_text("7333\n", encoding="utf-8")
    monkeypatch.setattr(legacy_shard_process_guard, "_process_ids", lambda: set())
    monkeypatch.setattr(
        legacy_shard_process_guard,
        "_process_info",
        lambda _pid: (tmp_path, [sys.executable, "bot_worker.py"]),
    )

    assert legacy_shard_process_guard.legacy_shard_processes(
        repo_root=tmp_path,
        run_dir=run_dir,
    ) == [("worker", 7333)]


def test_guard_conservatively_refuses_pid_file_process_with_unreadable_metadata(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_dir = tmp_path / "data" / "pallas_shard" / "run"
    run_dir.mkdir(parents=True)
    (run_dir / "worker-0.pid").write_text("7334\n", encoding="utf-8")
    monkeypatch.setattr(legacy_shard_process_guard, "_process_ids", lambda: set())

    def unreadable(_pid: int) -> None:
        raise PermissionError("permission denied")

    monkeypatch.setattr(legacy_shard_process_guard, "_process_info", unreadable)

    assert legacy_shard_process_guard.guard_legacy_shard_processes(
        repo_root=tmp_path,
        run_dir=run_dir,
    )
    error = capsys.readouterr().err
    assert "7334" in error
    assert "无法验证" in error


def test_pid_file_with_invalid_utf8_is_ignored_without_crashing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    run_dir = tmp_path / "data" / "pallas_shard" / "run"
    run_dir.mkdir(parents=True)
    (run_dir / "worker-0.pid").write_bytes(b"\xff\xfe\n")
    monkeypatch.setattr(legacy_shard_process_guard, "_process_ids", lambda: set())

    assert not legacy_shard_process_guard.guard_legacy_shard_processes(
        repo_root=tmp_path,
        run_dir=run_dir,
    )


def test_linux_process_state_parser_accepts_invalid_utf8_process_names() -> None:
    stat = b"7335 (worker ) \xff) S 1 2 3\n"

    assert legacy_shard_process_guard._process_state_from_stat(stat) == b"S"


def test_process_cwd_resolution_rejects_unresolved_paths(tmp_path: Path) -> None:
    with pytest.raises(legacy_shard_process_guard._ProcessInfoUnverifiableError):
        legacy_shard_process_guard._resolve_process_cwd(tmp_path / "missing")


def test_guard_ignores_reused_pid_owned_by_unrelated_process(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    python_process_factory: Callable[..., subprocess.Popen[bytes]],
) -> None:
    run_dir = configure_guard(monkeypatch, tmp_path)
    run_dir.mkdir(parents=True)
    write_sleeper(tmp_path / "unrelated.py")
    process = python_process_factory(tmp_path, "unrelated.py")
    (run_dir / "hub.pid").write_text(f"{process.pid}\n", encoding="utf-8")

    assert unified_lifecycle.guard_legacy_shard_processes() is False
    assert process.poll() is None


def test_guard_requires_process_cwd_to_match_repo(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    python_process_factory: Callable[..., subprocess.Popen[bytes]],
) -> None:
    repo_root = tmp_path / "repo"
    other_root = tmp_path / "other"
    run_dir = configure_guard(monkeypatch, repo_root)
    run_dir.mkdir(parents=True)
    write_sleeper(other_root / "bot_worker.py")
    process = python_process_factory(other_root, "bot_worker.py")
    (run_dir / "hub.pid").write_text(f"{process.pid}\n", encoding="utf-8")

    assert unified_lifecycle.guard_legacy_shard_processes() is False
    assert process.poll() is None


def test_guard_finds_module_worker_without_pid_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    python_process_factory: Callable[..., subprocess.Popen[bytes]],
) -> None:
    configure_guard(monkeypatch, tmp_path)
    module = tmp_path / "pallas" / "core" / "platform" / "worker_process.py"
    module.parent.mkdir(parents=True)
    for package in (
        tmp_path / "pallas",
        tmp_path / "pallas" / "core",
        tmp_path / "pallas" / "core" / "platform",
    ):
        (package / "__init__.py").write_text("", encoding="utf-8")
    write_sleeper(module)
    process = python_process_factory(
        tmp_path,
        "-m",
        "pallas.core.platform.worker_process",
    )

    assert unified_lifecycle.guard_legacy_shard_processes() is True
    assert process.poll() is None


@pytest.mark.parametrize(
    ("argv", "role"),
    [
        (["/usr/bin/python3", "bot_worker.py"], "worker"),
        (["/usr/bin/uv", "run", "--no-sync", "python", "bot_worker.py"], "worker"),
        (["python", "-m", "pallas.core.platform.hub_process"], "hub"),
        (["/usr/bin/bash", "-c", "python bot_worker.py"], None),
        (["python", "-c", "pass", "bot_worker.py"], None),
    ],
)
def test_shard_process_role_requires_an_exact_python_invocation(
    argv: list[str],
    role: str | None,
) -> None:
    assert _shard_process_role(argv) == role

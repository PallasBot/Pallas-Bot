from __future__ import annotations

from typing import TYPE_CHECKING

from pallas.console.cli import process_util, runtime_mode
from pallas.console.cli.runtime_mode import read_pid_file

if TYPE_CHECKING:
    from pathlib import Path


def test_read_pid_file_missing(tmp_path: Path):
    assert read_pid_file(tmp_path / "missing.pid") is None


def test_pid_alive_compatibility_export():
    assert "pid_alive" in runtime_mode.__all__
    assert runtime_mode.pid_alive is process_util.pid_alive


def test_runtime_summary_ignores_sharding_environment(monkeypatch, tmp_path: Path):
    unified_pid = tmp_path / "unified.pid"
    monkeypatch.setattr(runtime_mode, "UNIFIED_PID_FILE", unified_pid)
    monkeypatch.setattr(runtime_mode, "pid_alive", lambda _pid: False)
    monkeypatch.setenv("PALLAS_SHARD_ENABLED", "true")

    summary = runtime_mode.runtime_instance_summary()

    assert summary["mode"] == "unified"
    assert summary["label"] == "统一运行时（单实例）"
    assert summary["running_instances"] == 0
    assert [item["kind"] for item in summary["instances"]] == ["message"]

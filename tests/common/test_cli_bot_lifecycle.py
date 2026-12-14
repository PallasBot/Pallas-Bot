from __future__ import annotations

import os
from typing import TYPE_CHECKING

import pytest

from pallas.console.cli import bot_process, process_util, unified_lifecycle
from pallas.console.cli.main import build_parser

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture(autouse=True)
def no_legacy_shard_process_scan(monkeypatch):
    monkeypatch.setattr(unified_lifecycle, "guard_legacy_shard_processes", lambda: False)


def test_pid_alive_zero():
    assert process_util.pid_alive(0) is False


def test_pid_alive_current_process():
    assert process_util.pid_alive(os.getpid()) is True


def test_read_write_pid_file(tmp_path: Path):
    path = tmp_path / "bot.pid"
    assert process_util.read_pid_file(path) is None
    process_util.write_pid_file(path, 12345)
    assert process_util.read_pid_file(path) == 12345
    process_util.clear_pid_file(path)
    assert process_util.read_pid_file(path) is None


def test_bash_missing_message_mentions_uv_run_pallas():
    msg = process_util.bash_missing_message(purpose="测试")
    assert "测试" in msg
    assert "bash" in msg.lower()


def test_run_bot_lifecycle_unified_delegates(monkeypatch):
    called: dict[str, object] = {}

    def fake_run(action: str, *, skip_port_sync: bool = False, detach: bool = False) -> int:
        called["action"] = action
        called["skip"] = skip_port_sync
        called["detach"] = detach
        return 0

    monkeypatch.setattr(bot_process, "run_unified_action", fake_run)
    assert bot_process.run_bot_lifecycle("start", extra_args=["--skip-port-sync"]) == 0
    assert called == {"action": "start", "skip": True, "detach": False}


def test_run_bot_lifecycle_unified_restart_skips_port_sync_by_default(monkeypatch):
    called: dict[str, object] = {}

    def fake_run(action: str, *, skip_port_sync: bool = False, detach: bool = False) -> int:
        called["action"] = action
        called["skip"] = skip_port_sync
        called["detach"] = detach
        return 0

    monkeypatch.setattr(bot_process, "run_unified_action", fake_run)

    assert bot_process.run_bot_lifecycle("restart") == 0
    assert called == {"action": "restart", "skip": True, "detach": False}


def test_run_bot_lifecycle_unified_restart_forwards_detach(monkeypatch):
    called: dict[str, object] = {}

    def fake_run(action: str, *, skip_port_sync: bool = False, detach: bool = False) -> int:
        called["action"] = action
        called["skip"] = skip_port_sync
        called["detach"] = detach
        return 0

    monkeypatch.setattr(bot_process, "run_unified_action", fake_run)

    assert bot_process.run_bot_lifecycle("restart", extra_args=["--detach"]) == 0
    assert called == {"action": "restart", "skip": True, "detach": True}


def test_run_bot_lifecycle_unified_start_keeps_port_sync_default(monkeypatch):
    called: dict[str, object] = {}

    def fake_run(action: str, *, skip_port_sync: bool = False, detach: bool = False) -> int:
        called["action"] = action
        called["skip"] = skip_port_sync
        called["detach"] = detach
        return 0

    monkeypatch.setattr(bot_process, "run_unified_action", fake_run)

    assert bot_process.run_bot_lifecycle("start") == 0
    assert called == {"action": "start", "skip": False, "detach": False}


def test_schedule_bot_restart_uses_python_not_bash(monkeypatch):
    spawned: list[list[str]] = []

    def fake_spawn(cmd, *, cwd, env=None, log_path=None):
        spawned.append(list(cmd))
        return 1

    monkeypatch.setattr(bot_process, "spawn_detached", fake_spawn)
    assert bot_process.schedule_bot_restart(delay_s=0.1) is True
    assert len(spawned) == 1
    assert "-c" in spawned[0]
    assert "restart_after_delay" in spawned[0][-1]


def test_unified_status_prints(monkeypatch, capsys):
    monkeypatch.setattr(unified_lifecycle, "read_listen_port", lambda: 8088)
    monkeypatch.setattr(unified_lifecycle, "is_bot_running", lambda: False)
    assert unified_lifecycle.status_bot() == 0
    out = capsys.readouterr().out
    assert "未运行" in out
    assert "8088" in out
    assert "统一运行时" in out
    assert "消息实例" in out


def test_run_parser_accepts_detach_flag():
    args = build_parser().parse_args(["run", "unified", "-d"])
    assert args.detach is True


@pytest.mark.parametrize(
    "argv",
    [
        ["run", "shard"],
        ["restart", "--mode", "shard"],
        ["logs", "--mode", "shard"],
    ],
)
def test_cli_rejects_sharding_lifecycle(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        build_parser().parse_args(argv)

    assert exc_info.value.code == 2


def test_restart_parser_accepts_detach_flag():
    args = build_parser().parse_args(["restart", "-d"])
    assert args.detach is True


def test_unified_restart_starts_detached(monkeypatch):
    calls: list[object] = []
    monkeypatch.setattr(unified_lifecycle, "stop_bot", lambda: calls.append("stop") or 0)
    monkeypatch.setattr(
        unified_lifecycle,
        "start_bot",
        lambda *, skip_port_sync=False, detach=False: calls.append((skip_port_sync, detach)) or 0,
    )

    assert unified_lifecycle.run_unified_action("restart", detach=True) == 0
    assert calls == ["stop", (False, True)]


def test_run_without_mode_uses_unified_lifecycle(monkeypatch):
    from pallas.console.cli.commands import lifecycle

    calls: list[tuple[str, list[str] | None]] = []
    monkeypatch.setattr(
        lifecycle,
        "run_bot_lifecycle",
        lambda action, *, extra_args=None: calls.append((action, list(extra_args) if extra_args else None)) or 0,
    )

    args = build_parser().parse_args(["run"])
    assert args.handler(args) == 0
    assert calls == [("start", None)]


def test_unified_start_when_already_running(monkeypatch, tmp_path: Path, capsys):
    monkeypatch.setattr(unified_lifecycle, "RUN_DIR", tmp_path / "run")
    monkeypatch.setattr(unified_lifecycle, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(unified_lifecycle, "is_bot_running", lambda: True)
    monkeypatch.setattr(unified_lifecycle, "read_pid_file", lambda _p: 42)
    assert unified_lifecycle.start_bot() == 0
    assert "已在运行" in capsys.readouterr().out


def test_start_refuses_live_legacy_shard_before_side_effects(monkeypatch, tmp_path: Path):
    shard_run_dir = tmp_path / "pallas_shard" / "run"
    shard_run_dir.mkdir(parents=True)
    (shard_run_dir / "hub.pid").write_text("7331\n", encoding="utf-8")
    unified_run_dir = tmp_path / "pallas_unified" / "run"
    unified_log_dir = tmp_path / "pallas_unified" / "logs"
    effects: list[str] = []
    guard_calls: list[bool] = []
    running = {"value": False}

    def spawn(*_args, **_kwargs):
        running["value"] = True
        return 9001

    monkeypatch.setattr(unified_lifecycle, "LEGACY_SHARD_RUN_DIR", shard_run_dir, raising=False)
    monkeypatch.setattr(unified_lifecycle, "RUN_DIR", unified_run_dir)
    monkeypatch.setattr(unified_lifecycle, "LOG_DIR", unified_log_dir)
    monkeypatch.setattr(unified_lifecycle, "PID_FILE", unified_run_dir / "bot.pid")
    monkeypatch.setattr(
        unified_lifecycle,
        "guard_legacy_shard_processes",
        lambda: guard_calls.append(True) or True,
    )
    monkeypatch.setattr(unified_lifecycle, "is_bot_running", lambda: running["value"])
    monkeypatch.setattr(unified_lifecycle, "read_listen_port", lambda: 9090)
    monkeypatch.setattr(
        unified_lifecycle,
        "prepare_unified_ports",
        lambda *_args, **_kwargs: effects.append("sync") or 0,
    )
    monkeypatch.setattr(unified_lifecycle, "start_aux_services", lambda: effects.append("aux") or 0)
    monkeypatch.setattr(unified_lifecycle, "cleanup_launcher_logs", lambda: None)
    monkeypatch.setattr(unified_lifecycle, "launcher_log_path", lambda: tmp_path / "bot.log")
    monkeypatch.setattr(unified_lifecycle, "spawn_detached", spawn)
    monkeypatch.setattr(unified_lifecycle.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(unified_lifecycle, "wait_for_bot_startup", lambda _path: True)

    assert unified_lifecycle.start_bot(detach=True) == 1
    assert guard_calls == [True]
    assert effects == []
    assert not unified_run_dir.exists()
    assert not unified_log_dir.exists()


def test_stop_refuses_live_legacy_worker_without_stopping_aux_or_process(
    monkeypatch,
    tmp_path: Path,
):
    shard_run_dir = tmp_path / "pallas_shard" / "run"
    shard_run_dir.mkdir(parents=True)
    (shard_run_dir / "worker-0.pid").write_text("7332\n", encoding="utf-8")
    effects: list[str] = []
    guard_calls: list[bool] = []

    monkeypatch.setattr(unified_lifecycle, "LEGACY_SHARD_RUN_DIR", shard_run_dir, raising=False)
    monkeypatch.setattr(unified_lifecycle, "PID_FILE", tmp_path / "bot.pid")
    monkeypatch.setattr(
        unified_lifecycle,
        "guard_legacy_shard_processes",
        lambda: guard_calls.append(True) or True,
    )
    monkeypatch.setattr(unified_lifecycle, "stop_aux_services", lambda: effects.append("aux"))
    monkeypatch.setattr(unified_lifecycle, "stop_pid", lambda *_args, **_kwargs: effects.append("pid"))
    monkeypatch.setattr(unified_lifecycle, "clear_pid_file", lambda *_args: effects.append("clear"))

    assert unified_lifecycle.stop_bot() == 1
    assert guard_calls == [True]
    assert effects == []


def test_restart_does_not_start_when_stop_refuses_legacy_shard(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(unified_lifecycle, "stop_bot", lambda: calls.append("stop") or 1)
    monkeypatch.setattr(unified_lifecycle, "start_bot", lambda **_kwargs: calls.append("start") or 0)

    assert unified_lifecycle.run_unified_action("restart") == 1
    assert calls == ["stop"]


def test_unified_foreground_runs_bot_in_current_process(monkeypatch, tmp_path: Path, capsys):
    monkeypatch.setattr(unified_lifecycle, "RUN_DIR", tmp_path / "run")
    monkeypatch.setattr(unified_lifecycle, "PID_FILE", tmp_path / "run" / "bot.pid")
    monkeypatch.setattr(unified_lifecycle, "ACCOUNTS_JSON", tmp_path / "missing.json")
    monkeypatch.setattr(unified_lifecycle, "read_listen_port", lambda: 9090)
    monkeypatch.setattr(unified_lifecycle, "prepare_unified_ports", lambda port, *, skip_port_sync: 0)
    monkeypatch.setattr(unified_lifecycle, "is_bot_running", lambda: False)
    monkeypatch.setattr(unified_lifecycle, "start_aux_services", lambda: 0)
    stopped: list[bool] = []
    monkeypatch.setattr(unified_lifecycle, "stop_aux_services", lambda: stopped.append(True))
    executed: list[str] = []
    monkeypatch.setattr(unified_lifecycle.runpy, "run_path", lambda path, run_name: executed.append(path))

    assert unified_lifecycle.start_bot(detach=False) == 0
    assert executed == [str(unified_lifecycle.PROJECT_ROOT / "bot.py")]
    assert stopped == [True]
    assert unified_lifecycle.read_pid_file(unified_lifecycle.PID_FILE) is None
    out = capsys.readouterr().out
    assert "前台运行" in out
    assert "pallas -d" in out
    assert "Ctrl+C" in out


def test_launcher_log_cleanup_removes_expired_files(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(unified_lifecycle, "LOG_DIR", tmp_path)
    expired = tmp_path / "bot_2026-07-01_00-00-00.log"
    retained = tmp_path / "bot_2026-08-04_00-00-00.log"
    expired.write_text("old", encoding="utf-8")
    retained.write_text("new", encoding="utf-8")
    now = 1_754_294_400.0
    os.utime(expired, (now - 15 * 24 * 60 * 60, now - 15 * 24 * 60 * 60))
    os.utime(retained, (now, now))
    monkeypatch.setattr(unified_lifecycle.time, "time", lambda: now)

    unified_lifecycle.cleanup_launcher_logs()

    assert not expired.exists()
    assert retained.exists()


def test_unified_start_spawns(monkeypatch, tmp_path: Path, capsys):
    monkeypatch.setattr(unified_lifecycle, "RUN_DIR", tmp_path / "run")
    monkeypatch.setattr(unified_lifecycle, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(unified_lifecycle, "PID_FILE", tmp_path / "run" / "bot.pid")
    monkeypatch.setattr(unified_lifecycle, "LOG_FILE", tmp_path / "logs" / "bot.log")
    monkeypatch.setattr(unified_lifecycle, "ACCOUNTS_JSON", tmp_path / "missing.json")
    monkeypatch.setattr(unified_lifecycle, "read_listen_port", lambda: 9090)
    monkeypatch.setattr(unified_lifecycle, "prepare_unified_ports", lambda port, *, skip_port_sync: 0)
    monkeypatch.setattr(unified_lifecycle.time, "sleep", lambda _s: None)
    monkeypatch.setattr(unified_lifecycle, "start_aux_services", lambda: 0)

    states = {"started": False}

    def is_running() -> bool:
        return states["started"]

    def fake_spawn(cmd, *, cwd, env=None, log_path=None):
        states["cmd"] = list(cmd)
        states["env"] = dict(env or {})
        states["started"] = True
        log_path.write_text("Application startup complete.\n", encoding="utf-8")
        return 4242

    monkeypatch.setattr(unified_lifecycle, "is_bot_running", is_running)
    monkeypatch.setattr(unified_lifecycle, "spawn_detached", fake_spawn)
    assert unified_lifecycle.start_bot(detach=True) == 0
    assert states["env"]["PALLAS_BOT_ROLE"] == "unified"
    assert states["env"]["PORT"] == "9090"
    assert "bot.py" in states["cmd"]
    assert unified_lifecycle.read_pid_file(unified_lifecycle.PID_FILE) == 4242
    assert "已转入后台" in capsys.readouterr().out


def test_unified_detached_start_prints_startup_error(monkeypatch, tmp_path: Path, capsys):
    log_path = tmp_path / "logs" / "bot.log"
    log_path.parent.mkdir()
    log_path.write_text(
        "09-27 17:49:37 [ERROR   ] {Core} database system is in recovery mode\n"
        "09-27 17:49:37 [ERROR   ] {Core} Application startup failed. Exiting.\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(unified_lifecycle, "RUN_DIR", tmp_path / "run")
    monkeypatch.setattr(unified_lifecycle, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(unified_lifecycle, "PID_FILE", tmp_path / "run" / "bot.pid")
    monkeypatch.setattr(unified_lifecycle, "ACCOUNTS_JSON", tmp_path / "missing.json")
    monkeypatch.setattr(unified_lifecycle, "read_listen_port", lambda: 9090)
    monkeypatch.setattr(unified_lifecycle, "prepare_unified_ports", lambda _port, *, skip_port_sync: 0)
    monkeypatch.setattr(unified_lifecycle, "launcher_log_path", lambda: log_path)
    state = {"running": False}
    monkeypatch.setattr(unified_lifecycle, "is_bot_running", lambda: state["running"])
    monkeypatch.setattr(unified_lifecycle.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(unified_lifecycle, "start_aux_services", lambda: 0)
    monkeypatch.setattr(unified_lifecycle, "stop_bot", lambda: 0)

    def spawn(*_args, **_kwargs):
        state["running"] = True
        return 4242

    monkeypatch.setattr(unified_lifecycle, "spawn_detached", spawn)

    assert unified_lifecycle.start_bot(detach=True) == 1
    assert "recovery mode" in capsys.readouterr().err


def test_unified_detached_start_rolls_back_bot_when_aux_start_fails(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(unified_lifecycle, "RUN_DIR", tmp_path / "run")
    monkeypatch.setattr(unified_lifecycle, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(unified_lifecycle, "PID_FILE", tmp_path / "run" / "bot.pid")
    monkeypatch.setattr(unified_lifecycle, "read_listen_port", lambda: 9090)
    monkeypatch.setattr(unified_lifecycle, "prepare_unified_ports", lambda _port, *, skip_port_sync: 0)
    state = {"started": False}

    def spawn(*args, **kwargs):
        state["started"] = True
        kwargs["log_path"].write_text("Application startup complete.\n", encoding="utf-8")
        return 4242

    monkeypatch.setattr(unified_lifecycle, "spawn_detached", spawn)
    monkeypatch.setattr(unified_lifecycle, "is_bot_running", lambda: state["started"])
    monkeypatch.setattr(unified_lifecycle.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(unified_lifecycle, "start_aux_services", lambda: 1)
    stopped: list[bool] = []
    monkeypatch.setattr(unified_lifecycle, "stop_bot", lambda: stopped.append(True) or 0)

    assert unified_lifecycle.start_bot(detach=True) == 1
    assert stopped == [True]

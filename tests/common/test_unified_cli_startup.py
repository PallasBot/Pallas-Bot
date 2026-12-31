from types import SimpleNamespace

from pallas.console.cli import unified_lifecycle as lifecycle
from pallas.console.cli.main import main


def test_background_cli_receipt_reports_the_confirmed_child_version(tmp_path, monkeypatch, capsys):
    run_dir = tmp_path / "run"
    log_dir = tmp_path / "logs"
    pid_file = run_dir / "bot.pid"
    monkeypatch.setattr(lifecycle, "RUN_DIR", run_dir)
    monkeypatch.setattr(lifecycle, "LOG_DIR", log_dir)
    monkeypatch.setattr(lifecycle, "PID_FILE", pid_file)
    monkeypatch.setattr(lifecycle, "guard_legacy_shard_processes", lambda: False)
    monkeypatch.setattr(lifecycle, "is_bot_running", pid_file.exists)
    monkeypatch.setattr(lifecycle, "read_listen_port", lambda: 7969)
    monkeypatch.setattr(lifecycle, "prepare_unified_ports", lambda *_, **__: 0)
    monkeypatch.setattr(lifecycle, "start_aux_services", lambda: 0)
    monkeypatch.setattr(lifecycle, "time", SimpleNamespace(sleep=lambda _: None, time=lifecycle.time.time))
    monkeypatch.setattr(lifecycle, "STARTUP_TIMEOUT_S", 0)

    version = "v4.7.0-3-g12ef10d"
    ready = True

    def spawn_detached(*_, log_path, **__):
        lines = [f"INFO | [初始化] 版本 [{version}]\n"] if version else []
        if ready:
            lines.append("INFO: Application startup complete.\n")
        log_path.write_text("".join(lines), encoding="utf-8")
        return 217466

    def stop_bot():
        pid_file.unlink(missing_ok=True)
        return 0

    monkeypatch.setattr(lifecycle, "spawn_detached", spawn_detached)
    monkeypatch.setattr(lifecycle, "stop_bot", stop_bot)
    monkeypatch.setattr(lifecycle.time, "monotonic", lambda: 0, raising=False)

    assert main(["run", "-d"]) == 0
    assert "Bot 启动版本 v4.7.0-3-g12ef10d" in capsys.readouterr().out

    assert main(["restart", "-d"]) == 0
    assert "Bot 启动版本 v4.7.0-3-g12ef10d" in capsys.readouterr().out

    version = ""
    assert main(["restart", "-d"]) == 0
    assert "Bot 启动版本 未取得" in capsys.readouterr().out

    ready = False
    assert main(["restart", "-d"]) == 0
    pending = capsys.readouterr().out
    assert "尚未确认就绪" in pending
    assert "Bot 启动版本" not in pending


def test_logs_tail_keeps_long_utf8_lines_and_blank_lines(tmp_path, monkeypatch, capsys):
    from pallas.console.cli.commands import logs_cmd

    log = tmp_path / "bot.log"
    long_line = "长消息" * 24000
    log.write_bytes(f"旧记录\r\n{long_line}\r\n\r\n末行".encode())
    monkeypatch.setattr(logs_cmd, "list_default_log_targets", lambda: [("Bot", log)])
    assert main(["logs", "-n", "3"]) == 0
    output = capsys.readouterr().out
    assert "旧记录" not in output
    assert f"    {long_line}\n    \n    末行\n" in output

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest


def test_work_entrypoint_initializes_nonebot_before_loading_handlers(monkeypatch) -> None:
    from pallas.core.platform.work_jobs import entrypoint as bot_work_aux

    calls: list[str] = []
    monkeypatch.setattr(bot_work_aux.nonebot, "init", lambda: calls.append("init"))
    monkeypatch.setattr(bot_work_aux, "repeater_work_handlers", lambda: calls.append("handlers") or {})
    monkeypatch.setattr(bot_work_aux, "load_external_work_handlers", dict)

    assert bot_work_aux.load_work_handlers() == {}
    assert calls == ["init", "handlers"]


def test_work_entrypoint_puts_interactive_jobs_before_repeater_backlog(monkeypatch) -> None:
    from pallas.core.platform.work_jobs import entrypoint as bot_work_aux

    captured: dict = {}

    async def fake_run_work_service(handlers, *, exclude_kinds=None, priority_tiers=None) -> None:
        captured["priority_tiers"] = priority_tiers

    monkeypatch.setattr(bot_work_aux, "load_work_handlers", lambda **kwargs: {})
    monkeypatch.setattr(bot_work_aux, "apply_repo_settings_to_environ", lambda: None)
    monkeypatch.setattr(bot_work_aux, "install_uvloop", lambda: None)
    monkeypatch.setattr(bot_work_aux, "run_work_service", fake_run_work_service)

    bot_work_aux.main()

    tiers = captured["priority_tiers"]
    assert tiers is not None
    interactive_rank = next(index for index, tier in enumerate(tiers) if "sing.submit" in tier)
    message_rank = next(index for index, tier in enumerate(tiers) if "repeater.message" in tier)
    assert interactive_rank < message_rank


def test_work_aux_rotates_bootstrap_before_spawning(tmp_path, monkeypatch) -> None:
    from pallas.console.cli import work_aux

    log_path = tmp_path / "logs" / "work.log"
    bootstrap_path = log_path.with_name("work_bootstrap.log")
    bootstrap_path.parent.mkdir()
    with bootstrap_path.open("wb") as handle:
        handle.truncate(6 * 1024 * 1024)
    monkeypatch.setattr(work_aux, "work_aux_should_run", lambda: True)
    monkeypatch.setattr(work_aux, "work_aux_running", lambda: False)
    monkeypatch.setattr(work_aux, "RUN_DIR", tmp_path)
    monkeypatch.setattr(work_aux, "PID_FILE", tmp_path / "work.pid")
    monkeypatch.setattr(work_aux, "LOG_DIR", log_path.parent)
    monkeypatch.setattr(work_aux, "LOG_FILE", log_path)
    monkeypatch.setattr(work_aux, "BOOTSTRAP_LOG_FILE", bootstrap_path)

    def spawn(cmd, *, cwd, env, log_path):
        assert log_path == bootstrap_path
        assert not log_path.exists() or log_path.stat().st_size == 0
        log_path.write_text("bootstrap output\n")
        return 123

    monkeypatch.setattr(work_aux, "spawn_detached", spawn)
    assert work_aux.start_work_aux() == 0
    assert bootstrap_path.read_text() == "bootstrap output\n"
    assert bootstrap_path.with_suffix(".log.1").stat().st_size == 6 * 1024 * 1024
    assert not log_path.exists()


@pytest.mark.parametrize("fail_init", [False, True])
def test_standalone_work_entrypoint_routes_logs(tmp_path, fail_init) -> None:
    work_log = tmp_path / "work.log"
    old_rotation = tmp_path / "work.2000-01-01_00-00-00_000000.log"
    if not fail_init:
        with work_log.open("wb") as handle:
            handle.truncate(51_000_000)
        old_rotation.touch()
        old_time = time.time() - 15 * 86400
        os.utime(old_rotation, (old_time, old_time))

    script = """
import runpy
import sys
from pathlib import Path
from types import ModuleType

import nonebot
from pallas.console.cli import log_paths
from pallas.core.foundation.config import repo_settings
from pallas.core.foundation.logging import log_error_archives
from pallas.core.platform.work_jobs import service

log_paths.WORK_AUX_LOG = Path("work.log")
repo_settings.apply_repo_settings_to_environ = lambda: None
log_error_archives.install_error_archive_sink = lambda **kwargs: None
provider = ModuleType("packages.repeater.work_handler")
provider.repeater_work_handlers = dict
sys.modules[provider.__name__] = provider

def fail_init():
    raise RuntimeError("work startup failed")

async def run_service(*args, **kwargs):
    nonebot.logger.warning("work business marker")

if sys.argv[1] == "True":
    nonebot.init = fail_init
service.run_work_service = run_service
runpy.run_module("pallas.core.platform.work_jobs.entrypoint", run_name="__main__")
"""
    bootstrap_path = tmp_path / "work_bootstrap.log"
    repo_root = Path(__file__).resolve().parents[3]
    with bootstrap_path.open("wb") as bootstrap:
        result = subprocess.run(
            [sys.executable, "-c", script, str(fail_init)],
            cwd=tmp_path,
            env={**os.environ, "PYTHONPATH": str(repo_root), "LOG_LEVEL": "INFO"},
            stdout=bootstrap,
            stderr=subprocess.STDOUT,
            timeout=20,
            check=False,
        )
    bootstrap_text = bootstrap_path.read_text()

    if fail_init:
        assert result.returncode != 0
        assert "RuntimeError: work startup failed" in bootstrap_text
        assert not work_log.exists()
    else:
        assert result.returncode == 0, bootstrap_text
        assert "work business marker" not in bootstrap_text
        assert "work business marker" in work_log.read_text()
        assert not old_rotation.exists()
        assert len(list(tmp_path.glob("work.*.log"))) == 1


def test_work_log_follow_restarts_at_new_inode_even_if_size_has_not_shrunk(tmp_path) -> None:
    from contextlib import closing

    from pallas.console.cli.log_paths import stream_log_targets

    log_path = tmp_path / "work.log"
    log_path.write_text("old\n")
    with closing(stream_log_targets([("work", log_path)], poll=0.01)) as stream:
        assert next(stream) == ("work", "old")
        log_path.rename(tmp_path / "work.rotated.log")
        log_path.write_text("new first\nnew second\n")
        assert next(stream) == ("work", "== work.log 已轮转，重新跟随 ==")
        assert next(stream) == ("work", "new first")

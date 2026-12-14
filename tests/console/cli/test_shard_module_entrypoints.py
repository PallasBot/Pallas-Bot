from __future__ import annotations

import pytest

from pallas.console.cli import shard_lifecycle
from pallas.console.cli.shard_lifecycle import ShardOptions


def test_sqlite_shard_guard_rejects_single_host_storage(monkeypatch) -> None:
    from pallas.core.platform.shard.startup_guard import sqlite_sharding_error

    monkeypatch.setattr(
        "pallas.core.foundation.config.repo_settings.apply_repo_settings_to_environ",
        lambda: None,
    )
    monkeypatch.setattr("pallas.core.foundation.db.runtime.get_db_backend", lambda: "sqlite")

    assert sqlite_sharding_error() == "SQLite is single-host only and cannot start in shard mode"


def test_shard_starts_use_package_module_entrypoints(monkeypatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(shard_lifecycle, "require_tcp_port_free", lambda *_args: 0)
    monkeypatch.setattr(shard_lifecycle, "load_coord_redis_env", dict)
    monkeypatch.setattr(
        shard_lifecycle,
        "start_one",
        lambda _name, _label, *, cmd, env, opts: calls.append(cmd) or 0,
    )
    opts = ShardOptions(
        workers=1,
        bots_per_shard=5,
        hub_port=8088,
        worker_base=8090,
        worker_ports=[8090],
    )

    assert shard_lifecycle.start_hub(opts) == 0
    assert shard_lifecycle.start_workers(opts, missing_only=False) == 0

    assert calls == [
        [
            "uv",
            "run",
            "--no-sync",
            "python",
            "-m",
            "pallas.core.platform.hub_process",
        ],
        [
            "uv",
            "run",
            "--no-sync",
            "python",
            "-m",
            "pallas.core.platform.worker_process",
        ],
    ]


@pytest.mark.parametrize("action", ["start", "restart"])
def test_shard_lifecycle_refuses_sqlite_before_starting_or_stopping(action, monkeypatch) -> None:
    monkeypatch.setattr(
        "pallas.core.platform.shard.startup_guard.sqlite_sharding_error",
        lambda: "SQLite is single-host only and cannot start in shard mode",
    )
    monkeypatch.setattr(
        shard_lifecycle,
        "require_coord_redis",
        lambda **_kwargs: pytest.fail("sharding preflight ran before the SQLite check"),
    )
    monkeypatch.setattr(
        shard_lifecycle,
        "cmd_stop",
        lambda _opts: pytest.fail("restart stopped processes before refusing SQLite"),
    )

    result = shard_lifecycle.cmd_start(ShardOptions()) if action == "start" else shard_lifecycle.cmd_restart(
        ShardOptions()
    )

    assert result == 1

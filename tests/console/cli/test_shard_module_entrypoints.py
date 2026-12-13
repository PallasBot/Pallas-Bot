from __future__ import annotations

from pallas.console.cli import shard_lifecycle
from pallas.console.cli.shard_lifecycle import ShardOptions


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

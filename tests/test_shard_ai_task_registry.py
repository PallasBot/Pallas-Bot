from __future__ import annotations

import time

from pallas.core.platform.shard.coord.ai_task_registry import (
    get_ai_task_record,
    register_ai_task,
    remove_ai_task,
    resolve_worker_port_for_task,
)


def test_legacy_shard_env_does_not_add_ai_worker_route(monkeypatch):
    records: dict[str, dict] = {}

    def write_record(rec: dict, *, ttl_sec: int) -> str:
        assert ttl_sec > 0
        records[str(rec["task_id"])] = dict(rec)
        return "ok"

    monkeypatch.setattr(
        "pallas.core.platform.shard.coord.ai_task_registry.write_ai_task_redis_sync",
        write_record,
    )
    monkeypatch.setattr(
        "pallas.core.platform.shard.coord.ai_task_registry.read_ai_task_redis_sync",
        lambda task_id: records.get(task_id),
    )
    monkeypatch.setattr(
        "pallas.core.platform.shard.coord.ai_task_registry.remove_ai_task_redis_sync",
        lambda task_id: records.pop(task_id, None),
    )
    monkeypatch.setattr(
        "pallas.core.platform.shard.coord.ai_task_registry.ai_task_is_terminal_sync",
        lambda _task_id: False,
    )
    monkeypatch.setenv("PALLAS_SHARD_ENABLED", "true")
    monkeypatch.setenv("PALLAS_BOT_ROLE", "worker")
    monkeypatch.setenv("PALLAS_SHARD_ID", "2")
    task_id = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
    assert (
        register_ai_task(
            task_id,
            {"bot_id": "10001", "group_id": 12345, "start_time": time.time()},
        )
        == "ok"
    )
    assert resolve_worker_port_for_task(task_id) is None
    rec = get_ai_task_record(task_id)
    assert rec is not None
    assert rec["bot_id"] == "10001"
    assert "shard_id" not in rec
    assert "worker_port" not in rec

    remove_ai_task(task_id)
    assert resolve_worker_port_for_task(task_id) is None

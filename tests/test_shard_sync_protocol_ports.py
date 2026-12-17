from __future__ import annotations

from pallas.core.platform.shard.registry.sync_protocol_ports import (
    merge_ws_url_for_shard_update,
    ws_url_aligned_with_worker,
)


def test_ws_url_aligned_ignores_docker_host():
    assert ws_url_aligned_with_worker(
        "ws://172.17.0.1:7975/onebot/v11/ws",
        expected_port=7975,
        expected_path="/onebot/v11/ws",
    )
    assert not ws_url_aligned_with_worker(
        "ws://172.17.0.1:7970/onebot/v11/ws",
        expected_port=7975,
        expected_path="/onebot/v11/ws",
    )


def test_merge_ws_url_keeps_existing_host():
    assert (
        merge_ws_url_for_shard_update(
            "ws://172.17.0.1:7970/onebot/v11/ws",
            "ws://127.0.0.1:7975/onebot/v11/ws",
        )
        == "ws://172.17.0.1:7975/onebot/v11/ws"
    )

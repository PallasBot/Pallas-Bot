from __future__ import annotations

from pallas.core.platform.shard import observability


def test_runtime_observability_uses_local_snapshots(monkeypatch):
    monkeypatch.setattr(
        "pallas.core.platform.shard.ingress_metrics.ingress_metrics_snapshot",
        lambda: {"day_key": "2026-06-05", "events": 1},
    )
    monkeypatch.setattr(
        "pallas.core.platform.shard.repeater_ingress_metrics.repeater_ingress_metrics_snapshot",
        lambda: {
            "day_key": "2026-06-05",
            "events": 3,
            "claim_won": 2,
            "claim_lost": 1,
        },
    )
    monkeypatch.setattr(
        observability,
        "coord_pending_snapshot_sync",
        lambda: {"pending": 4},
    )
    data = observability.aggregate_shard_observability()
    assert data["sharded"] is False
    assert data["ingress_cluster"] == data["ingress_process"] == {"day_key": "2026-06-05", "events": 1}
    assert data["repeater_ingress_cluster"]["events"] == 3
    assert data["repeater_ingress_cluster"]["claim_won"] == 2
    assert data["repeater_ingress_cluster"] == data["repeater_ingress_process"]
    assert data["coord_pending_live"] == {"pending": 4}
    assert data["workers"] == []

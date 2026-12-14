from __future__ import annotations

from packages.pb_webui import extended_api as ext
from packages.pb_webui.repeater_metrics_history import (
    append_repeater_metrics_history,
    read_recent_repeater_metrics_history,
)


def test_append_repeater_metrics_history_dedupes_last_row(tmp_path, monkeypatch) -> None:
    from packages.pb_webui import repeater_metrics_history as mod

    monkeypatch.setattr(mod, "repeater_metrics_history_path", lambda: tmp_path / "repeater_metrics_history.jsonl")

    assert append_repeater_metrics_history(
        cluster={"day_key": "2026-06-19", "reply_total": 1},
        process={"day_key": "2026-06-19", "reply_total": 1},
        sharded=False,
    )
    assert not append_repeater_metrics_history(
        cluster={"day_key": "2026-06-19", "reply_total": 1},
        process={"day_key": "2026-06-19", "reply_total": 1},
        sharded=False,
    )
    rows = read_recent_repeater_metrics_history(limit=10)
    assert len(rows) == 1
    assert rows[0]["cluster"]["reply_total"] == 1


def test_flush_repeater_metrics_history_sync_writes_local_snapshot(tmp_path, monkeypatch) -> None:
    from packages.pb_webui import repeater_metrics_history as hist_mod

    monkeypatch.setattr(hist_mod, "repeater_metrics_history_path", lambda: tmp_path / "repeater_metrics_history.jsonl")
    monkeypatch.setattr(
        "pallas.core.platform.shard.repeater_ingress_metrics.repeater_ingress_metrics_snapshot",
        lambda: {"day_key": "2026-06-19", "reply_total": 7},
    )

    assert ext.flush_repeater_metrics_history_sync() is True
    rows = read_recent_repeater_metrics_history(limit=10)
    assert len(rows) == 1
    assert rows[0]["sharded"] is False
    assert rows[0]["cluster"]["reply_total"] == 7
    assert rows[0]["process"] == rows[0]["cluster"]


def test_repeater_metrics_history_read_recent_rows(tmp_path, monkeypatch) -> None:
    from packages.pb_webui import repeater_metrics_history as hist_mod

    monkeypatch.setattr(hist_mod, "repeater_metrics_history_path", lambda: tmp_path / "repeater_metrics_history.jsonl")
    append_repeater_metrics_history(
        cluster={"day_key": "2026-06-19", "reply_total": 2},
        process={"day_key": "2026-06-19", "reply_total": 2},
        sharded=True,
    )
    rows = read_recent_repeater_metrics_history(limit=10)
    assert len(rows) == 1
    assert rows[0]["cluster"]["reply_total"] == 2

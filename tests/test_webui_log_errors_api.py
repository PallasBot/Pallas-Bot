from __future__ import annotations

import pytest

from packages.pb_webui import console_metrics_runtime as metrics
from packages.pb_webui import extended_api as api


def test_plugin_run_stats_overview_skips_log_errors_when_scoped(monkeypatch):
    monkeypatch.setattr(api, "get_bots", dict)
    monkeypatch.setattr(api, "_log_error_log_public", lambda **_kw: [{"at": 1}])
    monkeypatch.setattr(api, "_log_error_log_meta", lambda: {"sharded_log_errors": False, "log_error_sources": ["hub"]})

    out = api._plugin_run_stats_overview(self_id="12345", include_log_errors=False)
    assert "log_error_log" not in out
    assert out["bots"] == []


def test_log_errors_payload_shape(monkeypatch):
    sample = [{"at": 9, "plugin": "hub", "exc_type": "E", "message": "m", "traceback": ""}]
    monkeypatch.setattr(metrics, "_log_error_log_public", lambda **_kw: sample)
    monkeypatch.setattr(
        metrics,
        "_log_error_log_meta",
        lambda: {"sharded_log_errors": False, "log_error_sources": ["hub"]},
    )

    out = metrics._log_errors_payload(source="all", tb_limit=0, limit=10)
    assert out["log_error_log"] == sample
    assert out["sharded_log_errors"] is False


def test_log_error_public_cache_reused(monkeypatch):
    api._invalidate_log_error_public_cache()
    calls = {"n": 0}

    def fake_collect(**_kw):
        calls["n"] += 1
        return []

    with api._LOG_ERROR_JSONL_LOCK:
        api._LOG_ERROR_BUFFER.clear()

    first = api._log_error_log_public(source="all", tb_limit=0, limit=5)
    second = api._log_error_log_public(source="all", tb_limit=0, limit=5)
    assert first == second
    assert calls["n"] == 0


@pytest.mark.asyncio
async def test_scheduled_cleanup_keeps_legacy_shard_log_archives_cleaned(monkeypatch, tmp_path):
    from pallas.core.platform.shard.logs import errors, view

    calls: list[str] = []
    monkeypatch.setattr(metrics, "pb_webui_data_dir", lambda: tmp_path)
    monkeypatch.setattr(metrics, "_cleanup_log_error_archives_sync", lambda: None)
    monkeypatch.setattr(metrics, "drop_read_cache", lambda *_: None)
    monkeypatch.setattr(errors, "cleanup_shard_error_archives_sync", lambda: calls.append("errors"))
    monkeypatch.setattr(view, "cleanup_stale_shard_log_files", lambda: calls.append("logs"))

    await metrics._scheduled_cleanup_matcher_error_logs()

    assert calls == ["errors", "logs"]

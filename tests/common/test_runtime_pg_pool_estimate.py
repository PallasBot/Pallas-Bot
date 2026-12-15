from __future__ import annotations

from pallas.core.platform.shard.observability import pg_pool_estimate


def test_pg_pool_estimate_uses_one_process(monkeypatch):
    def fake_env(key: str):
        return {"PG_POOL_SIZE": "16", "PG_MAX_OVERFLOW": "12"}.get(key)

    monkeypatch.setattr(
        "pallas.core.foundation.config.repo_settings.repo_env_raw_value",
        fake_env,
    )
    info = pg_pool_estimate()
    assert info["estimated_processes"] == 1
    assert info["worker_shards"] == 0
    assert info["estimated_pg_connections_peak"] == 28
    assert info["warning"] is None


def test_pg_pool_estimate_warns_when_oversized(monkeypatch):
    def fake_env(key: str):
        return {"PG_POOL_SIZE": "400", "PG_MAX_OVERFLOW": "400"}.get(key)

    monkeypatch.setattr(
        "pallas.core.foundation.config.repo_settings.repo_env_raw_value",
        fake_env,
    )
    info = pg_pool_estimate()
    assert info["estimated_pg_connections_peak"] == 800
    assert info["warning"] is not None

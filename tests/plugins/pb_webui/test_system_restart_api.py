from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from packages.pb_webui import extended_api as mod
from packages.pb_webui.config import Config


def build_client(monkeypatch) -> TestClient:
    monkeypatch.setattr(mod, "_check_pallas_write_token", lambda *args, **kwargs: None)
    monkeypatch.setattr(mod, "_require_pallas_token_configured", lambda *args, **kwargs: None)
    monkeypatch.setattr(mod, "ensure_console_metrics_hooks", lambda: None)
    app = FastAPI()
    mod.register_extended_api(app, api_base="/pallas/api", plugin_config=Config())
    return TestClient(app)


def test_system_restart_schedules_full_restart(monkeypatch) -> None:
    calls: list[bool] = []

    monkeypatch.setattr(mod, "_bot_restart_available", lambda: True)
    monkeypatch.setattr(
        "pallas.console.cli.bot_process.bot_lifecycle_available",
        lambda: True,
    )
    monkeypatch.setattr(
        "pallas.console.cli.bot_process.schedule_bot_restart",
        lambda: calls.append(False) or True,
    )

    client = build_client(monkeypatch)
    response = client.post("/pallas/api/system/restart", json={"workers_only": False})
    assert response.status_code == 200
    payload = response.json()["data"]
    assert payload["scheduled"] is True
    assert payload["mode"] == "full-restart"
    assert payload["workers_only"] is False
    assert payload["bot_runtime_mode"] == "unified"
    assert calls == [False]


def test_system_restart_rejects_workers_only_on_unified(monkeypatch) -> None:
    monkeypatch.setattr(
        "pallas.console.cli.bot_process.bot_lifecycle_available",
        lambda: True,
    )
    client = build_client(monkeypatch)
    response = client.post("/pallas/api/system/restart", json={"workers_only": True})
    assert response.status_code == 400


def test_system_restart_unavailable_when_lifecycle_missing(monkeypatch) -> None:
    monkeypatch.setattr(
        "pallas.console.cli.bot_process.bot_lifecycle_available",
        lambda: False,
    )

    client = build_client(monkeypatch)
    response = client.post("/pallas/api/system/restart", json={"workers_only": False})
    assert response.status_code == 503


def test_shard_registry_endpoint_is_disabled_without_creating_registry(monkeypatch, tmp_path) -> None:
    from pallas.core.platform.shard import registry
    from pallas.core.platform.shard.registry import store

    registry_path = tmp_path / "pallas_shard" / "registry.json"
    calls: list[str] = []
    monkeypatch.setattr(store, "_cached", None)
    monkeypatch.setattr(store, "_registry_path", lambda: registry_path)
    monkeypatch.setattr(
        registry,
        "get_shard_registry",
        lambda: calls.append("get_shard_registry") or store.ShardRegistry(),
    )

    response = build_client(monkeypatch).get("/pallas/api/shard-registry")

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["runtime_mode"] == "unified"
    assert data["active"] is False
    assert data["registry"] is None
    assert calls == []
    assert not registry_path.exists()

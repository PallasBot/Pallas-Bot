from __future__ import annotations

from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from packages.pb_webui import stats_dashboard_api
from packages.pb_webui.config import Config
from packages.pb_webui.console_read_cache import clear_extended_read_cache


def _client() -> TestClient:
    app = FastAPI()
    router = APIRouter()
    stats_dashboard_api.register_stats_dashboard_router(
        router,
        x="/api",
        plugin_config=Config(),
    )
    app.include_router(router)
    return TestClient(app)


def test_message_stats_include_history_is_forwarded_and_cached_separately(monkeypatch) -> None:
    clear_extended_read_cache()
    calls: list[bool] = []

    async def fake_overview(*, self_id: str | None, include_history: bool = True) -> dict[str, object]:
        calls.append(include_history)
        return {"self_id": self_id, "include_history": include_history}

    monkeypatch.setattr(stats_dashboard_api, "_message_stats_overview", fake_overview)
    client = _client()

    light = client.get("/api/message-stats?include_history=false")
    full = client.get("/api/message-stats")

    assert light.status_code == 200
    assert full.status_code == 200
    assert light.json()["data"]["include_history"] is False
    assert full.json()["data"]["include_history"] is True
    assert calls == [False, True]
    clear_extended_read_cache()


def test_plugin_run_stats_include_history_is_forwarded(monkeypatch) -> None:
    clear_extended_read_cache()
    calls: list[bool] = []

    def fake_overview(**kwargs: object) -> dict[str, object]:
        calls.append(bool(kwargs.get("include_history")))
        return {"include_history": bool(kwargs.get("include_history"))}

    monkeypatch.setattr(stats_dashboard_api, "_plugin_run_stats_overview", fake_overview)
    client = _client()

    response = client.get("/api/plugin-run-stats?include_history=false")

    assert response.status_code == 200
    assert response.json()["data"]["include_history"] is False
    assert calls == [False]
    clear_extended_read_cache()

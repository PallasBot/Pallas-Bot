from __future__ import annotations

from datetime import date, timedelta

from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from packages.pb_webui import active_groups_store, console_metrics_runtime, daily_stats_store, stats_dashboard_api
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


def test_console_daily_stats_exposes_deduplicated_dates_only_in_aggregate(monkeypatch, tmp_path) -> None:
    clear_extended_read_cache()
    try:
        monkeypatch.setattr(active_groups_store, "stats_file_path", lambda: tmp_path / "groups.json")
        monkeypatch.setattr(daily_stats_store, "stats_file_path", lambda: tmp_path / "daily.json")
        today = date.today().isoformat()
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        active_groups_store.write_batch_day_groups([
            (yesterday, "111", [10, 20]),
            (yesterday, "222", [20, 30]),
            (today, "111", [20, 30]),
            (today, "222", [30, 40]),
        ])
        monkeypatch.setattr(console_metrics_runtime, "_CONSOLE_CAL_DAY", {"111": today, "222": today})
        monkeypatch.setattr(console_metrics_runtime, "_PLUGIN_RUN_STATS", {})
        monkeypatch.setattr(console_metrics_runtime, "_MSG_STATS", {
            "111": {"day_received": 5, "day_active_groups": {"20", "50"}},
            "222": {"day_received": 7, "day_active_groups": {"50", "60"}},
        })

        client = _client()
        query = {"start": yesterday, "end": today}
        aggregate = client.get("/api/console-daily-stats", params=query)
        scoped = client.get("/api/console-daily-stats", params={**query, "self_id": 111})
        assert aggregate.status_code == scoped.status_code == 200
        all_data = aggregate.json()["data"]
        only_bot = scoped.json()["data"]
        assert all_data["active_groups_by_day"] == [
            {"date": yesterday, "active_groups": 3},
            {"date": today, "active_groups": 5},
        ]
        assert all_data["group_metrics"]["dag"] == 5
        assert "active_groups_by_day" not in only_bot
        assert only_bot["rows"][0]["self_id"] == "111"
        assert only_bot["rows"][0]["received"] == 5
    finally:
        clear_extended_read_cache()

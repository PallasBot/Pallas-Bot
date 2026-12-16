from __future__ import annotations

from types import SimpleNamespace

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from packages.pb_webui import extended_api
from packages.pb_webui.config import Config


def test_chat_budget_usage_reads_the_enforcement_bucket_for_the_same_day(monkeypatch):
    monkeypatch.setattr(extended_api, "ensure_console_metrics_hooks", lambda: None)

    def check_read_token(_config, *, x_pallas_token, **_):
        if x_pallas_token != "local-test":
            raise HTTPException(403, "read access required")

    monkeypatch.setattr(extended_api, "_require_pallas_token_configured", check_read_token)
    monkeypatch.setattr(
        "pallas.product.llm.config.get_llm_config",
        lambda: SimpleNamespace(llm_chat_daily_calls_limit=20, llm_chat_daily_tokens_limit=0),
    )
    reads = []

    def used_today(name, *, key, day_key):
        reads.append((name, key, day_key))
        return {"calls": 12.0, "tokens": 1100.0, "cost": 0.5}

    monkeypatch.setattr("pallas.product.llm.daily_budget.used_today", used_today)
    # 北京时间 2026-01-02 00:00:01，仍是 UTC 1 月 1 日。
    monkeypatch.setattr("packages.pb_webui.common_config_api.time.time", lambda: 1767283201)
    app = FastAPI()
    extended_api.register_extended_api(app, api_base="/pallas/api", plugin_config=Config())
    path = "/pallas/api/common-config/llm/chat-budget-usage"
    with TestClient(app) as client:
        assert client.get(path).status_code == 403
        response = client.get(path, headers={"X-Pallas-Token": "local-test"})
    assert response.status_code == 200
    assert response.json()["data"] == {
        "day": "2026-01-02",
        "resets_at": 1767369600,
        "calls_used": 12,
        "calls_limit": 20,
        "tokens_used": 1100,
        "tokens_limit": 0,
    }
    assert reads == [("llm_chat", "llm_chat", "2026-01-02")]

"""Bot 侧 LLM 提供方请求计量。"""

from __future__ import annotations

import pytest

from pallas.product.llm.provider_request_metrics import (
    clear_llm_provider_request_metrics_for_tests,
    llm_provider_request_metrics_snapshot,
    record_provider_request,
)


@pytest.mark.asyncio
async def test_complete_chat_message_returns_sanitized_provider_trace(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm.config import LlmConfig
    from pallas.product.llm.provider_client import complete_chat_message

    class FakeResponse:
        status_code = 200

        def json(self) -> dict:
            return {"choices": [{"message": {"role": "assistant", "content": "你好"}}]}

    class FakeClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def post(self, *_args, timeout=None, **_kwargs):
            return FakeResponse()

    async def fake_client():
        return FakeClient()

    monkeypatch.setattr("pallas.product.llm.provider_client.get_llm_shared_httpx_client", fake_client)
    result = await complete_chat_message(
        [{"role": "user", "content": "hi"}],
        model="demo",
        base_url="https://example.test/v1",
        api_key="sk-test",
        provider_id="demo-provider",
        cfg=LlmConfig(chat_timeout_sec=5.0, llm_chat_enabled=True),
    )

    trace = result["_provider_trace"]
    assert trace["provider"] == "demo-provider"
    assert trace["model"] == "demo"
    assert trace["request_method"] == "chat_completions"
    assert trace["ok"] is True
    assert isinstance(trace["latency_ms"], int)


def test_record_provider_request_success_and_failure() -> None:
    clear_llm_provider_request_metrics_for_tests()
    record_provider_request(provider="openai", model="gpt-4.1-mini", ok=True, latency_ms=120)
    record_provider_request(
        provider="openai",
        model="gpt-4.1-mini",
        ok=False,
        latency_ms=80,
        failure_class="http_429",
    )
    record_provider_request(provider="deepseek", model="deepseek-chat", ok=True, latency_ms=200)

    snap = llm_provider_request_metrics_snapshot(include_persisted=False)
    assert snap["provider_stats"]["openai"]["requests"] == 2
    assert snap["provider_stats"]["openai"]["succeeded"] == 1
    assert snap["provider_stats"]["openai"]["failed"] == 1
    assert snap["provider_stats"]["openai"]["avg_latency_ms"] == 100
    assert snap["provider_stats"]["openai"]["recent_failure_class"] == "http_429"
    assert snap["provider_stats"]["deepseek"]["succeeded"] == 1
    assert snap["model_stats"]["gpt-4.1-mini"]["requests"] == 2
    assert snap["failure_counts"]["http_429"] == 1


def test_hourly_provider_requests_persist_across_restart_and_rollover(tmp_path, monkeypatch) -> None:
    import time

    from pallas.product.llm import llm_daily_stats_store as daily
    from pallas.product.llm import provider_request_metrics as metrics

    now = time.struct_time((2026, 12, 16, 9, 0, 0, 2, 350, -1))
    monkeypatch.setattr(metrics.time, "localtime", lambda: now)
    monkeypatch.setattr(metrics, "stats_file_path", lambda: tmp_path / "requests.json")
    monkeypatch.setattr(daily, "stats_file_path", lambda: tmp_path / "daily.json")
    metrics.clear_llm_provider_request_metrics_for_tests()
    try:
        metrics.record_provider_request(provider="first", ok=True, latency_ms=100)
        metrics.record_provider_request(provider="second", ok=False, latency_ms=400)
        metrics.flush_provider_request_stats_sync()
        assert metrics.load_stats_file()["provider_request_hours"] == {
            "09": {"succeeded": 1, "failed": 1, "total_latency_ms": 500},
        }

        metrics.clear_llm_provider_request_metrics_for_tests()
        monkeypatch.setattr(metrics, "_hydrated", False)
        now = time.struct_time((2026, 12, 16, 15, 0, 0, 2, 350, -1))
        metrics.record_provider_request(provider="first", ok=True, latency_ms=900)
        assert set(metrics.llm_provider_request_metrics_snapshot()["provider_request_hours"]) == {"09", "15"}

        now = time.struct_time((2026, 12, 17, 0, 0, 0, 3, 351, -1))
        metrics.record_provider_request(provider="first", ok=True, latency_ms=20)
        assert list(metrics.llm_provider_request_metrics_snapshot()["provider_request_hours"]) == ["00"]
        rows, _, _ = daily.load_range(start_day="2026-12-16", end_day="2026-12-17")
        assert rows[0]["ai"]["provider_request_hours"] == {
            "09": {"succeeded": 1, "failed": 1, "total_latency_ms": 500},
            "15": {"succeeded": 1, "failed": 0, "total_latency_ms": 900},
        }
    finally:
        metrics.clear_llm_provider_request_metrics_for_tests()

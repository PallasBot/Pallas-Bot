import json
from unittest.mock import AsyncMock

import pytest

from pallas.product.llm import model_admin, ollama_admin, providers_store


@pytest.fixture
def legacy_provider(tmp_path, monkeypatch):
    path = tmp_path / "providers.json"
    monkeypatch.setattr(providers_store, "providers_store_path", lambda: path)
    row = {"id": "a", "kind": "local", "base_url": "http://localhost:11434", "default_model": "old"}
    path.write_text(json.dumps({"providers": [row], "ollama_state_migrated": True}))
    providers_store.clear_providers_store_cache()
    yield row
    providers_store.clear_providers_store_cache()


@pytest.mark.asyncio
async def test_legacy_pull_rejects_recreated_instance(legacy_provider, monkeypatch):
    async def recreate(*args, **kwargs):
        providers_store.save_providers_document({"providers": []})
        providers_store.upsert_provider_row(legacy_provider)

    monkeypatch.setattr(ollama_admin, "pull_ollama_model", recreate)
    with pytest.raises(ValueError, match="已变更"):
        await model_admin.switch_runtime_model("new")


@pytest.mark.asyncio
async def test_implicit_reload_and_shared_endpoint(legacy_provider, monkeypatch):
    reload_model = AsyncMock()
    monkeypatch.setattr(ollama_admin, "reload_ollama_model", reload_model)
    monkeypatch.setattr(ollama_admin, "unload_ollama_model", AsyncMock())
    await model_admin.reload_runtime_model()
    reload_model.assert_awaited_once()
    providers_store.upsert_provider_row({**legacy_provider, "id": "b"})
    for action in (model_admin.reload_runtime_model, model_admin.unload_runtime_model):
        with pytest.raises(ValueError, match="同一地址"):
            await action()


@pytest.mark.asyncio
async def test_live_stats_merge_without_metric_flush(monkeypatch):
    from pallas.product.llm import runtime_metrics

    def collect(**kwargs):
        assert not kwargs.get("flush")
        return runtime_metrics.RuntimeMetricsSnapshot(
            token={"total_tokens": 17},
            provider_request={"provider_stats": {"a": {"succeeded": 2}}},
            rag={"hit_count": 3},
            memory_rag={"miss_count": 4},
        )

    monkeypatch.setattr(runtime_metrics, "collect_runtime_metrics", collect)
    monkeypatch.setattr(model_admin, "llm_task_metrics_snapshot", dict)
    monkeypatch.setattr(model_admin, "write_llm_daily_stats_side", lambda *args: None)
    monkeypatch.setattr(
        model_admin, "_load_overlaid_history_rows", AsyncMock(return_value=([], "2025-01-01", "2025-01-02"))
    )
    monkeypatch.setattr(model_admin, "_enrich_ai_snapshot_from_ledger", lambda snapshot, **kwargs: snapshot)
    ai = (await model_admin.fetch_llm_task_stats())["ai"]
    assert ai["tokens"]["total_tokens"] == 17
    assert ai["state_counts"]["succeeded"] == 2
    assert ai["rag"]["hit_count"] == 3
    assert ai["memory_rag"]["miss_count"] == 4


@pytest.mark.asyncio
async def test_reload_cannot_undo_parallel_switch(legacy_provider, monkeypatch):
    await model_admin.switch_runtime_model("old", pull=False)

    async def switch(*args, **kwargs):
        await model_admin.switch_runtime_model("new", pull=False)

    monkeypatch.setattr(ollama_admin, "reload_ollama_model", switch)
    with pytest.raises(ValueError, match="已变更"):
        await model_admin.reload_runtime_model()
    assert model_admin.resolve_ollama_admin_target("a")[2]["runtime"]["model"] == "new"


@pytest.mark.asyncio
@pytest.mark.parametrize("body", ["", '{"status":"pulling"}', "{", '{"status":"pulling"}\n{"status":"success"}'])
async def test_switch_requires_completed_pull(legacy_provider, monkeypatch, body):
    import httpx
    from pallas.product.llm.provider_client import LlmProviderError

    client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text=body))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=transport, **kw))
    if "success" in body:
        assert (await model_admin.switch_runtime_model("new"))["model"] == "new"
    else:
        with pytest.raises(LlmProviderError):
            await model_admin.switch_runtime_model("new")
        assert model_admin.resolve_ollama_admin_target("a")[2]["routing"]["llm_model"] == "old"

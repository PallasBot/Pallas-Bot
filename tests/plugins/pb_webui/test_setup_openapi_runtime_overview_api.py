from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from packages.pb_webui import api as api_mod
from packages.pb_webui import extended_api as mod
from packages.pb_webui.config import Config
from tools.export_pb_webui_openapi import export_console_openapi


def _build_client(monkeypatch) -> TestClient:
    monkeypatch.setattr(mod, "_check_pallas_write_token", lambda *a, **k: None)
    monkeypatch.setattr(mod, "_require_pallas_token_configured", lambda *a, **k: None)
    monkeypatch.setattr(mod, "ensure_console_metrics_hooks", lambda: None)
    app = FastAPI()
    mod.register_extended_api(app, api_base="/pallas/api", plugin_config=Config())
    return TestClient(app)


def test_auth_setup_status_public(monkeypatch) -> None:
    monkeypatch.setattr(
        mod,
        "console_setup_status",
        lambda: {
            "auth_configured": True,
            "setup_completed": False,
            "default_password_active": True,
            "requires_setup": True,
            "first_completed_at": None,
            "updated_at": None,
        },
    )
    client = _build_client(monkeypatch)
    response = client.get("/pallas/api/auth/setup-status")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["ok"] is True
    assert payload["data"]["requires_setup"] is True
    assert payload["data"]["default_password_active"] is True


def test_console_openapi_json_filters_non_console_routes(monkeypatch) -> None:
    monkeypatch.setattr(mod, "ensure_console_metrics_hooks", lambda: None)
    app = FastAPI()

    @app.get("/hello")
    async def _hello() -> dict[str, str]:
        return {"ok": "yes"}

    api_mod.register_api(app, api_base="/pallas/api")
    mod.register_extended_api(app, api_base="/pallas/api", plugin_config=Config())
    client = TestClient(app)

    response = client.get("/pallas/api/openapi.json")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert "/pallas/api/health" in payload["paths"]
    assert "/pallas/api/system" in payload["paths"]
    assert "/hello" not in payload["paths"]
    assert "/pallas/api/openapi.json" not in payload["paths"]
    assert payload["servers"] == [{"url": "/pallas/api"}]


def test_export_console_openapi_matches_console_prefix(monkeypatch) -> None:
    monkeypatch.setattr(mod, "ensure_console_metrics_hooks", lambda: None)
    payload = export_console_openapi(api_base="/pallas/api")
    assert "/pallas/api/health" in payload["paths"]
    assert "/pallas/api/system" in payload["paths"]
    assert all(path.startswith("/pallas/api/") for path in payload["paths"])
    assert payload["servers"] == [{"url": "/pallas/api"}]

    setup_schema = payload["paths"]["/pallas/api/auth/setup-status"]["get"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]
    gateways_schema = payload["paths"]["/pallas/api/common-config/service_gateways/connectivity-check"]["post"][
        "responses"
    ]["200"]["content"]["application/json"]["schema"]
    providers_schema = payload["paths"]["/pallas/api/common-config/llm/providers"]["get"]["responses"]["200"][
        "content"
    ]["application/json"]["schema"]
    provider_test_schema = payload["paths"]["/pallas/api/common-config/llm/providers/{provider_id}/test"]["post"][
        "responses"
    ]["200"]["content"]["application/json"]["schema"]
    runtime_schema = payload["paths"]["/pallas/api/common-config/llm/runtime-overview"]["get"]["responses"]["200"][
        "content"
    ]["application/json"]["schema"]
    extension_test_schema = payload["paths"]["/pallas/api/ai-extension/test"]["post"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]
    password_schema = payload["paths"]["/pallas/api/security/console-login"]["post"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]

    assert setup_schema["$ref"].endswith("_ApiOkResponse__ConsoleSetupStatusData_")
    assert gateways_schema["$ref"].endswith("_ApiOkResponse__ServiceGatewaysConnectivityCheckData_")
    assert providers_schema["$ref"].endswith("_ApiOkResponse__LlmProvidersConfigData_")
    assert provider_test_schema["$ref"].endswith("_ApiOkResponse__LlmProviderTestData_")
    assert runtime_schema["$ref"].endswith("_ApiOkResponse__LlmRuntimeOverviewData_")
    assert extension_test_schema["$ref"].endswith("_ApiOkResponse__AiExtensionTestData_")
    assert password_schema["$ref"].endswith("_ApiOkResponse__ConsoleLoginChangeData_")
    save_error_paths = (
        ("/pallas/api/common-config/llm/providers", "put"),
        ("/pallas/api/common-config/llm/providers/{provider_id}", "put"),
        ("/pallas/api/common-config/llm/providers/{provider_id}/rename", "put"),
        ("/pallas/api/common-config/llm/local-routing", "put"),
    )
    for path, method in save_error_paths:
        error_schema = payload["paths"][path][method]["responses"]["500"]["content"]["application/json"]["schema"]
        assert error_schema["$ref"].endswith("_LlmConfigSaveErrorResponse")
        success_schema = payload["paths"][path][method]["responses"]["200"]["content"]["application/json"]["schema"]
        assert success_schema["$ref"].endswith("ConfigSaveData_")
        success_name = success_schema["$ref"].removeprefix("#/components/schemas/")
        success_data = payload["components"]["schemas"][success_name]["properties"]["data"]
        success_data_name = success_data["$ref"].removeprefix("#/components/schemas/")
        application = payload["components"]["schemas"][success_data_name]["properties"]["application"]
        application_name = application["$ref"].removeprefix("#/components/schemas/")
        runtime_status = payload["components"]["schemas"][application_name]["properties"]["runtime_status"]
        statuses = runtime_status.get("const", runtime_status.get("enum"))
        assert set(statuses if isinstance(statuses, list) else [statuses]) == {"unknown", "reload_failed"}
    rename_body_schema = payload["paths"]["/pallas/api/common-config/llm/providers/{provider_id}/rename"]["put"][
        "requestBody"
    ]["content"]["application/json"]["schema"]
    rename_body_name = rename_body_schema["$ref"].removeprefix("#/components/schemas/")
    assert payload["components"]["schemas"][rename_body_name]["properties"]["new_id"]["maxLength"] == 64
    upsert_provider_id = next(
        param
        for param in payload["paths"]["/pallas/api/common-config/llm/providers/{provider_id}"]["put"]["parameters"]
        if param["name"] == "provider_id"
    )
    assert "maxLength" not in upsert_provider_id["schema"]
    providers_body = payload["paths"]["/pallas/api/common-config/llm/providers"]["put"]["requestBody"]["content"][
        "application/json"
    ]["schema"]
    providers_body_name = providers_body["$ref"].removeprefix("#/components/schemas/")
    row_ref = payload["components"]["schemas"][providers_body_name]["properties"]["providers"]["items"]["$ref"]
    row_name = row_ref.removeprefix("#/components/schemas/")
    assert "maxLength" not in payload["components"]["schemas"][row_name]["properties"]["id"]
    sing_defaults_schema = payload["paths"]["/pallas/api/common-config/llm/media-models/sing/defaults"]["put"][
        "requestBody"
    ]["content"]["application/json"]["schema"]
    assert sing_defaults_schema["$ref"].endswith("_LlmSingDefaultsBody")
    sing_defaults_name = sing_defaults_schema["$ref"].removeprefix("#/components/schemas/")
    sing_defaults_properties = payload["components"]["schemas"][sing_defaults_name]["properties"]
    song_cache_days_schema = sing_defaults_properties["song_cache_days"]["anyOf"][0]
    song_cache_size_schema = sing_defaults_properties["song_cache_size"]["anyOf"][0]
    assert song_cache_days_schema == {"type": "integer", "maximum": 3650.0, "minimum": 1.0}
    assert song_cache_size_schema == {"type": "integer", "maximum": 10000.0, "minimum": 0.0}
    sing_defaults_response_schema = payload["paths"]["/pallas/api/common-config/llm/media-models/sing/defaults"]["put"][
        "responses"
    ]["200"]["content"]["application/json"]["schema"]
    assert sing_defaults_response_schema["$ref"].endswith("_ApiOkResponse__LlmSingDefaultsData_")
    sing_defaults_response_name = sing_defaults_response_schema["$ref"].removeprefix("#/components/schemas/")
    sing_defaults_response_properties = payload["components"]["schemas"][sing_defaults_response_name]["properties"]
    sing_defaults_data_schema = sing_defaults_response_properties["data"]["$ref"]
    sing_defaults_data_name = sing_defaults_data_schema.removeprefix("#/components/schemas/")
    sing_defaults_data_properties = payload["components"]["schemas"][sing_defaults_data_name]["properties"]
    assert sing_defaults_data_properties["default_speaker"]["type"] == "string"
    assert sing_defaults_data_properties["preferred_backend"]["type"] == "string"
    assert sing_defaults_data_properties["speaker_backends"]["type"] == "object"
    assert sing_defaults_data_properties["song_cache_days"]["type"] == "integer"
    assert sing_defaults_data_properties["song_cache_days"]["minimum"] == 1.0
    assert sing_defaults_data_properties["song_cache_days"]["maximum"] == 3650.0
    assert sing_defaults_data_properties["song_cache_size"]["type"] == "integer"
    assert sing_defaults_data_properties["song_cache_size"]["minimum"] == 0.0
    assert sing_defaults_data_properties["song_cache_size"]["maximum"] == 10000.0
    assert sing_defaults_data_properties["writable"]["anyOf"][0]["type"] == "boolean"
    assert "/pallas/api/common-config/llm/wizard/status" not in payload["paths"]

    local_routing_tasks = payload["components"]["schemas"]["_LlmLocalRoutingTaskModelsBody"]["properties"]
    assert set(local_routing_tasks) == {"llm_chat", "drunk", "affect_refine", "turn_decision"}

    wave2_paths = (
        "/pallas/api/shard-observability",
        "/pallas/api/ingress-dispatch",
        "/pallas/api/logs",
        "/pallas/api/plugins/{plugin_name}/governance",
        "/pallas/api/plugins/{plugin_name}/config",
    )
    for path in wave2_paths:
        assert path in payload["paths"], path
    shard_schema = payload["paths"]["/pallas/api/shard-observability"]["get"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]
    ingress_schema = payload["paths"]["/pallas/api/ingress-dispatch"]["get"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]
    logs_schema = payload["paths"]["/pallas/api/logs"]["get"]["responses"]["200"]["content"]["application/json"][
        "schema"
    ]
    governance_schema = payload["paths"]["/pallas/api/plugins/{plugin_name}/governance"]["get"]["responses"]["200"][
        "content"
    ]["application/json"]["schema"]
    config_schema = payload["paths"]["/pallas/api/plugins/{plugin_name}/config"]["get"]["responses"]["200"]["content"][
        "application/json"
    ]["schema"]
    assert shard_schema["$ref"].endswith("_ApiOkResponse_ShardObservabilityData_")
    assert ingress_schema["$ref"].endswith("_ApiOkResponse_IngressDispatchData_")
    assert logs_schema["$ref"].endswith("_ApiOkResponse_LogsData_")
    assert governance_schema["$ref"].endswith("_ApiOkResponse_PluginGovernanceData_")
    assert config_schema["$ref"].endswith("_ApiOkResponse_PluginConfigData_")


def test_llm_runtime_overview_returns_aggregated_fields(monkeypatch) -> None:
    async def fake_provider(*, timeout_sec: float = 0.0):
        _ = timeout_sec
        return {
            "ok": True,
            "configured": True,
            "url": "http://127.0.0.1:11434/v1/models",
            "status_code": 200,
            "error": "",
        }

    async def fake_health(*, timeout_sec: float = 0.0):
        _ = timeout_sec
        return {
            "ok": True,
            "url": "http://127.0.0.1:9099/health",
            "status_code": 200,
            "error": "",
            "body": {
                "image": {
                    "health_state": "healthy",
                    "degraded_state": "normal",
                    "backends": [{"circuit_state": "closed", "consecutive_failures": 0}],
                },
                "tts": {
                    "capability": "tts",
                    "health_state": "healthy",
                    "degraded_state": "normal",
                    "circuit_state": "closed",
                    "celery_enabled": False,
                },
                "media_tasks": {
                    "queue_depth": 1,
                    "active_tasks": 2,
                    "total_tasks": 3,
                    "health_state": "healthy",
                },
            },
        }

    async def fake_model_admin(*, timeout_sec: float = 0.0):
        _ = timeout_sec
        return {"model": "qwen", "ai_reachable": True, "provider_mode": "hybrid", "error": ""}

    async def fake_task_stats(*, timeout_sec: float = 0.0):
        _ = timeout_sec
        return {"bot": {"day_key": "2026-06-24"}, "ai": {}, "ai_reachable": True}

    monkeypatch.setattr("pallas.product.llm.ops_api.probe_llm_provider", fake_provider)
    monkeypatch.setattr("pallas.product.llm.ops_api.probe_ai_service_health", fake_health)
    monkeypatch.setattr("pallas.product.llm.ops_api.fetch_model_admin_status", fake_model_admin)
    monkeypatch.setattr("pallas.product.llm.ops_api.fetch_llm_task_stats", fake_task_stats)

    class _Gate:
        allowed = True
        status = ""

    monkeypatch.setattr(
        "pallas.product.llm.ops_api.assess_llm_kernel_submit_gate",
        lambda cfg=None: _Gate(),
    )

    async def fake_task_routing_preview():
        return {
            "llm_chat": {
                "primary_model": "qwen",
                "fallback_count": 1,
                "chain": [
                    {"task": "llm_chat", "resolved_model": "qwen", "source": "config", "fallback_models": ["fb"]},
                    {"task": "llm_chat", "resolved_model": "fb", "source": "fallback", "fallback_models": []},
                ],
            }
        }

    monkeypatch.setattr(
        "pallas.product.llm.ops_api.build_task_routing_preview",
        fake_task_routing_preview,
    )
    monkeypatch.setattr(
        mod,
        "build_conversation_kernel_status",
        lambda: {"feature_level": "full_conversation_kernel"},
    )

    client = _build_client(monkeypatch)
    response = client.get("/pallas/api/common-config/llm/runtime-overview")

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["ok"] is True
    data = payload["data"]
    assert data["health"]["ok"] is True
    assert data["health"]["url"] == "http://127.0.0.1:11434/v1/models"
    assert data["health"]["llm_health"]["health_state"] == "healthy"
    assert data["health"]["llm_runtime_detail"] == "内核 Provider 可达"
    assert data["health"]["ai_service"]["ok"] is True
    assert data["health"]["ai_service"]["url"] == "http://127.0.0.1:9099/health"
    assert data["health"]["image_health"]["circuit_state"] == "closed"
    assert "draw_runtime_mode" in data["health"]
    assert data["health"]["draw_runtime_mode"] in (None, "plugin_runtime", "ai_service_runtime")
    assert data["health"]["media_tasks"]["queue_depth"] == 1
    assert data["model_admin"]["model"] == "qwen"
    assert data["task_stats"]["ai_reachable"] is True
    assert data["conversation_kernel"]["feature_level"] == "full_conversation_kernel"
    assert data["health"]["submit_gate"]["allowed"] is True
    assert data["task_routing_preview"]["llm_chat"]["primary_model"] == "qwen"


def test_ai_extension_test_returns_payload_without_validation_error(monkeypatch) -> None:
    import urllib.request

    class _FakeHTTPResponse:
        status = 200

        def read(self) -> bytes:
            return b"{}"

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(
        mod,
        "_load_ai_extension_config",
        lambda: {
            "base_url": "http://127.0.0.1:9099",
            "api_prefix": "/api",
            "token": "",
            "health_paths": ["/health"],
        },
    )
    monkeypatch.setattr(urllib.request, "urlopen", lambda *_a, **_k: _FakeHTTPResponse())

    client = _build_client(monkeypatch)
    response = client.post("/pallas/api/ai-extension/test")

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["ok"] is True
    assert "status_code" in payload["data"]
    assert "tried_urls" in payload["data"]


async def _fake_probe_provider(
    provider_id: str,
    *,
    base_url: str = "",
    api_key: str = "",
    api_key_env: str = "",
    kind: str = "",
    request_method: str = "",
    cfg=None,
    timeout_sec: float = 15.0,
):
    _ = (provider_id, base_url, api_key, api_key_env, kind, request_method, cfg, timeout_sec)
    return {"provider_id": "local", "reachable": True, "latency_ms": 26.4, "error": ""}


def test_llm_providers_put_ignores_readonly_metadata(monkeypatch) -> None:
    captured: dict[str, object] = {}

    async def fake_save(document, **kwargs):
        _ = kwargs
        captured["document"] = document
        return {"providers_file": "/tmp/providers.toml", "provider_status": [], "task_routing": {}}

    monkeypatch.setattr("pallas.product.llm.ops_api.save_providers_config", fake_save)
    client = _build_client(monkeypatch)
    response = client.put(
        "/pallas/api/common-config/llm/providers",
        json={
            "providers": [],
            "routing": {"chain_fallback": [], "tasks": {}},
            "providers_file": "/tmp/x",
            "file_exists": True,
        },
    )
    assert response.status_code == 200, response.text
    assert captured["document"] == {"providers": [], "routing": {"chain_fallback": [], "tasks": {}}}


def test_llm_providers_put_roundtrips_model_flag_and_rejects_invalid_boolean(monkeypatch, tmp_path) -> None:
    from pallas.product.llm.providers_store import clear_providers_store_cache

    store = tmp_path / "llm_providers.json"
    monkeypatch.setattr("pallas.product.llm.providers_store.providers_store_path", lambda: store)
    monkeypatch.setattr("pallas.product.llm.providers_store._read_ai_providers_toml", lambda: None)
    clear_providers_store_cache()
    client = _build_client(monkeypatch)
    body = {
        "providers": [
            {
                "id": "gateway",
                "base_url": "https://example.test/v1",
                "default_model": "model-a",
                "models": [{"name": "model-a", "reasoning_effort_none_on_disable": True}],
            }
        ],
        "routing": {"tasks": {"llm_chat": "gateway"}},
    }

    response = client.put("/pallas/api/common-config/llm/providers", json=body)
    assert response.status_code == 200, response.text
    assert response.json()["data"]["application"] == {
        "saved": True,
        "runtime_status": "unknown",
        "message": "配置已保存；运行状态尚未确认。",
    }
    models = response.json()["data"]["providers"][0]["models"]
    assert models[0]["reasoning_effort_none_on_disable"] is True

    response = client.get("/pallas/api/common-config/llm/providers")
    assert response.status_code == 200, response.text
    models = response.json()["data"]["providers"][0]["models"]
    assert models[0]["reasoning_effort_none_on_disable"] is True

    body["providers"][0]["models"][0]["reasoning_effort_none_on_disable"] = False
    response = client.put("/pallas/api/common-config/llm/providers", json=body)
    assert response.status_code == 200, response.text
    models = response.json()["data"]["providers"][0]["models"]
    assert models[0]["reasoning_effort_none_on_disable"] is False

    before = store.read_bytes()
    body["providers"][0]["models"][0]["reasoning_effort_none_on_disable"] = "false"
    response = client.put("/pallas/api/common-config/llm/providers", json=body)
    assert response.status_code == 400, response.text
    assert "boolean" in response.json()["detail"]
    assert store.read_bytes() == before
    clear_providers_store_cache()


@pytest.mark.parametrize("operation", ["rename_body", "upsert_path"])
def test_provider_ids_over_64_are_rejected_before_save(operation: str, monkeypatch, tmp_path) -> None:
    async def unexpected_call(*_args, **_kwargs):
        pytest.fail("oversized provider IDs must fail before persistence")

    long_id = "x" * 65

    if operation == "rename_body":
        monkeypatch.setattr("pallas.product.llm.ops_api.rename_provider_config", unexpected_call)
        client = _build_client(monkeypatch)
        response = client.put(
            "/pallas/api/common-config/llm/providers/current/rename",
            json={"new_id": long_id},
        )
        assert response.status_code == 422
    else:
        from pallas.product.llm.providers_store import clear_providers_store_cache

        store = tmp_path / "llm_providers.json"
        monkeypatch.setattr("pallas.product.llm.providers_store.providers_store_path", lambda: store)
        monkeypatch.setattr("pallas.product.llm.providers_store._read_ai_providers_toml", lambda: None)
        clear_providers_store_cache()
        client = _build_client(monkeypatch)
        response = client.put(
            f"/pallas/api/common-config/llm/providers/{long_id}",
            json={"id": "valid"},
        )
        assert response.status_code == 400
        assert not store.exists()
        clear_providers_store_cache()


def test_provider_upsert_cache_failure_reports_written_state_safely(monkeypatch, tmp_path) -> None:
    store = tmp_path / "llm_providers.json"
    monkeypatch.setattr("pallas.product.llm.providers_store.providers_store_path", lambda: store)
    monkeypatch.setattr("pallas.product.llm.providers_store._read_ai_providers_toml", lambda: None)
    from pallas.product.llm.providers_store import clear_providers_store_cache

    clear_providers_store_cache()
    monkeypatch.setattr(
        "pallas.product.llm.config.clear_llm_config_cache",
        lambda: (_ for _ in ()).throw(RuntimeError("private-provider-sentinel")),
    )

    response = _build_client(monkeypatch).put(
        "/pallas/api/common-config/llm/providers/gateway",
        json={
            "id": "gateway",
            "base_url": "https://example.test/v1",
            "api_key": "private-provider-sentinel",
            "default_model": "model-a",
        },
    )

    assert store.is_file()
    assert json.loads(store.read_text(encoding="utf-8"))["providers"][0]["api_key"] == "private-provider-sentinel"
    assert response.status_code == 500
    assert response.json()["detail"] == {
        "code": "LLM_CONFIG_SAVE_UNCONFIRMED",
        "save_state": "unknown",
        "write_state": "written",
        "saved_steps": ["providers"],
        "failed_step": "provider_cache_refresh",
        "message": "配置已写入，但运行状态尚未确认。请刷新核对。",
    }
    assert "private-provider-sentinel" not in response.text
    clear_providers_store_cache()


def test_provider_rename_embedding_failure_reports_partial_write_safely(monkeypatch, tmp_path) -> None:
    from pallas.product.llm.providers_store import (
        clear_providers_store_cache,
        load_providers_document,
        save_providers_document,
    )

    store = tmp_path / "llm_providers.json"
    monkeypatch.setattr("pallas.product.llm.providers_store.providers_store_path", lambda: store)
    monkeypatch.setattr("pallas.product.llm.providers_store._read_ai_providers_toml", lambda: None)
    clear_providers_store_cache()
    save_providers_document({
        "providers": [{"id": "old", "api_key": "private-rename-sentinel", "default_model": "model-a"}],
        "routing": {"tasks": {"llm_chat": "old"}},
    })
    monkeypatch.setattr(
        "pallas.core.foundation.config.repo_settings.repo_env_raw_value",
        lambda key: "old" if key == "LLM_EMBEDDING_PROVIDER_ID" else None,
    )
    monkeypatch.setattr(
        "pallas.console.webui.env_sections.apply_webui_env_section_patch",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("private-rename-sentinel")),
    )

    response = _build_client(monkeypatch).put(
        "/pallas/api/common-config/llm/providers/old/rename",
        json={"new_id": "new"},
    )

    document = load_providers_document(refresh=True)
    assert document["providers"][0]["id"] == "new"
    assert document["routing"]["tasks"]["llm_chat"] == "new"
    assert response.status_code == 500
    assert response.json()["detail"] == {
        "code": "LLM_CONFIG_SAVE_UNCONFIRMED",
        "save_state": "partial",
        "write_state": "partial",
        "saved_steps": ["providers"],
        "failed_step": "embedding_provider",
        "message": "部分配置已写入，后续步骤失败。请刷新核对后再操作。",
    }
    assert "private-rename-sentinel" not in response.text
    clear_providers_store_cache()


def test_provider_rename_returns_saved_reload_failure_status(monkeypatch, tmp_path) -> None:
    from pallas.product.llm.providers_store import clear_providers_store_cache, save_providers_document

    store = tmp_path / "llm_providers.json"
    monkeypatch.setattr("pallas.product.llm.providers_store.providers_store_path", lambda: store)
    monkeypatch.setattr("pallas.product.llm.providers_store._read_ai_providers_toml", lambda: None)
    clear_providers_store_cache()
    save_providers_document({
        "providers": [{"id": "old", "default_model": "model-a"}],
        "routing": {"tasks": {"llm_chat": "old"}},
    })
    monkeypatch.setattr(
        "pallas.core.foundation.config.repo_settings.repo_env_raw_value",
        lambda key: "old" if key == "LLM_EMBEDDING_PROVIDER_ID" else None,
    )
    monkeypatch.setattr(
        "pallas.console.webui.env_sections.apply_webui_env_section_patch",
        lambda *_args, **_kwargs: {
            "application": {
                "saved": True,
                "runtime_status": "reload_failed",
                "message": "private-reload-sentinel",
            }
        },
    )

    response = _build_client(monkeypatch).put(
        "/pallas/api/common-config/llm/providers/old/rename",
        json={"new_id": "new"},
    )

    assert response.status_code == 200
    assert response.json()["data"]["application"] == {
        "saved": True,
        "runtime_status": "reload_failed",
        "message": "配置已保存，但后续运行时刷新失败。请刷新核对。",
    }
    assert json.loads(store.read_text(encoding="utf-8"))["providers"][0]["id"] == "new"
    assert "private-reload-sentinel" not in response.text
    clear_providers_store_cache()


def test_legacy_long_provider_id_remains_usable_in_bulk_save_and_upsert(monkeypatch, tmp_path) -> None:
    from pallas.product.llm.providers_store import clear_providers_store_cache

    old_id = "x" * 65
    store = tmp_path / "llm_providers.json"
    monkeypatch.setattr("pallas.product.llm.providers_store.providers_store_path", lambda: store)
    monkeypatch.setattr("pallas.product.llm.providers_store._read_ai_providers_toml", lambda: None)
    store.write_text(
        json.dumps({
            "providers": [{"id": old_id, "kind": "local", "default_model": "legacy-model"}],
            "routing": {"tasks": {"llm_chat": old_id}},
        }),
        encoding="utf-8",
    )
    clear_providers_store_cache()
    client = _build_client(monkeypatch)

    bulk = client.put(
        "/pallas/api/common-config/llm/providers",
        json={
            "providers": [
                {"id": old_id, "kind": "local", "default_model": "legacy-model"},
                {"id": "other", "kind": "local", "default_model": "other-model"},
            ],
            "routing": {"tasks": {"llm_chat": old_id}},
        },
    )
    assert bulk.status_code == 200, bulk.text

    upsert = client.put(
        f"/pallas/api/common-config/llm/providers/{old_id}",
        json={"id": old_id, "kind": "local", "default_model": "updated-model"},
    )
    assert upsert.status_code == 200, upsert.text
    saved = json.loads(store.read_text(encoding="utf-8"))
    assert [row["id"] for row in saved["providers"]] == [old_id, "other"]
    assert saved["providers"][0]["default_model"] == "updated-model"
    assert saved["routing"]["tasks"]["llm_chat"] == old_id
    clear_providers_store_cache()


def test_local_routing_runtime_write_failure_reports_partial_save_safely(monkeypatch, tmp_path) -> None:
    store = tmp_path / "llm_local_routing.json"
    monkeypatch.setattr("pallas.product.llm.local_routing_store.local_routing_store_path", lambda: store)
    from pallas.product.llm.local_routing_store import clear_local_routing_cache

    clear_local_routing_cache()
    monkeypatch.setattr(
        "pallas.product.llm.ollama_admin.set_runtime_model_name",
        lambda _model: (_ for _ in ()).throw(RuntimeError("private-model-sentinel")),
    )

    response = _build_client(monkeypatch).put(
        "/pallas/api/common-config/llm/local-routing",
        json={"llm_model": "private-model-sentinel", "local_multi_model_enabled": False},
    )

    assert json.loads(store.read_text(encoding="utf-8"))["llm_model"] == "private-model-sentinel"
    assert response.status_code == 500
    assert response.json()["detail"] == {
        "code": "LLM_CONFIG_SAVE_UNCONFIRMED",
        "save_state": "partial",
        "write_state": "partial",
        "saved_steps": ["local_routing"],
        "failed_step": "runtime_model",
        "message": "部分配置已写入，后续步骤失败。请刷新核对后再操作。",
    }
    assert "private-model-sentinel" not in response.text
    clear_local_routing_cache()


def test_local_routing_save_reports_unknown_runtime_state(monkeypatch, tmp_path) -> None:
    store = tmp_path / "llm_local_routing.json"
    runtime = tmp_path / "llm_ollama_runtime.json"
    monkeypatch.setattr("pallas.product.llm.local_routing_store.local_routing_store_path", lambda: store)
    monkeypatch.setattr("pallas.product.llm.ollama_admin.ollama_runtime_path", lambda: runtime)
    from pallas.product.llm.local_routing_store import clear_local_routing_cache

    clear_local_routing_cache()
    response = _build_client(monkeypatch).put(
        "/pallas/api/common-config/llm/local-routing",
        json={"llm_model": "qwen3:8b"},
    )

    assert response.status_code == 200, response.text
    assert response.json()["data"]["application"] == {
        "saved": True,
        "runtime_status": "unknown",
        "message": "配置已保存；运行状态尚未确认。",
    }
    assert json.loads(runtime.read_text(encoding="utf-8"))["model"] == "qwen3:8b"
    clear_local_routing_cache()


def test_llm_provider_test_accepts_float_latency(monkeypatch) -> None:
    monkeypatch.setattr("pallas.product.llm.ops_api.probe_provider", _fake_probe_provider)
    client = _build_client(monkeypatch)
    response = client.post("/pallas/api/common-config/llm/providers/local/test")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["ok"] is True
    assert payload["data"]["reachable"] is True
    assert payload["data"]["latency_ms"] == 26.4

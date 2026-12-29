"""Bot 侧 llm providers 事实源。"""

from __future__ import annotations

import json
from pathlib import Path  # noqa: TC003

import pytest

from pallas.product.llm.config import LlmConfig, clear_llm_config_cache
from pallas.product.llm.providers_store import (
    bot_providers_configured,
    clear_providers_store_cache,
    export_providers_for_api,
    load_providers_document,
    resolve_endpoint_for_task,
    save_providers_document,
)
from pallas.product.llm.submit_gate import assess_llm_kernel_submit_gate

def test_provider_revision_reads_single_file_snapshot(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from pallas.product.llm import providers_store as store

    path = tmp_path / "providers.json"
    measured = Mock(wraps=path)
    monkeypatch.setattr(store, "providers_store_path", lambda: measured)
    assert store.providers_store_disk_revision() is None
    path.mkdir()
    assert store.providers_store_disk_revision() is None
    path.rmdir()
    path.write_text("{}")
    info = path.stat()
    measured.reset_mock()
    assert store.providers_store_disk_revision() == (info.st_mtime_ns, 2)
    assert len(measured.mock_calls) == 1


def test_embedding_batch_and_reconfigured_provider(monkeypatch):
    from pallas.product.llm.knowledge import embedding_provider as providers
    from pallas.product.llm.knowledge.embedding_client import parse_embeddings_response

    first = {"index": 0, "embedding": [1]}
    second = {"index": 1, "embedding": [2]}
    assert parse_embeddings_response({"data": [second, first]}) == [[1], [2]]
    for bad in (
        first,
        None,
        {"index": 2, "embedding": [1]},
        {"embedding": [True]},
        {"embedding": [float("nan")]},
        {"embedding": [1, 2]},
    ):
        assert parse_embeddings_response({"data": [first, bad]}) == []
    monkeypatch.setattr(providers, "_provider_cache", {})
    monkeypatch.setattr(providers, "resolve_embedding_provider_name", lambda cfg: "openai")
    monkeypatch.setattr(providers, "resolve_remote_embedding_model", lambda cfg: "model")
    a, b = LlmConfig(), LlmConfig()
    assert providers.get_embedding_provider(a).cfg is a
    assert providers.get_embedding_provider(b).cfg is b


def test_embedding_provider_cache_tracks_endpoint_and_credential_changes(monkeypatch):
    from types import SimpleNamespace

    import httpx

    from pallas.product.llm.knowledge import embedding_provider as providers

    monkeypatch.setattr(providers, "_provider_cache", {})
    cfg = LlmConfig(
        llm_embedding_provider="openai",
        llm_embedding_model="model",
        llm_embedding_provider_id="",
        llm_embedding_base_url="https://first.example",
        llm_embedding_api_key="test-first",
    )
    monkeypatch.setattr(providers, "repo_env_raw_value", lambda key: None)
    monkeypatch.setattr("pallas.product.llm.providers_store.resolve_endpoint_for_task", lambda task: None)
    requests = []

    def post(url, *, headers, **kwargs):
        requests.append((url, headers["Authorization"]))
        return SimpleNamespace(
            raise_for_status=lambda: None, json=lambda: {"data": [{"index": 0, "embedding": [1]}]}
        )

    monkeypatch.setattr(httpx, "post", post)
    first = providers.get_embedding_provider(cfg)
    first.embed_sync(["ping"])
    cfg.llm_embedding_base_url = "https://second.example"
    second = providers.get_embedding_provider(cfg)
    second.embed_sync(["ping"])
    cfg.llm_embedding_api_key = "test-second"
    third = providers.get_embedding_provider(cfg)
    third.embed_sync(["ping"])
    assert first is not second and second is not third
    assert providers.get_embedding_provider(cfg) is third
    assert requests == [
        ("https://first.example/v1/embeddings", "Bearer test-first"),
        ("https://second.example/v1/embeddings", "Bearer test-first"),
        ("https://second.example/v1/embeddings", "Bearer test-second"),
    ]


def test_providers_store_roundtrip(tmp_path: Path, monkeypatch) -> None:
    store = tmp_path / "llm_providers.json"
    monkeypatch.setattr("pallas.product.llm.providers_store.providers_store_path", lambda: store)
    clear_providers_store_cache()
    clear_llm_config_cache()

    saved = save_providers_document({
        "providers": [
            {
                "id": "ds",
                "kind": "remote",
                "base_url": "https://api.deepseek.com",
                "api_key": "sk-test-key",
                "default_model": "deepseek-v4-flash",
                "task_models": {"llm_chat": "deepseek-v4-flash"},
                "model_pricing": {"deepseek-v4-flash": {"price_in": 0.5, "price_out": 1.2}},
            }
        ],
        "routing": {"chain_fallback": ["ds"], "tasks": {"llm_chat": "ds"}, "cost_currency": "cny"},
    })
    assert saved["file_exists"] is True
    assert saved["providers"][0]["api_key_set"] is True
    assert saved["providers"][0]["api_keys"] == []
    assert saved["providers"][0]["api_key"] == ""
    assert saved["providers"][0]["api_key_hints"] == ["sk-tes*****key"]
    assert saved["providers"][0]["api_keys_count"] == 1
    assert saved["providers"][0]["model_pricing"]["deepseek-v4-flash"]["price_in"] == 0.5
    assert saved["routing"]["cost_currency"] == "CNY"

    clear_providers_store_cache()
    endpoint = resolve_endpoint_for_task("llm_chat")
    assert endpoint is not None
    assert endpoint.provider_id == "ds"
    assert endpoint.base_url == "https://api.deepseek.com"
    assert endpoint.api_key == "sk-test-key"
    assert endpoint.model == "deepseek-v4-flash"
    assert bot_providers_configured() is True

    gate = assess_llm_kernel_submit_gate(LlmConfig(llm_base_url="", llm_model=""))
    assert gate.allowed is True

    exported = export_providers_for_api()
    assert exported["providers"][0]["id"] == "ds"
    assert exported["providers"][0]["api_key_set"] is True
    assert exported["providers"][0]["api_keys"] == []
    assert exported["providers"][0]["api_key_hints"] == ["sk-tes*****key"]
    raw = json.loads(store.read_text(encoding="utf-8"))
    assert raw["providers"][0]["api_key"] == "sk-test-key"


def test_providers_store_migrates_legacy_pricing_to_registered_models(tmp_path: Path, monkeypatch) -> None:
    store = tmp_path / "llm_providers.json"
    monkeypatch.setattr("pallas.product.llm.providers_store.providers_store_path", lambda: store)
    clear_providers_store_cache()
    saved = save_providers_document({
        "providers": [
            {
                "id": "ds",
                "base_url": "https://api.deepseek.com",
                "default_model": "deepseek-chat",
                "task_models": {"llm_chat": "deepseek-reasoner"},
                "model_pricing": {"deepseek-reasoner": {"price_in": 1, "price_out": 2}},
            }
        ],
        "routing": {},
    })
    models = saved["providers"][0]["models"]
    assert [model["name"] for model in models] == ["deepseek-chat", "deepseek-reasoner"]
    assert models[1]["pricing_rules"][0]["kind"] == "token"


def test_providers_store_honors_explicit_registered_model_removal(tmp_path: Path, monkeypatch) -> None:
    store = tmp_path / "llm_providers.json"
    monkeypatch.setattr("pallas.product.llm.providers_store.providers_store_path", lambda: store)
    monkeypatch.setattr("pallas.product.llm.providers_store._read_ai_providers_toml", lambda: None)
    clear_providers_store_cache()

    save_providers_document({
        "providers": [
            {
                "id": "gateway",
                "base_url": "https://example.test/v1",
                "default_model": "keep-model",
                "task_models": {"llm_chat": "delete-me"},
                "models": [
                    {"model_id": "keep", "name": "keep-model"},
                    {"model_id": "delete", "name": "delete-me"},
                ],
                "model_pricing": {"delete-me": {"price_in": 1}},
            }
        ],
        "routing": {"tasks": {"llm_chat": "gateway"}},
    })

    save_providers_document({
        "providers": [
            {
                "id": "gateway",
                "base_url": "https://example.test/v1",
                "default_model": "keep-model",
                "task_models": {"llm_chat": "delete-me"},
                "models": [{"model_id": "keep", "name": "keep-model"}],
                "model_pricing": {"delete-me": {"price_in": 1}},
            }
        ],
        "routing": {"tasks": {"llm_chat": "gateway"}},
    })

    clear_providers_store_cache()
    models = load_providers_document()["providers"][0]["models"]

    assert [model["name"] for model in models] == ["keep-model"]


def test_providers_store_always_registers_default_model(tmp_path: Path, monkeypatch) -> None:
    store = tmp_path / "llm_providers.json"
    monkeypatch.setattr("pallas.product.llm.providers_store.providers_store_path", lambda: store)
    clear_providers_store_cache()
    saved = save_providers_document({
        "providers": [
            {
                "id": "ds",
                "base_url": "https://api.deepseek.com",
                "default_model": "deepseek-v4-flash",
                "models": [{"model_id": "other", "name": "other-model"}],
            }
        ],
        "routing": {"tasks": {"llm_chat": "ds"}},
    })
    models = saved["providers"][0]["models"]
    assert [model["name"] for model in models] == ["other-model", "deepseek-v4-flash"]
    default = next(model for model in models if model["name"] == "deepseek-v4-flash")
    assert default["is_default"] is True


def test_endpoint_uses_registered_model_capabilities_and_effort(tmp_path: Path, monkeypatch) -> None:
    store = tmp_path / "llm_providers.json"
    monkeypatch.setattr("pallas.product.llm.providers_store.providers_store_path", lambda: store)
    clear_providers_store_cache()
    save_providers_document({
        "providers": [
            {
                "id": "gateway",
                "base_url": "https://example.test/v1",
                "default_model": "vision-model",
                "task_models": {"llm_chat": "vision-model"},
                "capabilities": ["text"],
                "model_effort": "low",
                "models": [
                    {"name": "vision-model", "capabilities": ["text", "image"], "model_effort": "medium"},
                    {"name": "plain-model", "capabilities": ["text"], "model_effort": "disable"},
                ],
            }
        ],
        "routing": {"tasks": {"llm_chat": "gateway"}},
    })

    endpoint = resolve_endpoint_for_task("llm_chat")

    assert endpoint is not None
    assert endpoint.capabilities == ("text", "image")
    assert endpoint.model_effort == "medium"


def test_endpoint_falls_back_to_provider_capabilities_and_effort(tmp_path: Path, monkeypatch) -> None:
    store = tmp_path / "llm_providers.json"
    monkeypatch.setattr("pallas.product.llm.providers_store.providers_store_path", lambda: store)
    clear_providers_store_cache()
    save_providers_document({
        "providers": [
            {
                "id": "gateway",
                "base_url": "https://example.test/v1",
                "default_model": "plain-model",
                "capabilities": ["text", "image"],
                "model_effort": "high",
                "models": [{"name": "plain-model"}],
            }
        ],
        "routing": {"tasks": {"llm_chat": "gateway"}},
    })

    endpoint = resolve_endpoint_for_task("llm_chat")

    assert endpoint is not None
    assert endpoint.capabilities == ("text", "image")
    assert endpoint.model_effort == "high"


def test_providers_store_preserves_api_key_on_blank_update(tmp_path: Path, monkeypatch) -> None:
    store = tmp_path / "llm_providers.json"
    monkeypatch.setattr("pallas.product.llm.providers_store.providers_store_path", lambda: store)
    clear_providers_store_cache()
    save_providers_document({
        "providers": [
            {
                "id": "ds",
                "kind": "remote",
                "base_url": "https://api.deepseek.com",
                "api_key": "sk-keep",
                "default_model": "m1",
            }
        ],
        "routing": {"tasks": {"llm_chat": "ds"}},
    })
    clear_providers_store_cache()
    save_providers_document({
        "providers": [
            {
                "id": "ds",
                "kind": "remote",
                "base_url": "https://api.deepseek.com",
                "api_key": "",
                "default_model": "m2",
            }
        ],
        "routing": {"tasks": {"llm_chat": "ds"}},
    })
    clear_providers_store_cache()
    doc = load_providers_document()
    assert doc["providers"][0]["api_key"] == "sk-keep"
    assert doc["providers"][0]["default_model"] == "m2"


def test_providers_store_upsert_does_not_touch_other_secrets(tmp_path: Path, monkeypatch) -> None:
    from pallas.product.llm.providers_store import upsert_provider_row

    store = tmp_path / "llm_providers.json"
    monkeypatch.setattr("pallas.product.llm.providers_store.providers_store_path", lambda: store)
    clear_providers_store_cache()
    save_providers_document({
        "providers": [
            {
                "id": "ds",
                "kind": "remote",
                "base_url": "https://api.deepseek.com",
                "api_key": "sk-ds-keep",
                "default_model": "deepseek-v4-flash",
            },
            {
                "id": "AK",
                "kind": "remote",
                "base_url": "https://aigateway.akile.ai",
                "api_key": "sk-ak-keep",
                "default_model": "gpt-x",
            },
        ],
        "routing": {"tasks": {"llm_chat": "ds"}},
    })
    clear_providers_store_cache()
    upsert_provider_row({
        "id": "AK",
        "kind": "remote",
        "base_url": "https://aigateway.akile.ai",
        "api_key": "sk-ak-new",
        "default_model": "gpt-y",
    })
    clear_providers_store_cache()
    doc = load_providers_document()
    by_id = {row["id"]: row for row in doc["providers"]}
    assert by_id["ds"]["api_key"] == "sk-ds-keep"
    assert by_id["AK"]["api_key"] == "sk-ak-new"
    assert by_id["AK"]["default_model"] == "gpt-y"


def test_providers_store_multi_api_keys_and_capabilities(tmp_path: Path, monkeypatch) -> None:
    store = tmp_path / "llm_providers.json"
    monkeypatch.setattr("pallas.product.llm.providers_store.providers_store_path", lambda: store)
    clear_providers_store_cache()
    saved = save_providers_document({
        "providers": [
            {
                "id": "ds",
                "kind": "remote",
                "base_url": "https://api.deepseek.com/v1",
                "api_keys": ["sk-first", "sk-second"],
                "default_model": "m1",
                "capabilities": ["text", "image", "unknown"],
                "model_effort": "high",
            }
        ],
        "routing": {"tasks": {"llm_chat": "ds"}},
    })
    assert saved["providers"][0]["api_keys_count"] == 2
    assert saved["providers"][0]["api_keys"] == []
    assert saved["providers"][0]["api_key_hints"] == ["****", "****"]
    assert saved["providers"][0]["capabilities"] == ["text", "image"]
    assert saved["providers"][0]["model_effort"] == "high"
    clear_providers_store_cache()
    endpoint = resolve_endpoint_for_task("llm_chat")
    assert endpoint is not None
    assert endpoint.api_key == "sk-first"
    assert endpoint.api_keys == ("sk-first", "sk-second")
    assert endpoint.capabilities == ("text", "image")
    assert endpoint.model_effort == "high"
    raw = json.loads(store.read_text(encoding="utf-8"))
    assert raw["providers"][0]["api_keys"] == ["sk-first", "sk-second"]
    assert raw["providers"][0]["api_key"] == "sk-first"

    clear_providers_store_cache()
    save_providers_document({
        "providers": [
            {
                "id": "ds",
                "kind": "remote",
                "base_url": "https://api.deepseek.com/v1",
                "api_key": "",
                "default_model": "m2",
                "capabilities": ["text", "audio"],
            }
        ],
        "routing": {"tasks": {"llm_chat": "ds"}},
    })
    clear_providers_store_cache()
    doc = load_providers_document()
    assert doc["providers"][0]["api_keys"] == ["sk-first", "sk-second"]
    assert doc["providers"][0]["capabilities"] == ["text", "audio"]

    # 空 api_keys 且无 clear 标志：保留密钥（模拟 WebUI PUT 默认注入）
    clear_providers_store_cache()
    save_providers_document({
        "providers": [
            {
                "id": "ds",
                "kind": "remote",
                "base_url": "https://api.deepseek.com/v1",
                "api_key": "",
                "api_keys": [],
                "default_model": "m2b",
            }
        ],
        "routing": {"tasks": {"llm_chat": "ds"}},
    })
    clear_providers_store_cache()
    kept = load_providers_document()
    assert kept["providers"][0]["api_keys"] == ["sk-first", "sk-second"]
    assert kept["providers"][0]["default_model"] == "m2b"

    clear_providers_store_cache()
    save_providers_document({
        "providers": [
            {
                "id": "ds",
                "kind": "remote",
                "base_url": "https://api.deepseek.com/v1",
                "api_keys": [],
                "clear_api_keys": True,
                "default_model": "m3",
            }
        ],
        "routing": {"tasks": {"llm_chat": "ds"}},
    })
    clear_providers_store_cache()
    cleared = load_providers_document()
    assert cleared["providers"][0]["api_keys"] == []
    assert cleared["providers"][0]["api_key"] == ""
    assert cleared["providers"][0]["default_model"] == "m3"


def test_providers_store_anthropic_request_method(tmp_path: Path, monkeypatch) -> None:
    store = tmp_path / "llm_providers.json"
    monkeypatch.setattr("pallas.product.llm.providers_store.providers_store_path", lambda: store)
    clear_providers_store_cache()
    save_providers_document({
        "providers": [
            {
                "id": "claude",
                "kind": "remote",
                "base_url": "https://api.anthropic.com",
                "api_key": "sk-ant-x",
                "default_model": "claude-sonnet-4-5",
                "request_method": "anthropic_messages",
            }
        ],
        "routing": {"tasks": {"llm_chat": "claude"}},
    })
    clear_providers_store_cache()
    endpoint = resolve_endpoint_for_task("llm_chat")
    assert endpoint is not None
    assert endpoint.request_method == "anthropic_messages"
    exported = export_providers_for_api()
    assert exported["providers"][0]["request_method"] == "anthropic_messages"


def test_providers_store_ollama_chat_request_method(tmp_path: Path, monkeypatch) -> None:
    store = tmp_path / "llm_providers.json"
    monkeypatch.setattr("pallas.product.llm.providers_store.providers_store_path", lambda: store)
    clear_providers_store_cache()
    save_providers_document({
        "providers": [
            {
                "id": "ollama",
                "kind": "remote",
                "base_url": "https://ollama.com",
                "api_key": "ollama-key",
                "default_model": "glm-5.3-flash",
                "request_method": "ollama_chat",
            }
        ],
        "routing": {"tasks": {"llm_chat": "ollama"}},
    })
    clear_providers_store_cache()
    endpoint = resolve_endpoint_for_task("llm_chat")
    assert endpoint is not None
    assert endpoint.request_method == "ollama_chat"
    exported = export_providers_for_api()
    assert exported["providers"][0]["request_method"] == "ollama_chat"


def test_resolve_endpoint_candidates_follow_chain_fallback(tmp_path: Path, monkeypatch) -> None:
    from pallas.product.llm.providers_store import resolve_endpoint_candidates_for_task

    store = tmp_path / "llm_providers.json"
    monkeypatch.setattr("pallas.product.llm.providers_store.providers_store_path", lambda: store)
    monkeypatch.setattr("pallas.product.llm.providers_store._read_ai_providers_toml", lambda: None)
    clear_providers_store_cache()
    save_providers_document({
        "providers": [
            {
                "id": "a",
                "kind": "remote",
                "base_url": "https://a.example/v1",
                "api_key": "sk-a",
                "default_model": "ma",
            },
            {
                "id": "b",
                "kind": "remote",
                "base_url": "https://b.example/v1",
                "api_key": "sk-b",
                "default_model": "mb",
            },
        ],
        "routing": {"chain_fallback": ["a", "b"], "tasks": {"llm_chat": "a"}},
    })
    clear_providers_store_cache()
    candidates = resolve_endpoint_candidates_for_task("llm_chat")
    assert [item.provider_id for item in candidates] == ["a", "b"]
    assert candidates[1].model == "mb"


def test_providers_store_reloads_when_disk_revision_changes(tmp_path: Path, monkeypatch) -> None:
    """模拟 hub 写盘、worker 进程内缓存：不显式 clear 也应按 mtime 热载。"""
    store = tmp_path / "llm_providers.json"
    monkeypatch.setattr("pallas.product.llm.providers_store.providers_store_path", lambda: store)
    monkeypatch.setattr("pallas.product.llm.providers_store._read_ai_providers_toml", lambda: None)
    clear_providers_store_cache()
    save_providers_document({
        "providers": [
            {
                "id": "packy",
                "kind": "remote",
                "base_url": "https://packy.example/v1",
                "api_key": "sk-packy",
                "default_model": "m-packy",
            }
        ],
        "routing": {"chain_fallback": ["packy"], "tasks": {"llm_chat": "packy"}},
    })
    first = resolve_endpoint_for_task("llm_chat")
    assert first is not None
    assert first.provider_id == "packy"

    # 另一进程（hub）直接改文件，本进程不走 save_providers_document
    payload = json.loads(store.read_text(encoding="utf-8"))
    payload["providers"] = [
        {
            "id": "ds",
            "kind": "remote",
            "base_url": "https://api.deepseek.com",
            "api_key": "sk-ds",
            "default_model": "deepseek-chat",
            "enabled": True,
            "task_models": {},
            "capabilities": [],
            "model_effort": "",
            "request_method": "chat_completions",
            "model_pricing": {},
        }
    ]
    payload["routing"]["tasks"] = {"llm_chat": "ds"}
    payload["routing"]["chain_fallback"] = ["ds"]
    store.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    second = resolve_endpoint_for_task("llm_chat")
    assert second is not None
    assert second.provider_id == "ds"
    assert second.base_url == "https://api.deepseek.com"


def test_rename_provider_row_updates_row_and_routing_references(tmp_path: Path, monkeypatch) -> None:
    import pytest

    from pallas.product.llm.providers_store import rename_provider_row

    store = tmp_path / "llm_providers.json"
    monkeypatch.setattr("pallas.product.llm.providers_store.providers_store_path", lambda: store)
    monkeypatch.setattr("pallas.product.llm.providers_store._read_ai_providers_toml", lambda: None)
    clear_providers_store_cache()
    save_providers_document({
        "providers": [
            {
                "id": "ds",
                "kind": "remote",
                "base_url": "https://api.deepseek.com",
                "api_key": "sk-ds-keep",
                "default_model": "deepseek-chat",
                "task_models": {"llm_chat": "deepseek-chat"},
            },
            {
                "id": "ak",
                "kind": "remote",
                "base_url": "https://ak.example/v1",
                "api_key": "sk-ak-keep",
                "default_model": "gpt-x",
            },
        ],
        "routing": {
            "chain_fallback": ["ds", "ak"],
            "tasks": {"llm_chat": "ds", "turn_decision": "ak"},
            "tier_backups": {"high": "ds", "low": "ak"},
            "tier_backup_models": {"high": "deepseek-chat"},
            "task_backups": {"llm_chat": "ak"},
            "task_backup_models": {"llm_chat": "gpt-x"},
        },
    })
    clear_providers_store_cache()

    exported = rename_provider_row("ds", "deepseek")

    ids = [row["id"] for row in exported["providers"]]
    assert ids == ["deepseek", "ak"]
    by_id = {row["id"]: row for row in exported["providers"]}
    # 密钥与模型配置整行保留
    assert by_id["deepseek"]["api_key_set"] is True
    assert by_id["deepseek"]["default_model"] == "deepseek-chat"
    routing = exported["routing"]
    assert routing["tasks"] == {"llm_chat": "deepseek", "turn_decision": "ak"}
    assert routing["chain_fallback"] == ["deepseek", "ak"]
    assert routing["tier_backups"] == {"high": "deepseek", "low": "ak"}
    assert routing["task_backups"] == {"llm_chat": "ak"}
    # 模型名引用不属于提供方 ID，原样保留
    assert routing["tier_backup_models"] == {"high": "deepseek-chat"}
    assert routing["task_backup_models"] == {"llm_chat": "gpt-x"}

    clear_providers_store_cache()
    doc = load_providers_document()
    assert doc["routing"]["tasks"]["llm_chat"] == "deepseek"
    endpoint = resolve_endpoint_for_task("llm_chat")
    assert endpoint is not None
    assert endpoint.provider_id == "deepseek"
    assert endpoint.api_key == "sk-ds-keep"

    # 旧名已不存在；改名到已有 ID 报冲突
    with pytest.raises(ValueError, match="not found"):
        rename_provider_row("ds", "other")
    with pytest.raises(ValueError, match="already exists"):
        rename_provider_row("deepseek", "ak")


@pytest.mark.parametrize("operation", ["save", "upsert", "rename"])
def test_provider_id_limit_is_64_and_checked_before_writes(operation: str, tmp_path: Path, monkeypatch) -> None:
    from pallas.product.llm.providers_store import (
        rename_provider_row,
        upsert_provider_row,
    )
    from pallas.product.llm.providers_store import save_providers_document as save_document

    store = tmp_path / "llm_providers.json"
    monkeypatch.setattr("pallas.product.llm.providers_store.providers_store_path", lambda: store)
    monkeypatch.setattr("pallas.product.llm.providers_store._read_ai_providers_toml", lambda: None)
    clear_providers_store_cache()
    long_id = "x" * 65

    if operation == "rename":
        save_document({"providers": [{"id": "old"}]})
        original = store.read_bytes()

    if operation == "save":
        with pytest.raises(ValueError, match="64 characters"):
            save_document({"providers": [{"id": long_id}]})
    elif operation == "upsert":
        with pytest.raises(ValueError, match="64 characters"):
            upsert_provider_row({"id": long_id})
    else:
        with pytest.raises(ValueError, match="64 characters"):
            rename_provider_row("old", long_id)

    if operation == "rename":
        assert store.read_bytes() == original
    else:
        assert not store.exists()


def test_legacy_provider_id_can_be_renamed_to_valid_length(tmp_path: Path, monkeypatch) -> None:
    from pallas.product.llm.providers_store import rename_provider_row
    from pallas.product.llm.providers_store import save_providers_document as save_document

    store = tmp_path / "llm_providers.json"
    old_id = "x" * 65
    monkeypatch.setattr("pallas.product.llm.providers_store.providers_store_path", lambda: store)
    monkeypatch.setattr("pallas.product.llm.providers_store._read_ai_providers_toml", lambda: None)
    store.write_text(
        json.dumps({
            "providers": [{"id": old_id}, {"id": "other", "default_model": "old-model"}],
            "routing": {"tasks": {"llm_chat": old_id}},
        }),
        encoding="utf-8",
    )
    clear_providers_store_cache()

    saved = save_document({
        "providers": [{"id": old_id}, {"id": "other", "default_model": "new-model"}],
        "routing": {"tasks": {"llm_chat": old_id}},
    })
    assert [row["id"] for row in saved["providers"]] == [old_id, "other"]
    assert saved["providers"][1]["default_model"] == "new-model"
    assert saved["routing"]["tasks"]["llm_chat"] == old_id

    renamed = rename_provider_row(old_id, "valid")

    assert renamed["providers"][0]["id"] == "valid"
    assert json.loads(store.read_text(encoding="utf-8"))["providers"][0]["id"] == "valid"


async def test_rename_provider_config_updates_embedding_provider_id(tmp_path: Path, monkeypatch) -> None:
    from pallas.product.llm.model_admin import rename_provider_config

    store = tmp_path / "llm_providers.json"
    monkeypatch.setattr("pallas.product.llm.providers_store.providers_store_path", lambda: store)
    monkeypatch.setattr("pallas.product.llm.providers_store._read_ai_providers_toml", lambda: None)
    clear_providers_store_cache()
    save_providers_document({
        "providers": [
            {
                "id": "ds",
                "kind": "remote",
                "base_url": "https://api.deepseek.com",
                "api_key": "sk-ds",
                "default_model": "deepseek-chat",
            }
        ],
        "routing": {"tasks": {"llm_chat": "ds"}},
    })

    patches: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        "pallas.core.foundation.config.repo_settings.repo_env_raw_value",
        lambda key: "ds" if key == "LLM_EMBEDDING_PROVIDER_ID" else None,
    )
    monkeypatch.setattr(
        "pallas.console.webui.env_sections.apply_webui_env_section_patch",
        lambda section, patch: patches.append((section, dict(patch))),
    )

    await rename_provider_config("ds", "deepseek")

    assert patches == [("llm", {"llm_embedding_provider_id": "deepseek"})]
    clear_providers_store_cache()
    doc = load_providers_document()
    assert doc["providers"][0]["id"] == "deepseek"
    assert doc["routing"]["tasks"]["llm_chat"] == "deepseek"

    # Embedding 指向其他提供方时不应误改
    patches.clear()
    monkeypatch.setattr(
        "pallas.core.foundation.config.repo_settings.repo_env_raw_value",
        lambda key: "ak" if key == "LLM_EMBEDDING_PROVIDER_ID" else None,
    )
    await rename_provider_config("deepseek", "ds")
    assert patches == []


def test_provider_row_preserves_daily_caps(tmp_path: Path, monkeypatch) -> None:
    store = tmp_path / "llm_providers.json"
    monkeypatch.setattr("pallas.product.llm.providers_store.providers_store_path", lambda: store)
    clear_providers_store_cache()
    clear_llm_config_cache()

    save_providers_document({
        "providers": [
            {
                "id": "ds",
                "kind": "remote",
                "base_url": "https://api.deepseek.com",
                "api_key": "sk-test-key",
                "default_model": "deepseek-v4-flash",
                "daily_tokens_cap": 1000000,
                "daily_cost_cap": 5.5,
            }
        ],
        "routing": {"tasks": {"llm_chat": "ds"}},
    })
    clear_providers_store_cache()
    exported = export_providers_for_api()
    row = exported["providers"][0]
    assert row["daily_tokens_cap"] == 1000000
    assert row["daily_cost_cap"] == 5.5

    from pallas.product.llm.providers_store import find_provider

    found = find_provider("ds")
    assert found is not None
    assert found.get("daily_tokens_cap") == 1000000
    assert found.get("daily_cost_cap") == 5.5


def test_registered_model_reasoning_effort_none_on_disable_roundtrip(tmp_path: Path, monkeypatch) -> None:
    from pallas.product.llm.providers_store import (
        provider_model_reasoning_effort_none_on_disable,
    )

    store = tmp_path / "llm_providers.json"
    monkeypatch.setattr("pallas.product.llm.providers_store.providers_store_path", lambda: store)
    monkeypatch.setattr("pallas.product.llm.providers_store._read_ai_providers_toml", lambda: None)
    clear_providers_store_cache()

    saved = save_providers_document({
        "providers": [
            {
                "id": "gateway",
                "base_url": "https://example.test/v1",
                "default_model": "model-off",
                "models": [
                    {"model_id": "on", "name": "model-on", "reasoning_effort_none_on_disable": True},
                    {"model_id": "off", "name": "model-off", "reasoning_effort_none_on_disable": False},
                    {"model_id": "default", "name": "model-default"},
                ],
            }
        ],
        "routing": {"tasks": {"llm_chat": "gateway"}},
    })

    flags = {row["name"]: row["reasoning_effort_none_on_disable"] for row in saved["providers"][0]["models"]}
    assert flags == {"model-on": True, "model-off": False, "model-default": False}

    raw = json.loads(store.read_text(encoding="utf-8"))
    raw_flags = {row["name"]: row["reasoning_effort_none_on_disable"] for row in raw["providers"][0]["models"]}
    assert raw_flags == flags

    loaded = load_providers_document()
    row = loaded["providers"][0]
    assert provider_model_reasoning_effort_none_on_disable(row, "model-on") is True
    assert provider_model_reasoning_effort_none_on_disable(row, "model-off") is False
    assert provider_model_reasoning_effort_none_on_disable(row, "model-default") is False
    assert provider_model_reasoning_effort_none_on_disable(row, "missing-model") is False
    assert (
        provider_model_reasoning_effort_none_on_disable(
            {"id": "direct", "reasoning_effort_none_on_disable": True, "models": [{"name": "model-default"}]},
            "model-default",
        )
        is False
    )


def test_registered_model_flag_survives_omission_and_explicit_false_disables(tmp_path: Path, monkeypatch) -> None:
    from pallas.product.llm.providers_store import upsert_provider_row

    store = tmp_path / "llm_providers.json"
    monkeypatch.setattr("pallas.product.llm.providers_store.providers_store_path", lambda: store)
    monkeypatch.setattr("pallas.product.llm.providers_store._read_ai_providers_toml", lambda: None)
    clear_providers_store_cache()

    def document(models: list[dict]) -> dict:
        return {
            "providers": [
                {
                    "id": "gateway",
                    "base_url": "https://example.test/v1",
                    "default_model": "shared-model",
                    "models": models,
                }
            ],
            "routing": {"tasks": {"llm_chat": "gateway"}},
        }

    def flag() -> bool:
        return load_providers_document()["providers"][0]["models"][0]["reasoning_effort_none_on_disable"]

    save_providers_document(document([{"name": "shared-model", "reasoning_effort_none_on_disable": True}]))
    save_providers_document(document([{"name": "shared-model"}]))
    assert flag() is True

    save_providers_document(document([{"name": "shared-model", "reasoning_effort_none_on_disable": False}]))
    assert flag() is False

    upsert_provider_row(document([{"name": "shared-model", "reasoning_effort_none_on_disable": True}])["providers"][0])
    assert flag() is True
    upsert_provider_row(document([{"name": "shared-model"}])["providers"][0])
    assert flag() is True
    upsert_provider_row(document([{"name": "shared-model", "reasoning_effort_none_on_disable": False}])["providers"][0])
    assert flag() is False


@pytest.mark.parametrize("invalid", ["false", 0, None])
def test_registered_model_flag_rejects_non_boolean_without_writing(
    tmp_path: Path, monkeypatch, invalid: object
) -> None:
    from pallas.product.llm.providers_store import upsert_provider_row

    store = tmp_path / "llm_providers.json"
    monkeypatch.setattr("pallas.product.llm.providers_store.providers_store_path", lambda: store)
    monkeypatch.setattr("pallas.product.llm.providers_store._read_ai_providers_toml", lambda: None)
    clear_providers_store_cache()

    save_providers_document({
        "providers": [
            {
                "id": "gateway",
                "base_url": "https://example.test/v1",
                "default_model": "shared-model",
                "models": [{"name": "shared-model", "reasoning_effort_none_on_disable": True}],
            }
        ],
        "routing": {"tasks": {"llm_chat": "gateway"}},
    })
    before = store.read_bytes()
    document = json.loads(store.read_text(encoding="utf-8"))
    document["providers"][0]["models"][0]["reasoning_effort_none_on_disable"] = invalid

    with pytest.raises(ValueError, match="boolean"):
        save_providers_document(document)
    assert store.read_bytes() == before

    with pytest.raises(ValueError, match="boolean"):
        upsert_provider_row(document["providers"][0])
    assert store.read_bytes() == before
    assert load_providers_document()["providers"][0]["models"][0]["reasoning_effort_none_on_disable"] is True


def test_explicit_task_backup_removal_does_not_inherit_summary(tmp_path: Path, monkeypatch) -> None:
    from pallas.product.llm.providers_store import resolve_endpoint_candidates_for_task
    from pallas.product.llm.task_routing import _chain_fallback_models

    store = tmp_path / "llm_providers.json"
    monkeypatch.setattr("pallas.product.llm.providers_store.providers_store_path", lambda: store)
    monkeypatch.setattr("pallas.product.llm.providers_store._read_ai_providers_toml", lambda: None)
    clear_providers_store_cache()
    providers = [
        {"id": "cpa", "base_url": "https://a.example/v1", "default_model": "gpt-6-luna"},
        {"id": "other", "base_url": "https://b.example/v1", "default_model": "other-model"},
    ]
    saved = save_providers_document({
        "providers": providers,
        "routing": {
            "route_source": "tasks",
            "tasks": {"llm_chat": "cpa", "drunk": "cpa", "turn_decision": "other"},
            "task_backups": {"drunk": "cpa"},
            "task_backup_models": {"drunk": "deepseek/deepseek-flash"},
            "tier_backups": {"high": "cpa"},
            "tier_backup_models": {"high": "deepseek/deepseek-flash"},
            "chain_fallback": ["cpa", "other"],
        },
    })
    assert [e.model for e in resolve_endpoint_candidates_for_task("llm_chat")] == ["gpt-6-luna"]
    assert [e.model for e in resolve_endpoint_candidates_for_task("drunk")] == [
        "gpt-6-luna", "deepseek/deepseek-flash",
    ]
    assert resolve_endpoint_candidates_for_task("turn_decision") == []
    assert _chain_fallback_models(saved, task="llm_chat", primary_provider="cpa", primary_model="gpt-6-luna") == ()
    assert _chain_fallback_models(saved, task="drunk", primary_provider="cpa", primary_model="gpt-6-luna") == (
        "deepseek/deepseek-flash",
    )
    assert [e.provider_id for e in resolve_endpoint_candidates_for_task("memory_episode")] == ["cpa", "other"]


def test_cleared_tier_backup_does_not_inherit_other_tier_primary(tmp_path: Path, monkeypatch) -> None:
    from pallas.product.llm.providers_store import resolve_endpoint_candidates_for_task

    store = tmp_path / "llm_providers.json"
    monkeypatch.setattr("pallas.product.llm.providers_store.providers_store_path", lambda: store)
    monkeypatch.setattr("pallas.product.llm.providers_store._read_ai_providers_toml", lambda: None)
    clear_providers_store_cache()
    save_providers_document({
        "providers": [
            {"id": "a", "base_url": "https://a.example/v1", "default_model": "ma"},
            {"id": "b", "base_url": "https://b.example/v1", "default_model": "mb"},
        ],
        "routing": {
            "route_source": "tiers", "tasks": {"llm_chat": "a", "turn_decision": "b"},
            "tier_backups": {"low": "a"}, "chain_fallback": ["a", "b"],
        },
    })
    assert [e.provider_id for e in resolve_endpoint_candidates_for_task("llm_chat")] == ["a"]
    assert resolve_endpoint_candidates_for_task("turn_decision") == []


def test_model_pricing_currency_preserved_and_usage_partitioned(tmp_path, monkeypatch):
    from pallas.product.llm import daily_budget, token_metrics, usage_ledger
    from pallas.product.llm.model_admin import _tokens_snapshot_from_ledger
    from pallas.product.llm.providers_store import upsert_provider_row
    from pallas.product.llm.token_cost import cost_for_usage, enrich_tokens_cost_fields

    monkeypatch.setattr("pallas.product.llm.providers_store.providers_store_path", lambda: tmp_path / "providers.json")
    monkeypatch.setattr("pallas.product.llm.providers_store._read_ai_providers_toml", lambda: None)
    monkeypatch.setattr(daily_budget, "_budget_path", lambda name: tmp_path / f"{name}.json")
    token_metrics.clear_llm_token_metrics_for_tests()
    clear_providers_store_cache()
    pricing = [{"id": "price", "kind": "per_request", "price_per_request": 1}]
    try:
        saved = save_providers_document({
            "providers": [{
                "id": "ds",
                "base_url": "https://example.test/v1",
                "default_model": "legacy",
                "models": [
                    {"name": "legacy", "pricing_rules": pricing},
                    {"name": "explicit", "pricing_rules": pricing, "pricing_currency": "usd"},
                ],
            }],
            "routing": {"cost_currency": "CNY"},
        })
        assert saved["providers"][0]["models"][1]["pricing_currency"] == "USD"
        # Older clients omitting the field do not erase the explicit model currency.
        provider = saved["providers"][0]
        provider["models"][1].pop("pricing_currency")
        saved = upsert_provider_row(provider)
        assert saved["providers"][0]["models"][1]["pricing_currency"] == "USD"
        for model, currency in (("legacy", "CNY"), ("explicit", "USD")):
            assert cost_for_usage(provider_id="ds", model=model, prompt_tokens=7, completion_tokens=3) == (1.0, currency)
            token_metrics.record_llm_token_usage(task="llm_chat", provider="ds", model=model, prompt_tokens=7, completion_tokens=3, group_id=42)
        day = token_metrics.today_key()
        live = token_metrics.llm_token_metrics_snapshot()
        ledger = usage_ledger.aggregate_day_from_ledger(day)
        assert ledger is not None
        for tokens in (live, ledger, _tokens_snapshot_from_ledger(ledger)):
            assert tokens["cost_total"] == 0
            assert tokens["cost_mixed"] is True
            assert tokens["total_tokens"] == 20
            assert {key: part["cost_total"] for key, part in tokens["by_currency"].items()} == {"CNY": 1, "USD": 1}
            assert tokens["by_group"]["42"]["by_currency"]["USD"]["total_tokens"] == 10
            assert tokens["by_task"]["llm_chat"]["by_currency"]["CNY"]["cost_total"] == 1
            assert enrich_tokens_cost_fields(tokens)["cost_total"] == 0
        assert daily_budget.used_today("provider", key="ds")["cost_mixed"] == 1
        # A new currency does not re-label existing ledger charges.
        saved["routing"]["cost_currency"] = "EUR"
        save_providers_document(saved)
        assert cost_for_usage(provider_id="ds", model="legacy", prompt_tokens=7, completion_tokens=3) == (1.0, "EUR")
        assert cost_for_usage(provider_id="ds", model="explicit", prompt_tokens=7, completion_tokens=3) == (1.0, "USD")
        assert usage_ledger.aggregate_day_from_ledger(day)["by_currency"]["CNY"]["cost_total"] == 1
        assert enrich_tokens_cost_fields({"cost_total": 2}) == {"cost_total": 2.0}
        saved["providers"][0]["daily_cost_cap"] = 10
        with pytest.raises(ValueError, match="费用上限"):
            save_providers_document(saved)
    finally:
        token_metrics.clear_llm_token_metrics_for_tests()
        clear_providers_store_cache()


@pytest.mark.asyncio
async def test_ollama_pull_does_not_persist_to_recreated_provider(tmp_path, monkeypatch):
    from pallas.product.llm import local_routing_store, model_admin, ollama_admin, providers_store

    monkeypatch.setattr(providers_store, "providers_store_path", lambda: tmp_path / "providers.json")
    monkeypatch.setattr(local_routing_store, "local_routing_store_path", lambda: tmp_path / "local.json")
    monkeypatch.setattr(ollama_admin, "ollama_runtime_path", lambda: tmp_path / "runtime.json")
    providers_store.clear_providers_store_cache()
    local_routing_store.clear_local_routing_cache()
    a = {"id": "a", "kind": "local", "base_url": "http://localhost:11434", "default_model": "original"}
    providers_store.save_providers_document({"providers": [a], "routing": {}})

    async def pull_and_recreate(base_url, model, **kwargs):
        assert base_url == a["base_url"]
        providers_store.save_providers_document({"providers": [], "routing": {}})
        providers_store.upsert_provider_row(a)

    monkeypatch.setattr(ollama_admin, "pull_ollama_model", pull_and_recreate)
    try:
        with pytest.raises(ValueError, match="已变更"):
            await model_admin.switch_runtime_model("should-not-persist", provider_id="a")
        config = await model_admin.fetch_local_routing_config(provider_id="a")
        assert config["llm_model"] == "original"
    finally:
        providers_store.clear_providers_store_cache()
        local_routing_store.clear_local_routing_cache()


@pytest.mark.asyncio
async def test_native_ollama_gpu_setting_applies_only_to_selected_instance(tmp_path, monkeypatch):
    from pallas.product.llm import local_routing_store, model_admin, ollama_admin, providers_store
    from pallas.product.llm.provider_client import complete_chat_message

    monkeypatch.setattr(providers_store, "providers_store_path", lambda: tmp_path / "providers.json")
    monkeypatch.setattr(local_routing_store, "local_routing_store_path", lambda: tmp_path / "local.json")
    monkeypatch.setattr(ollama_admin, "ollama_runtime_path", lambda: tmp_path / "runtime.json")
    providers_store.clear_providers_store_cache()
    local_routing_store.clear_local_routing_cache()
    a = {
        "id": "a", "kind": "local", "base_url": "http://localhost:11434",
        "default_model": "a-model", "request_method": "ollama_chat",
    }
    b = {**a, "id": "b", "base_url": "http://localhost:11435", "default_model": "b-model"}
    providers_store.save_providers_document({"providers": [a, b], "routing": {"tasks": {"llm_chat": "a", "drunk": "b"}}})
    requests = []

    class FakeResponse:
        status_code = 200

        def json(self):
            return {"message": {"role": "assistant", "content": "ok"}}

    class FakeClient:
        async def post(self, url, json=None, **kwargs):
            requests.append((url, json))
            return FakeResponse()

    async def get_client():
        return FakeClient()

    monkeypatch.setattr("pallas.product.llm.provider_client.get_llm_shared_httpx_client", get_client)
    try:
        result = await model_admin.set_runtime_num_gpu(12, provider_id="a")
        assert result["num_gpu_supported"]
        await model_admin.set_runtime_num_gpu(23, provider_id="b")
        for task in ("llm_chat", "drunk"):
            await complete_chat_message(
                [{"role": "user", "content": "test"}], model="", task=task, cfg=LlmConfig(llm_chat_enabled=True),
            )
        assert [(url, payload["model"], payload["options"]["num_gpu"]) for url, payload in requests] == [
            ("http://localhost:11434/api/chat", "a-model", 12),
            ("http://localhost:11435/api/chat", "b-model", 23),
        ]
        # No protocol migration on ordinary compatible local providers; GPU remains a stored parameter.
        providers_store.upsert_provider_row({**a, "request_method": "chat_completions"})
        status = await model_admin.set_runtime_num_gpu(10, provider_id="a")
        assert not status["num_gpu_supported"]
        assert providers_store.resolve_endpoint_for_task("llm_chat").request_method == "chat_completions"
    finally:
        providers_store.clear_providers_store_cache()
        local_routing_store.clear_local_routing_cache()


@pytest.mark.asyncio
async def test_legacy_ollama_without_generation_allows_parallel_state_save_during_pull(tmp_path, monkeypatch):
    from pallas.product.llm import local_routing_store, model_admin, ollama_admin, providers_store

    store = tmp_path / "providers.json"
    monkeypatch.setattr(providers_store, "providers_store_path", lambda: store)
    monkeypatch.setattr(local_routing_store, "local_routing_store_path", lambda: tmp_path / "local.json")
    monkeypatch.setattr(ollama_admin, "ollama_runtime_path", lambda: tmp_path / "runtime.json")
    providers_store.clear_providers_store_cache()
    local_routing_store.clear_local_routing_cache()
    store.write_text(
        json.dumps(
            {
                "version": 1,
                "providers": [
                    {"id": "a", "kind": "local", "base_url": "http://localhost:11434", "default_model": "old"}
                ],
                "routing": {},
            }
        ),
        encoding="utf-8",
    )

    async def pull_with_parallel_gpu_save(base_url, model, **kwargs):
        assert base_url == "http://localhost:11434"
        await model_admin.set_runtime_num_gpu(16, provider_id="a")

    monkeypatch.setattr(ollama_admin, "pull_ollama_model", pull_with_parallel_gpu_save)
    try:
        result = await model_admin.switch_runtime_model("new-model", provider_id="a")
        assert result["model"] == "new-model"
        assert result["num_gpu"] == 16
    finally:
        providers_store.clear_providers_store_cache()
        local_routing_store.clear_local_routing_cache()


def test_private_provider_seed_and_replace(tmp_path, monkeypatch):
    import os
    from pallas.product.llm import providers_store as store

    path = tmp_path / "providers.json"
    row = {"id": "remote", "kind": "remote", "base_url": "https://example.org", "api_key": "sk-first"}
    monkeypatch.setattr(store, "providers_store_path", lambda: path)
    monkeypatch.setattr(store, "_read_ai_providers_toml", lambda: {"providers": [row]})
    original = os.umask(0)
    try:
        store.load_providers_document(refresh=True)
        for key in ("sk-first", "sk-second"):
            if key == "sk-second":
                store.upsert_provider_row({**row, "api_key": key})
            assert key in path.read_text()
            if os.name == "posix":
                assert path.stat().st_mode & 0o777 == 0o600
    finally:
        os.umask(original)
        store.clear_providers_store_cache()


def test_model_cost_matches_case_before_currency_and_rules():
    from pallas.product.llm.token_cost import cost_for_usage

    provider = {
        "id": "p", "model_pricing": {"Foo": {"price_in": 2}, "foo": {"price_in": 3}},
        "models": [
            {"name": "Foo", "pricing_currency": "USD"},
            {"name": "foo", "pricing_currency": "CNY",
             "pricing_rules": [{"kind": "per_request", "price_per_request": 4}]},
        ],
    }

    def cost(model):
        return cost_for_usage(provider_id="p", model=model, prompt_tokens=1000000, completion_tokens=0,
                              doc={"providers": [provider], "routing": {"cost_currency": "EUR"}})

    assert cost("foo") == (4, "CNY")
    assert cost("Foo") == (2, "USD")
    assert cost("FOO") == (0, "EUR")
    del provider["model_pricing"]["Foo"]
    provider["models"].pop(0)
    assert cost("FOO") == (4, "CNY")

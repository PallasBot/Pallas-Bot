from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from packages.pb_webui import extended_api as mod
from packages.pb_webui.config import Config

SING_DEFAULTS_PATH = "/pallas/api/common-config/llm/media-models/sing/defaults"


def _build_client(monkeypatch) -> TestClient:
    monkeypatch.setattr(mod, "_check_pallas_write_token", lambda *a, **k: None)
    monkeypatch.setattr(mod, "_require_pallas_token_configured", lambda *a, **k: None)
    monkeypatch.setattr(mod, "ensure_console_metrics_hooks", lambda: None)
    app = FastAPI()
    mod.register_extended_api(app, api_base="/pallas/api", plugin_config=Config())
    return TestClient(app)


def test_sing_defaults_accepts_cache_settings_only(monkeypatch) -> None:
    received: dict[str, object] = {}
    defaults = {
        "default_speaker": "pallas",
        "preferred_backend": "ddsp-svc",
        "speaker_backends": {"pallas": "ddsp-svc"},
        "song_cache_days": 90,
        "song_cache_size": 250,
        "writable": True,
    }

    async def fake_put_sing_defaults(body):
        received.update(body)
        return defaults

    monkeypatch.setattr("pallas.product.llm.ops_api.put_sing_defaults", fake_put_sing_defaults)

    client = _build_client(monkeypatch)
    response = client.put(
        SING_DEFAULTS_PATH,
        json={"song_cache_days": 90, "song_cache_size": 250},
    )

    assert response.status_code == 200, response.text
    assert received == {"song_cache_days": 90, "song_cache_size": 250}
    assert response.json() == {"ok": True, "data": defaults}


def test_sing_defaults_rejects_invalid_cache_settings(monkeypatch) -> None:
    client = _build_client(monkeypatch)

    for body in (
        {"song_cache_days": 0},
        {"song_cache_days": 3651},
        {"song_cache_size": -1},
        {"song_cache_size": 10001},
        {"song_cache_days": True},
        {"song_cache_days": "90"},
        {"song_cache_size": 2.5},
    ):
        response = client.put(SING_DEFAULTS_PATH, json=body)
        assert response.status_code == 422, response.text


def test_sing_defaults_rejects_empty_body(monkeypatch) -> None:
    client = _build_client(monkeypatch)

    response = client.put(SING_DEFAULTS_PATH, json={})

    assert response.status_code == 400, response.text


def test_llm_history_stats_and_clear(monkeypatch) -> None:
    async def fake_stats(*, bot_id=None, group_id=None, limit=200):
        return {"available": True, "session_count": 2, "turn_total": 9}

    async def fake_clear(*, bot_id, group_id, user_id=None):
        return {"scope": "user", "bot_id": bot_id, "group_id": group_id, "user_id": user_id, "deleted": 3}

    monkeypatch.setattr("pallas.product.llm.ops_api.build_llm_history_stats", fake_stats)
    monkeypatch.setattr("pallas.product.llm.ops_api.clear_llm_history_session", fake_clear)

    client = _build_client(monkeypatch)
    stats = client.get("/pallas/api/common-config/llm/history/stats", params={"bot_id": 1})
    assert stats.status_code == 200, stats.text
    assert stats.json()["data"]["session_count"] == 2

    cleared = client.post(
        "/pallas/api/common-config/llm/history/session/clear",
        json={"bot_id": 1, "group_id": 2, "user_id": 3},
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["data"]["deleted"] == 3


def test_llm_history_inject_and_compact(monkeypatch) -> None:
    async def fake_inject(**kwargs):
        return {"ok": True, **kwargs}

    async def fake_compact(**kwargs):
        return {"ok": True, "keep_messages": 16, **{k: kwargs[k] for k in ("bot_id", "group_id", "user_id")}}

    monkeypatch.setattr("pallas.product.llm.ops_api.inject_llm_history_message", fake_inject)
    monkeypatch.setattr("pallas.product.llm.ops_api.compact_llm_history_session", fake_compact)

    client = _build_client(monkeypatch)
    injected = client.post(
        "/pallas/api/common-config/llm/history/session/inject",
        json={"bot_id": 1, "group_id": 0, "user_id": 9, "content": "hello", "role": "user"},
    )
    assert injected.status_code == 200, injected.text
    assert injected.json()["data"]["ok"] is True

    compacted = client.post(
        "/pallas/api/common-config/llm/history/session/compact",
        json={"bot_id": 1, "group_id": 0, "user_id": 9, "summary": "聊过天气"},
    )
    assert compacted.status_code == 200, compacted.text
    assert compacted.json()["data"]["ok"] is True


def test_memory_ops_retrieve_clear_lifecycle(monkeypatch, tmp_path) -> None:
    async def fake_preview(bot_id, group_id, query, *, cfg=None):
        return {"query": query, "hits": [{"id": 7, "content": "银灰是我推"}], "prompt_text": "x", "hit_count": 1}

    async def fake_clear(*, bot_id, group_id=None, dry_run=False):
        return {"deleted": 4, "dry_run": dry_run, "bot_id": bot_id, "group_id": group_id}

    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    monkeypatch.setattr("pallas.product.llm.ops_api.preview_memory_retrieve", fake_preview)
    monkeypatch.setattr("pallas.product.llm.ops_api.clear_memory_entries", fake_clear)

    client = _build_client(monkeypatch)
    retrieved = client.post(
        "/pallas/api/llm/conversation-kernel/memory/retrieve",
        json={"bot_id": 1, "group_id": 2, "query": "银灰"},
    )
    assert retrieved.status_code == 200, retrieved.text
    assert retrieved.json()["data"]["hit_count"] == 1

    cleared = client.post(
        "/pallas/api/llm/conversation-kernel/memory/clear",
        json={"bot_id": 1, "group_id": 2, "dry_run": True},
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["data"]["deleted"] == 4

    life = client.post(
        "/pallas/api/llm/conversation-kernel/memory/lifecycle",
        json={"id": 7, "action": "reinforce", "entity_tags": ["银灰"]},
    )
    assert life.status_code == 200, life.text
    assert life.json()["data"]["weight"] >= 1.0


def test_memory_delete_correct_and_lifecycle_forget_preview(monkeypatch, tmp_path) -> None:
    calls: list[tuple[str, object]] = []

    async def fake_forget(entry_id, *, bot_id=None, dry_run=False):
        calls.append(("forget", (entry_id, bot_id, dry_run)))
        return {
            "id": entry_id,
            "bot_id": bot_id,
            "group_id": 2,
            "forgotten": not dry_run,
            "deleted": not dry_run,
            "preview_only": dry_run,
            "graph": {"matched": 1, "detached": 0, "invalidated": 1, "edges": []},
        }

    async def fake_correct(entry_id, content, *, bot_id=None, dry_run=False):
        calls.append(("correct", (entry_id, content, bot_id, dry_run)))
        if content == "blocked":
            raise ValueError("memory content blocked")
        return {"entry": {"id": entry_id, "content": content}, "corrected": not dry_run, "graph": {"matched": 0}}

    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    monkeypatch.setattr("packages.pb_webui.llm_product_api.forget_memory_entry", fake_forget)
    monkeypatch.setattr("packages.pb_webui.llm_product_api.correct_memory_entry", fake_correct)
    monkeypatch.setattr("pallas.product.llm.ops_api.forget_memory_entry", fake_forget)

    client = _build_client(monkeypatch)
    preview = client.post(
        "/pallas/api/llm/conversation-kernel/memory/delete",
        json={"id": 7, "bot_id": 1, "dry_run": True},
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["data"]["preview_only"] is True

    deleted = client.post(
        "/pallas/api/llm/conversation-kernel/memory/delete",
        json={"id": 7, "bot_id": 1},
    )
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["data"]["deleted"] is True

    lifecycle_forget = client.post(
        "/pallas/api/llm/conversation-kernel/memory/lifecycle",
        json={"id": 7, "bot_id": 1, "action": "forget", "preview_only": True},
    )
    assert lifecycle_forget.status_code == 200, lifecycle_forget.text
    assert lifecycle_forget.json()["data"]["preview_only"] is True

    corrected = client.post(
        "/pallas/api/llm/conversation-kernel/memory/correct",
        json={"id": 7, "bot_id": 1, "content": "新的记忆内容"},
    )
    assert corrected.status_code == 200, corrected.text
    assert corrected.json()["data"]["corrected"] is True

    blocked = client.post(
        "/pallas/api/llm/conversation-kernel/memory/correct",
        json={"id": 7, "bot_id": 1, "content": "blocked"},
    )
    assert blocked.status_code == 400

    assert calls == [
        ("forget", (7, 1, True)),
        ("forget", (7, 1, False)),
        ("forget", (7, 1, True)),
        ("correct", (7, "新的记忆内容", 1, False)),
        ("correct", (7, "blocked", 1, False)),
    ]


def test_memory_preferences_and_mid_term(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))

    async def fake_mid(*, bot_id, group_id=None, user_id=None, limit=50):
        return [{"bot_id": bot_id, "group_id": 0, "user_id": 1, "summary": "聊过猫", "created_at": 1}]

    monkeypatch.setattr("pallas.product.llm.ops_api.list_mid_term_summaries", fake_mid)

    client = _build_client(monkeypatch)
    created = client.post(
        "/pallas/api/llm/conversation-kernel/memory/preferences",
        json={"bot_id": 1, "group_id": 0, "rule": "少提考试", "polarity": "dont"},
    )
    assert created.status_code == 200, created.text
    pref_id = created.json()["data"]["id"]

    listed = client.get("/pallas/api/llm/conversation-kernel/memory/preferences", params={"bot_id": 1})
    assert listed.status_code == 200, listed.text
    assert listed.json()["data"]["count"] == 1

    deleted = client.post(
        "/pallas/api/llm/conversation-kernel/memory/preferences/delete",
        json={"id": pref_id},
    )
    assert deleted.status_code == 200, deleted.text

    mid = client.get("/pallas/api/llm/conversation-kernel/mid-term", params={"bot_id": 1})
    assert mid.status_code == 200, mid.text
    assert mid.json()["data"]["items"][0]["summary"] == "聊过猫"


def test_session_memory_config_subset_get(monkeypatch) -> None:
    from pallas.product.llm.ops_config import LlmMemoryOpsConfig, LlmSessionOpsConfig

    monkeypatch.setattr(
        "pallas.product.llm.ops_api.get_llm_session_ops_config",
        lambda: LlmSessionOpsConfig(llm_session_user_window=22),
    )
    monkeypatch.setattr(
        "pallas.product.llm.ops_api.get_llm_memory_ops_config",
        lambda: LlmMemoryOpsConfig(llm_memory_rag_top_k=5),
    )
    client = _build_client(monkeypatch)
    session = client.get("/pallas/api/common-config/llm/session")
    assert session.status_code == 200, session.text
    assert session.json()["data"]["llm_session_user_window"] == 22

    memory = client.get("/pallas/api/common-config/llm/memory")
    assert memory.status_code == 200, memory.text
    assert memory.json()["data"]["llm_memory_rag_top_k"] == 5


MEMORY_PATH = "/pallas/api/common-config/llm/memory"


def _isolate_repo_settings(tmp_path, monkeypatch):
    import os

    from pallas.core.foundation.config import repo_settings as rs
    from pallas.core.foundation.config import webui_export_toml
    from pallas.product.llm.config import clear_llm_config_cache

    baseline = dict(os.environ)
    webui_file = tmp_path / "webui.json"
    monkeypatch.setattr(rs, "repo_webui_settings_path", lambda: webui_file)
    monkeypatch.setattr(rs, "repo_config_path", lambda: tmp_path / "pallas.toml")
    monkeypatch.setattr(rs, "repo_env_path", lambda: tmp_path / ".env")
    monkeypatch.setattr(rs, "_load_legacy_dotenv_upper", dict)
    monkeypatch.setattr(webui_export_toml, "repo_webui_export_toml_path", lambda: tmp_path / "export.toml")
    for key in list(os.environ):
        if key.upper().startswith((
            "LLM_", "TAVILY_", "WEB_SEARCH_", "KEENABLE_", "TINYFISH_", "DEEPSEEK_SEARCH_",
            "ANYSEARCH_", "FIRECRAWL_", "EXA_", "BOCHA_", "JINA_", "BRAVE_", "STEPSEARCH_", "SEARCHAPI_",
        )):
            monkeypatch.delenv(key, raising=False)
    rs.clear_merged_repo_settings_cache()
    clear_llm_config_cache()

    def restore() -> None:
        monkeypatch.undo()
        os.environ.clear()
        os.environ.update(baseline)
        rs.clear_merged_repo_settings_cache()
        clear_llm_config_cache()

    return webui_file, restore


def test_memory_ops_put_accepts_partial_body(monkeypatch, tmp_path) -> None:
    import json

    webui_file, restore = _isolate_repo_settings(tmp_path, monkeypatch)
    try:
        client = _build_client(monkeypatch)
        response = client.put(
            MEMORY_PATH,
            json={
                "llm_memory_graph_extract_enabled": False,
                "llm_relationship_affinity_silence_max_penalty": 12,
            },
        )
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert data["llm_memory_graph_extract_enabled"] is False
        assert data["llm_relationship_affinity_silence_max_penalty"] == 12
        assert data["application"] == {
            "saved": True,
            "runtime_status": "unknown",
            "message": "配置已保存，但无法确认完整运行态已更新。",
        }

        stored = json.loads(webui_file.read_text(encoding="utf-8"))["env"]
        assert stored["LLM_MEMORY_GRAPH_EXTRACT_ENABLED"] == "false"
        assert stored["LLM_RELATIONSHIP_AFFINITY_SILENCE_MAX_PENALTY"] == "12"
        assert "LLM_CHAT_ENABLED" not in stored

        readback = client.get(MEMORY_PATH)
        assert readback.status_code == 200, readback.text
        assert readback.json()["data"]["llm_relationship_affinity_silence_max_penalty"] == 12
    finally:
        restore()


def test_session_ops_put_returns_common_config_application_status(monkeypatch, tmp_path) -> None:
    webui_file, restore = _isolate_repo_settings(tmp_path, monkeypatch)
    try:
        client = _build_client(monkeypatch)
        response = client.put(
            "/pallas/api/common-config/llm/session",
            json={"llm_session_user_window": 22},
        )

        assert response.status_code == 200, response.text
        assert response.json()["data"]["application"]["runtime_status"] == "unknown"
        assert webui_file.exists()
    finally:
        restore()


def test_memory_ops_dto_covers_and_matches_llm_model_defaults() -> None:
    from pallas.product.llm.ops_config import MEMORY_FIELD_NAMES, LlmMemoryOpsConfig
    from pallas.product.llm.webui_config import LlmWebuiConfig

    missing = [name for name in MEMORY_FIELD_NAMES if name not in LlmMemoryOpsConfig.model_fields]
    assert not missing, f"memory DTO 缺字段: {missing}"

    drift = []
    for name in MEMORY_FIELD_NAMES:
        dto_default = LlmMemoryOpsConfig.model_fields[name].get_default(call_default_factory=True)
        model_default = LlmWebuiConfig.model_fields[name].get_default(call_default_factory=True)
        if dto_default != model_default:
            drift.append((name, dto_default, model_default))
    assert not drift, f"memory DTO 默认值与 LlmWebuiConfig 不一致: {drift}"


def test_memory_ops_covers_all_memory_panel_fields() -> None:
    from pallas.product.llm.ops_config import MEMORY_FIELD_NAMES
    from pallas.product.llm.webui_ui import MEMORY_FIELD_NAMES as UI_FIELDS

    assert set(UI_FIELDS) <= set(MEMORY_FIELD_NAMES)


def test_base_prompt_content_returns_original_separately_and_requires_token(monkeypatch, tmp_path) -> None:
    from importlib import import_module

    from fastapi import HTTPException

    from pallas.product.persona import base_prompt_override

    compile_persona_prompt = import_module("pallas.product.persona.compile_persona_prompt")

    original = tmp_path / "builtin.md"
    original.write_text("内置正文\n第二行\n", encoding="utf-8")
    monkeypatch.setattr(compile_persona_prompt, "resolve_base_system_prompt_path", lambda: original)
    monkeypatch.setattr(base_prompt_override, "base_prompt_override_path", lambda: tmp_path / "override.json")
    client = _build_client(monkeypatch)
    path = "/pallas/api/common-config/llm/persona/base-prompt"

    def check_token(_config, *, x_pallas_token, token):
        if (x_pallas_token or token) != "test-token":
            raise HTTPException(status_code=401, detail="Invalid token")

    monkeypatch.setattr(mod, "_check_pallas_write_token", check_token)
    headers = {"X-Pallas-Token": "test-token"}
    assert client.post(f"{path}/content").status_code == 401
    saved = client.post(f"{path}/save", json={"mode": "replace", "text": "自定义正文"}, headers=headers)
    assert saved.status_code == 200, saved.text
    content = client.post(f"{path}/content", headers=headers).json()["data"]
    assert content["builtin_text"] == "内置正文\n第二行"
    assert content["text"] == "自定义正文"
    assert "builtin_text" not in client.get(path, headers=headers).json()["data"]
    original.unlink()
    assert client.post(f"{path}/content", headers=headers).json()["data"]["builtin_text"] is None


def test_memory_changes_filters_before_limit_without_rebuilding_snapshots(monkeypatch) -> None:
    from pallas.product.llm.memory import timeline

    seen = []

    def event(id_, group, time, source):
        return {
            "id": id_,
            "bot_id": 10001,
            "group_id": group,
            "time": time,
            "category": "memory",
            "action": "updated",
            "source": source,
        }

    async def snapshots(*, bot_id, group_id):
        seen.append((bot_id, group_id))
        return [event("current", 12, 5, "state")]

    monkeypatch.setattr(timeline, "_collect_state_events", snapshots)
    monkeypatch.setattr(
        timeline,
        "_read_events",
        lambda: [event("other-group", 34, 4, "audit"), event("change", 12, 3, "audit")],
    )
    client = _build_client(monkeypatch)
    path = "/pallas/api/llm/conversation-kernel/memory/timeline"
    params = {"bot_id": 10001, "group_id": 12, "limit": 1}

    changes = client.get(path, params={**params, "changes_only": True}).json()["data"]
    assert changes["changes_only"] is True
    assert [row["id"] for row in changes["items"]] == ["change"]
    assert seen == []
    mixed = client.get(path, params=params).json()["data"]
    assert [row["id"] for row in mixed["items"]] == ["current"]
    assert seen == [(10001, 12)]


def test_ollama_scoped_console_operations_and_legacy_migration(monkeypatch, tmp_path) -> None:
    import json

    from pallas.product.llm import local_routing_store, ollama_admin, providers_store

    registry = tmp_path / "providers.json"
    routing = tmp_path / "routing.json"
    runtime = tmp_path / "runtime.json"
    a = {"id": "a", "kind": "local", "base_url": "http://localhost:11434", "default_model": "original"}
    b = {
        "id": "b", "kind": "local", "base_url": "http://localhost:11435",
        "default_model": "b-default", "request_method": "ollama_chat",
        "task_models": {"drunk": "b-explicit"},
    }
    remote = {"id": "remote", "kind": "remote", "base_url": "https://remote.invalid", "default_model": "remote"}
    disabled = {"id": "disabled", "kind": "local", "enabled": False}
    routes = {"tasks": {"llm_chat": "b", "drunk": "b"}, "task_backups": {"llm_chat": "a"},
              "task_backup_models": {"llm_chat": "a-explicit"}}
    registry.write_text(json.dumps({"providers": [a, b, remote, disabled], "routing": routes}))
    routing.write_text(json.dumps({"llm_model": "legacy-a"}))
    runtime.write_text(json.dumps({"model": "legacy-a", "num_gpu": 7}))
    monkeypatch.setattr(providers_store, "providers_store_path", lambda: registry)
    monkeypatch.setattr(local_routing_store, "local_routing_store_path", lambda: routing)
    monkeypatch.setattr(ollama_admin, "ollama_runtime_path", lambda: runtime)
    providers_store.clear_providers_store_cache()
    local_routing_store.clear_local_routing_cache()
    calls = []

    async def ping(base, **kwargs):
        return True

    async def pull(base, model, **kwargs):
        calls.append(("pull", base, model))

    async def reload(base, model, **kwargs):
        calls.append(("reload", base, model, kwargs["num_gpu"]))

    async def unload(base, model, **kwargs):
        calls.append(("unload", base, model))

    monkeypatch.setattr(ollama_admin, "ping_ollama", ping)
    monkeypatch.setattr(ollama_admin, "pull_ollama_model", pull)
    monkeypatch.setattr(ollama_admin, "reload_ollama_model", reload)
    monkeypatch.setattr(ollama_admin, "unload_ollama_model", unload)
    client = _build_client(monkeypatch)
    path = "/pallas/api/common-config/llm"
    admin = path + "/model-admin"
    local = path + "/local-routing"

    def data(response):
        assert response.status_code == 200, response.text
        return response.json()["data"]

    try:
        first = data(client.get(admin))
        assert first["model"] == "legacy-a" and first["num_gpu"] == 7
        assert not first["num_gpu_supported"]
        assert data(client.get(admin, params={"provider_id": "b"}))["model"] == "b-default"
        # Unknown, remote, disabled IDs never resolve to any other provider.
        for pid in ("unknown", "remote", "disabled", ""):
            assert client.get(admin, params={"provider_id": pid}).status_code == 400
            assert client.put(local, params={"provider_id": pid}, json={"llm_model": "bad"}).status_code == 400
            assert client.post(admin + "/unload", params={"provider_id": pid}).status_code == 400

        scoped = {"provider_id": "b"}
        assert data(client.post(admin + "/switch", params=scoped, json={"model": "b-new"}))["provider_id"] == "b"
        assert data(client.post(admin + "/num-gpu", params=scoped, json={"num_gpu": 22}))["num_gpu"] == 22
        assert data(client.post(admin + "/reload", params=scoped))["provider_id"] == "b"
        assert data(client.post(admin + "/unload", params=scoped))["provider_id"] == "b"
        assert calls == [
            ("pull", b["base_url"], "b-new"),
            ("reload", b["base_url"], "b-new", 22),
            ("unload", b["base_url"], "b-new"),
        ]
        assert data(client.get(admin, params={"provider_id": "a"}))["num_gpu"] == 7
        assert data(client.get(admin, params=scoped))["num_gpu_supported"]
        assert data(client.get(local, params={"provider_id": "a"}))["llm_model"] == "legacy-a"
        saved = data(client.put(local, params=scoped, json={
            "llm_model": "b-new", "local_multi_model_enabled": True,
            "task_models": {"llm_chat": "b-tier", "drunk": "ignored-tier", "turn_decision": "not-opted-in"},
        }))
        assert saved["provider_id"] == "b" and saved["application"]["saved"]
        assert [e.model for e in providers_store.resolve_endpoint_candidates_for_task("llm_chat")] == ["b-tier", "a-explicit"]
        assert providers_store.resolve_endpoint_for_task("drunk").model == "b-explicit"
        assert providers_store.resolve_endpoint_for_task("turn_decision") is None
        assert data(client.get(local))["llm_model"] == "legacy-a"

        # Rename keeps state with the actual row. Removing/recreating never resurrects it.
        providers_store.rename_provider_row("b", "renamed")
        assert data(client.get(admin, params={"provider_id": "renamed"}))["num_gpu"] == 22
        assert client.get(admin, params=scoped).status_code == 400
        providers_store.save_providers_document({"providers": [], "routing": {}})
        assert not data(client.get(admin))["model"]  # legacy files must not resurrect deleted state.
        assert client.post(admin + "/num-gpu", json={"num_gpu": 2}).status_code == 400
        providers_store.upsert_provider_row(b)
        status = data(client.get(admin, params=scoped))
        assert status["model"] == "b-default" and "num_gpu" not in status
        # Changing an endpoint also resets runtime and routing state.
        data(client.post(admin + "/switch", params=scoped, json={"model": "new-on-b", "pull": False}))
        providers_store.upsert_provider_row({**b, "base_url": "http://localhost:11436"})
        assert data(client.get(admin, params=scoped))["model"] == "b-default"
        # Shared aliases are not physically distinct instances.
        providers_store.upsert_provider_row({"id": "alias", "kind": "local", "base_url": "http://127.0.0.1:11436/v1"})
        assert data(client.get(admin, params=scoped))["shared_endpoint"]
        assert client.post(admin + "/unload", params=scoped).status_code == 400
        assert len(calls) == 3

        exported = providers_store.export_providers_for_api()
        assert all("ollama_state" not in row and "ollama_generation" not in row for row in exported["providers"])
        assert json.loads(routing.read_text())["llm_model"] == "legacy-a"
        assert json.loads(runtime.read_text())["num_gpu"] == 7
    finally:
        providers_store.clear_providers_store_cache()
        local_routing_store.clear_local_routing_cache()

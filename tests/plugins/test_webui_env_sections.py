import asyncio
import importlib.util
import json
import os
from pathlib import Path

import pytest

_MS_CFG = Path(__file__).resolve().parents[2] / "pallas" / "product" / "message_scrub" / "config.py"
skip_no_message_scrub = pytest.mark.skipif(not _MS_CFG.is_file(), reason="无 message_scrub 配置模块")

_GATEWAY_PLUGIN_MODULES = ("pallas_plugin_draw", "pallas_plugin_maa", "pallas_plugin_sing")
_MISSING_GATEWAY_PLUGIN_MODULES = tuple(
    name for name in _GATEWAY_PLUGIN_MODULES if importlib.util.find_spec(name) is None
)
skip_missing_gateway_plugins = pytest.mark.skipif(
    bool(_MISSING_GATEWAY_PLUGIN_MODULES),
    reason=f"缺少可选插件: {', '.join(_MISSING_GATEWAY_PLUGIN_MODULES)}",
)

_REMOVED_COMMON_CONFIG_SECTIONS = frozenset({
    "cmd_perm",
    "command_limits",
    "pb_webui",
    "pb_protocol",
    "help",
    "community_stats",
    "repeater_learn",
    "mail",
    "message_scrub",
    "ingress_fanout",
    "ingress_dispatch",
    "control_plane",
    "corpus_federation",
})


def test_list_webui_env_sections_is_empty():
    from pallas.console.webui import list_webui_env_sections, webui_env_section_payload
    from pallas.console.webui.env_sections import clear_webui_env_sections_cache

    clear_webui_env_sections_cache()
    rows = list_webui_env_sections()
    assert rows == []
    data = webui_env_section_payload("llm")
    env_keys = {f["env_key"] for f in data["fields"]}
    assert "LLM_CHAT_ENABLED" in env_keys
    assert "CHAT_ENABLE" in env_keys
    assert "LLM_REPEATER_MODE" not in env_keys
    assert "LLM_REPEATER_FEEDBACK_ENABLED" not in env_keys
    assert "LLM_REPEATER_BIAS_ENABLED" not in env_keys
    assert "LLM_REPLY_SPLIT_RANDOMIZE_ENABLED" not in env_keys
    assert "LLM_REPLY_SPLIT_RANDOMIZE_KEEP_RATE" not in env_keys
    assert "LLM_REPEATER_GROUP_COOLDOWN_SEC" not in env_keys
    assert "LLM_REPEATER_STRONG_COOLDOWN_SEC" not in env_keys
    assert "LLM_REPEATER_STRONG_ATTEMPT_RATE" not in env_keys
    assert "LLM_REPEATER_MAX_INFLIGHT" not in env_keys
    assert "LLM_REPEATER_GLOBAL_RPM" not in env_keys
    assert "LLM_OUTPUT_FILTER_POLISH_LITE_HARD_PHRASES" not in env_keys
    assert "LLM_OUTPUT_FILTER_POLISH_LITE_SOFT_PHRASES" not in env_keys
    assert "LLM_CHAT_CHAR_BUDGET" in env_keys
    assert "LLM_SESSION_USER_WINDOW" in env_keys
    assert "LLM_MEMORY_RAG_TOP_K" in env_keys
    assert "LLM_MEMORY_AUTO_EPISODE_COOLDOWN_SEC" in env_keys
    assert "LLM_SESSION_SUMMARY_ENABLED" in env_keys
    assert "LLM_BUBBLE_DELAY_BASE_SEC" in env_keys
    assert "LLM_BUBBLE_DELAY_PER_CHAR" in env_keys
    assert "LLM_BUBBLE_DELAY_JITTER" in env_keys
    # Provider 事实源已迁出 WebUI llm 段；运行时/密钥不在本表单
    assert "LLM_RUNTIME" not in env_keys
    assert "LLM_BASE_URL" not in env_keys
    assert "LLM_API_KEY" not in env_keys
    assert "LLM_MODEL" not in env_keys
    assert "LLM_REPEATER_BIAS_ENABLED" not in env_keys
    assert "CONVERSATION_FEATURE_LEVEL" in env_keys
    assert "LLM_VECTOR_RETRIEVE" in env_keys
    assert "LLM_EMBEDDING_MODEL" in env_keys
    assert "LLM_OUTPUT_FILTER_ENABLED" in env_keys
    assert "LLM_OUTPUT_FILTER_CHAT_HARD_PHRASES" in env_keys


def test_repo_env_setting_sources_follow_file_precedence(tmp_path, monkeypatch):
    from pallas.core.foundation.config import repo_settings

    toml = tmp_path / "pallas.toml"
    toml.write_text(
        '[env]\nLLM_CHAT_ENABLED = "true"\nLLM_SPEAK_FOLLOWUP_ENABLED = "false"\n',
        encoding="utf-8",
    )
    env_file = tmp_path / ".env"
    env_file.write_text("LLM_SPEAK_FOLLOWUP_ENABLED=false\n", encoding="utf-8")
    webui = tmp_path / "webui.json"
    webui.write_text('{"env": {"LLM_AGENT_FOLLOWUP_DAILY_LIMIT": "5"}}', encoding="utf-8")
    monkeypatch.setattr(repo_settings, "repo_config_path", lambda: toml)
    monkeypatch.setattr(repo_settings, "repo_env_path", lambda: env_file)
    monkeypatch.setattr(repo_settings, "repo_webui_settings_path", lambda: webui)
    monkeypatch.setattr(repo_settings, "nonebot_repo_dotenv_environment", lambda: "prod")

    sources = repo_settings.repo_env_setting_sources_upper()
    assert sources["LLM_CHAT_ENABLED"] == "pallas_toml"
    assert sources["LLM_SPEAK_FOLLOWUP_ENABLED"] == "legacy_env"
    assert sources["LLM_AGENT_FOLLOWUP_DAILY_LIMIT"] == "webui"


def test_llm_payload_marks_followup_limit_source_and_impact(monkeypatch):
    from pallas.console.webui import env_sections, webui_env_section_payload

    monkeypatch.setattr(
        env_sections,
        "repo_env_setting_sources_upper",
        lambda: {"LLM_AGENT_FOLLOWUP_DAILY_LIMIT": "webui"},
    )
    data = webui_env_section_payload("llm")
    field = next(item for item in data["fields"] if item["name"] == "llm_agent_followup_daily_limit")
    assert field["value_source"] == "webui"
    assert "Agent 主动跟进" in field["impact"]


def test_ingress_dispatch_section_payload_has_field_groups():
    from pallas.console.webui import webui_env_section_payload
    from pallas.console.webui.env_sections import clear_webui_env_sections_cache

    clear_webui_env_sections_cache()
    data = webui_env_section_payload("ingress_dispatch")
    assert data["plugin"] == "ingress_dispatch"
    groups = data.get("field_groups") or []
    assert len(groups) >= 4
    field_names = {f["name"] for f in data["fields"]}
    assert "matcher_dispatch_enabled" in field_names
    assert "send_queue_enabled" in field_names
    assert "gate_queue_warn_ms" in field_names
    assert "gate_queue_warn_ms" in next(group["field_names"] for group in groups if group["id"] == "gate_queue")
    assert "send_queue_max_depth" not in field_names


def test_conversation_scheduler_fields_require_restart() -> None:
    from pallas.console.webui.env_sections import _INGRESS_DISPATCH_SKIP

    assert {
        "conversation_scheduler_enabled",
        "conversation_scheduler_concurrency",
        "conversation_scheduler_max_pending",
    } <= _INGRESS_DISPATCH_SKIP


def test_passive_pool_config_fields_exist() -> None:
    from pallas.core.platform.ingress.dispatch_runtime_config import IngressDispatchRuntimeConfig

    for field in (
        "passive_repeater_concurrency",
        "passive_llm_concurrency",
    ):
        assert field in IngressDispatchRuntimeConfig.model_fields


def test_passive_pool_fields_require_restart() -> None:
    from pallas.console.webui.env_sections import _INGRESS_DISPATCH_SKIP

    assert {
        "passive_repeater_concurrency",
        "passive_llm_concurrency",
    } <= _INGRESS_DISPATCH_SKIP


@skip_no_message_scrub
def test_message_scrub_not_in_common_config_list(monkeypatch: pytest.MonkeyPatch):
    from pallas.console.webui import list_webui_env_sections
    from pallas.console.webui.env_sections import clear_webui_env_sections_cache

    monkeypatch.setenv("PALLAS_MESSAGE_SCRUB_ENABLED", "true")
    clear_webui_env_sections_cache()
    rows = list_webui_env_sections()
    ids = {r["id"] for r in rows}
    assert "message_scrub" not in ids
    clear_webui_env_sections_cache()


def test_removed_common_config_sections_are_unknown():
    from pallas.console.webui.env_sections import get_webui_env_section

    for section_id in _REMOVED_COMMON_CONFIG_SECTIONS - {"repeater_learn"}:
        with pytest.raises(ValueError, match="pb_core|未知 common-config"):
            get_webui_env_section(section_id)

    with pytest.raises(ValueError, match=r"^未知 common-config: repeater_learn$"):
        get_webui_env_section("repeater_learn")


@skip_missing_gateway_plugins
def test_service_gateways_payload_shape():
    from pallas.console.webui import webui_env_section_payload

    data = webui_env_section_payload("service_gateways")
    assert data["plugin"] == "service_gateways"
    assert data.get("gateway_editor") is True
    assert data.get("supports_connectivity_check") is True
    groups = data.get("field_groups") or []
    assert {g["id"] for g in groups} == {"draw", "maa", "sing"}
    names = {f["name"] for f in data["fields"]}
    assert "pallas_image_base_url" in names
    assert "maa_public_base_url" in names
    assert "sing_enable" in names


def test_arknights_kb_payload_does_not_import_unrelated_special_sections(
    monkeypatch: pytest.MonkeyPatch,
):
    import builtins

    from pallas.console.webui import webui_env_section_payload

    real_import = builtins.__import__

    def guarded_import(name, globals_=None, locals_=None, fromlist=(), level=0):
        if name == "pallas.console.webui.community_stats_section":
            raise AssertionError("arknights_kb payload should not import community_stats_section")
        return real_import(name, globals_, locals_, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    data = webui_env_section_payload("arknights_kb")
    assert data["plugin"] == "arknights_kb"
    env_keys = {f["env_key"] for f in data["fields"]}
    assert "ARKNIGHTS_KB_ENABLED" in env_keys
    assert "ARKNIGHTS_KB_AUTO_SYNC" in env_keys


def test_field_to_env_uppercase_keys_matches_plugin_api(webui_modules):
    from packages.pb_webui.config import Config
    from pallas.console.webui import field_to_env_uppercase_keys

    m = field_to_env_uppercase_keys(Config)
    assert m["pallas_webui_enabled"] == "PALLAS_WEBUI_ENABLED"


def test_llm_sticker_vision_fields_map_to_runtime_env():
    from pallas.console.webui.env_sections import _llm_section

    section = _llm_section()
    assert section.field_to_env["llm_sticker_vision_enabled"] == "LLM_STICKER_VISION_ENABLED"
    assert section.field_to_env["llm_sticker_vision_max_per_hour"] == "LLM_STICKER_VISION_MAX_PER_HOUR"


def test_mail_patch_roundtrip_via_internal_section(tmp_path, monkeypatch):
    import json

    from pallas.console.webui import apply_webui_env_section_patch
    from pallas.core.foundation.config import repo_settings as rs

    webui_file = tmp_path / "webui.json"
    monkeypatch.setattr(rs, "repo_webui_settings_path", lambda: webui_file)
    apply_webui_env_section_patch("mail", {"smtp_server": "smtp.example.com"})
    data = json.loads(webui_file.read_text(encoding="utf-8"))
    assert data["env"]["PALLAS_SMTP_SERVER"] == "smtp.example.com"


def test_common_config_raw_unsupported_section():
    import pytest

    from pallas.console.webui.env_sections import webui_env_section_raw_toml

    with pytest.raises(ValueError, match="不支持"):
        webui_env_section_raw_toml("service_gateways")


@skip_no_message_scrub
def test_message_scrub_payload_shape(monkeypatch: pytest.MonkeyPatch):
    from pallas.console.webui import webui_env_section_payload
    from pallas.console.webui.env_sections import clear_webui_env_sections_cache

    monkeypatch.setenv("PALLAS_MESSAGE_SCRUB_ENABLED", "true")
    clear_webui_env_sections_cache()
    data = webui_env_section_payload("message_scrub")
    assert data["plugin"] == "message_scrub"
    assert data["module"]
    names = {f["name"] for f in data["fields"]}
    assert "inbound_filter_substrings" in names
    assert "scrub_review_providers_key_present" not in names
    for f in data["fields"]:
        assert f["env_key"]
        assert f["kind"] in ("bool", "int", "float", "json", "string")
    groups = data.get("field_groups") or []
    grouped = [name for group in groups for name in group["field_names"]]
    assert set(grouped) == names
    assert next(group for group in groups if group["id"] == "baidu").get("advanced") is True
    clear_webui_env_sections_cache()


@skip_no_message_scrub
def test_message_scrub_patch_roundtrip(tmp_path, monkeypatch):
    import json

    from pallas.console.webui import apply_webui_env_section_patch
    from pallas.console.webui.env_sections import clear_webui_env_sections_cache
    from pallas.core.foundation.config import repo_settings as rs

    monkeypatch.setenv("PALLAS_MESSAGE_SCRUB_ENABLED", "true")
    clear_webui_env_sections_cache()
    webui_file = tmp_path / "webui.json"
    monkeypatch.setattr(rs, "repo_webui_settings_path", lambda: webui_file)
    from pallas.product.message_scrub import get_message_scrub_config, reload_message_scrub_caches

    monkeypatch.setenv("PALLAS_SCRUB_HISTORY_MEMORY", "false")
    monkeypatch.setenv("PALLAS_INBOUND_FILTER_SUBSTRINGS", "")
    apply_webui_env_section_patch("message_scrub", {"inbound_filter_substrings": "a,b", "scrub_history_memory": True})
    assert get_message_scrub_config().scrub_history_memory is True
    reload_message_scrub_caches()
    data = json.loads(webui_file.read_text(encoding="utf-8"))
    assert data["env"]["PALLAS_INBOUND_FILTER_SUBSTRINGS"] == "a,b"
    clear_webui_env_sections_cache()


def test_log_level_section_payload_shape():
    from pallas.console.webui import webui_env_section_payload
    from pallas.console.webui.env_sections import clear_webui_env_sections_cache

    clear_webui_env_sections_cache()
    data = webui_env_section_payload("log_level")
    assert data["plugin"] == "log_level"
    assert data["module"] == "pallas.core.foundation.log_level_config"
    fields = {f["name"]: f for f in data["fields"]}
    field = fields["log_level"]
    assert field["env_key"] == "LOG_LEVEL"
    assert field["kind"] == "enum"
    assert "TRACE" in field["choices"]
    assert "INFO" in field["choices"]
    clear_webui_env_sections_cache()


def test_log_level_patch_roundtrip(tmp_path, monkeypatch):
    import json

    from pallas.console.webui import apply_webui_env_section_patch
    from pallas.console.webui.env_sections import clear_webui_env_sections_cache
    from pallas.core.foundation.config import repo_settings as rs

    clear_webui_env_sections_cache()
    webui_file = tmp_path / "webui.json"
    monkeypatch.setattr(rs, "repo_webui_settings_path", lambda: webui_file)
    apply_webui_env_section_patch("log_level", {"log_level": "DEBUG"})
    data = json.loads(webui_file.read_text(encoding="utf-8"))
    assert data["env"]["LOG_LEVEL"] == "DEBUG"
    clear_webui_env_sections_cache()


def test_common_config_patch_reports_unverified_runtime_state(isolated_webui_settings, monkeypatch):
    from pallas.console.webui import env_sections

    monkeypatch.setattr(
        "pallas.core.foundation.logging.reapply_runtime_log_level",
        lambda: None,
    )
    payload = env_sections.apply_webui_env_section_patch("log_level", {"log_level": "DEBUG"})

    assert payload["application"] == {
        "saved": True,
        "runtime_status": "unknown",
        "message": "配置已保存，但无法确认完整运行态已更新。",
    }


def test_common_config_reload_failure_keeps_saved_status(isolated_webui_settings, monkeypatch):
    from pallas.console.webui import env_sections

    def fail_reload():
        raise RuntimeError("failure details are not returned to clients")

    monkeypatch.setattr(
        "pallas.core.foundation.logging.reapply_runtime_log_level",
        fail_reload,
    )
    payload = env_sections.apply_webui_env_section_patch("log_level", {"log_level": "DEBUG"})

    assert payload["application"] == {
        "saved": True,
        "runtime_status": "reload_failed",
        "message": "配置已保存，但运行态热载失败，请检查服务日志。",
    }
    assert isolated_webui_settings.exists()


def test_ingress_gate_threshold_reports_applied_after_runtime_readback(isolated_webui_settings):
    from pallas.console.webui import apply_webui_env_section_patch

    payload = apply_webui_env_section_patch("ingress_dispatch", {"gate_queue_warn_ms": 1750})

    assert payload["application"]["saved"] is True
    assert payload["application"]["runtime_status"] == "applied"


def test_ingress_gate_threshold_reports_unknown_when_runtime_readback_differs(isolated_webui_settings, monkeypatch):
    from pallas.console.webui import apply_webui_env_section_patch

    monkeypatch.setattr("pallas.core.platform.ingress.fast_path.gate_queue_warn_ms", lambda: 1700)
    payload = apply_webui_env_section_patch("ingress_dispatch", {"gate_queue_warn_ms": 1750})

    assert payload["application"]["saved"] is True
    assert payload["application"]["runtime_status"] == "unknown"


def test_command_start_common_config_reports_restart_requirement(isolated_webui_settings):
    from pallas.console.webui import apply_webui_env_section_patch

    payload = apply_webui_env_section_patch("command_start", {"command_start": ["!"]})

    assert payload["application"] == {
        "saved": True,
        "runtime_status": "restart_required",
        "message": "配置已保存，需重启 Bot 后生效。",
    }


def test_arknights_prepare_only_on_enabled_resource_change(isolated_webui_settings, monkeypatch):
    from pallas.console.webui import apply_webui_env_section_patch
    from pallas.product.arknights_kb import packs

    calls = []
    monkeypatch.setattr(packs.manager, "schedule", lambda key, *, automatic: calls.append((key, automatic)))
    for patch in ({"arknights_kb_auto_sync": False}, {"prts_corpus_packs": "entities"}):
        apply_webui_env_section_patch("arknights_kb", patch)
    assert not calls
    apply_webui_env_section_patch("arknights_kb", {"arknights_kb_enabled": True, "arknights_kb_auto_sync": True})
    apply_webui_env_section_patch("arknights_kb", {"prts_corpus_packs": "entities"})
    assert calls == [("arknights_operators", True), ("prts", True)]


def test_arknights_resource_budget_common_config_reports_restart_requirement(isolated_webui_settings):
    from pallas.console.webui import apply_webui_env_section_patch

    payload = apply_webui_env_section_patch("arknights_kb", {"prts_corpus_cache_max_mb": 96})

    assert payload["application"]["runtime_status"] == "restart_required"


def test_corpus_auto_with_manual_credentials_shows_enabled(monkeypatch):
    from pallas.console.webui.corpus_federation_section import corpus_federation_payload

    monkeypatch.setattr("pallas.product.corpus.config.community_manual_configured", lambda: True)
    payload = corpus_federation_payload(current_values={"community_enabled": "auto"})
    assert next(f for f in payload["fields"] if f["name"] == "community_enabled")["current"] is True


# control_plane / corpus_federation / service_gateways 走专用 payload/patch，message_scrub 视运行开关注册，
# 均不套用通用段覆盖约束。
_GENERIC_SECTION_BUILDERS = (
    ("llm", "_llm_section"),
    ("arknights_kb", "_arknights_kb_section"),
    ("ingress_dispatch", "_ingress_dispatch_section"),
    ("ingress_fanout", "_ingress_fanout_section"),
    ("mail", "_mail_section"),
    ("command_start", "_command_start_section"),
    ("log_level", "_log_level_section"),
)


_GENERIC_SECTION_IDS = [sid for sid, _attr in _GENERIC_SECTION_BUILDERS]


def _generic_section(attr: str):
    from pallas.console.webui import env_sections

    return getattr(env_sections, attr)()


@pytest.mark.parametrize(
    ("section_id", "attr"),
    _GENERIC_SECTION_BUILDERS,
    ids=_GENERIC_SECTION_IDS,
)
def test_section_field_mapping_covers_model(section_id: str, attr: str) -> None:
    """通用段字段必须显式二选一：映射到 env，或列入 skip_fields。"""
    section = _generic_section(attr)
    model_fields = set(section.model_cls.model_fields)
    mapped = set(section.field_to_env)
    skipped = set(section.skip_fields)
    assert section.id == section_id
    assert mapped <= model_fields, f"{section_id} 映射了模型不存在的字段: {sorted(mapped - model_fields)}"
    assert skipped <= model_fields, f"{section_id} 跳过了模型不存在的字段: {sorted(skipped - model_fields)}"
    uncovered = sorted(model_fields - mapped - skipped)
    assert not uncovered, f"{section_id} 字段既未映射也未声明跳过: {uncovered}"


@pytest.mark.parametrize(
    ("section_id", "attr"),
    _GENERIC_SECTION_BUILDERS,
    ids=_GENERIC_SECTION_IDS,
)
def test_exposed_section_fields_have_chinese_label_and_help(section_id: str, attr: str) -> None:
    from pallas.console.webui.field_labels import webui_field_label

    section = _generic_section(attr)
    missing: list[str] = []
    for key in sorted(set(section.field_to_env) - set(section.skip_fields)):
        field = section.model_cls.model_fields[key]
        if not webui_field_label(key) or not str(field.description or "").strip():
            missing.append(key)
    assert not missing, f"{section_id} 缺中文名或说明: {missing}"


def test_llm_section_maps_memory_graph_and_affinity_fields() -> None:
    from pallas.console.webui.env_sections import _llm_section

    section = _llm_section()
    expected = {
        "llm_memory_graph_extract_enabled": "LLM_MEMORY_GRAPH_EXTRACT_ENABLED",
        "llm_memory_graph_extract_on_write": "LLM_MEMORY_GRAPH_EXTRACT_ON_WRITE",
        "llm_memory_graph_extract_daily_budget": "LLM_MEMORY_GRAPH_EXTRACT_DAILY_BUDGET",
        "llm_memory_graph_retrieve_enabled": "LLM_MEMORY_GRAPH_RETRIEVE_ENABLED",
        "llm_memory_hiergraph_max_layers": "LLM_MEMORY_HIERGRAPH_MAX_LAYERS",
        "llm_relationship_affinity_enabled": "LLM_RELATIONSHIP_AFFINITY_ENABLED",
        "llm_relationship_affinity_silence_max_penalty": "LLM_RELATIONSHIP_AFFINITY_SILENCE_MAX_PENALTY",
        "llm_runtime_snapshot_enabled": "LLM_RUNTIME_SNAPSHOT_ENABLED",
        "deepseek_search_api_key": "DEEPSEEK_SEARCH_API_KEY",
    }
    for key, env_key in expected.items():
        assert section.field_to_env.get(key) == env_key


def test_llm_section_does_not_map_fields_outside_webui_model() -> None:
    from pallas.console.webui.env_sections import _llm_section

    section = _llm_section()
    for stale in (
        "llm_base_url",
        "llm_api_key",
        "llm_model",
        "llm_knowledge_file_ingest_enabled",
    ):
        assert stale not in section.field_to_env
        assert stale not in section.skip_fields


@pytest.fixture
def isolated_webui_settings(tmp_path, monkeypatch):
    """把配置读写与导出都截到 tmp，且清掉进程内可能存在的密钥类环境变量。"""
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
    yield webui_file
    monkeypatch.undo()
    os.environ.clear()
    os.environ.update(baseline)
    rs.clear_merged_repo_settings_cache()
    clear_llm_config_cache()


def test_core_save_one_commit_and_stale_draft(isolated_webui_settings, monkeypatch):
    from pallas.console.webui.config_history import history, save
    from pallas.core.foundation.config import repo_settings as rs

    writes = []
    write = rs._atomic_write_text
    def track(path, text):
        if path == rs.repo_webui_settings_path():
            writes.append(text)
        write(path, text)
    monkeypatch.setattr(rs, "_atomic_write_text", track)
    saved = save("pb_core", {"smtp_port": 2525, "gate_queue_warn_ms": 120})
    assert len(writes) == 1
    assert len(history("pb_core")[0]["changes"]) == 2
    save("pb_core", {"smtp_port": 2526}, revision=saved["revision"])
    with pytest.raises(rs.SettingsConflictError):
        save("pb_core", {"smtp_port": 2527}, revision=saved["revision"])
    assert rs.repo_env_raw_value("PALLAS_SMTP_PORT") == "2526"
    with rs.guard_settings_version(rs.settings_version()):
        rs.repo_webui_settings_path().write_bytes(rs.repo_webui_settings_path().read_bytes() + b" ")
        with pytest.raises(rs.SettingsConflictError):
            rs.upsert_repo_settings_items({"PALLAS_SMTP_PORT": "2529"})
    original = rs.repo_webui_settings_path().read_bytes()
    def fail(*args):
        raise OSError("disk full")
    monkeypatch.setattr(rs, "_atomic_write_text", fail)
    with pytest.raises(OSError):
        save("pb_core", {"smtp_port": 2528, "gate_queue_warn_ms": 140})
    assert rs.repo_webui_settings_path().read_bytes() == original
    assert rs.repo_env_raw_value("PALLAS_SMTP_PORT") == "2526"


def test_config_history_rollback_checks_current_and_excludes_secrets(isolated_webui_settings):
    from pallas.console.webui.config_history import history, save
    from pallas.core.foundation.config import repo_settings as rs

    save("pb_core", {"smtp_port": 2525, "smtp_password": "private-test"})
    latest = history("pb_core")[0]
    assert "private-test" not in str(latest)
    with pytest.raises(ValueError):
        save("pb_core", {"__rollback__": {"id": latest["id"]}})
    save("pb_core", {"__rollback__": {"id": latest["id"], "field": "smtp_port"}})
    assert "PALLAS_SMTP_PORT" not in rs._load_webui_json_upper()
    assert rs.repo_env_raw_value("PALLAS_SMTP_PASSWORD") == "private-test"
    save("repeater", {"repeat_threshold": 4, "speak_threshold": 6})
    batch = history("repeater")[0]
    save("repeater", {"repeat_threshold": 5})
    with pytest.raises(ValueError):
        save("repeater", {"__rollback__": {"id": batch["id"]}})
    assert rs.repo_env_raw_value("SPEAK_THRESHOLD") == "6"
    save("repeater", {"__rollback__": {"id": history("repeater")[0]["id"]}})
    assert rs.repo_env_raw_value("REPEAT_THRESHOLD") == "4"
    key = "repeater_group_overrides"
    save("repeater", {key: {"1": {"repeat_threshold": 3}}})
    save("repeater", {key: {"1": {"repeat_threshold": 4}}})
    batch = history("repeater")[0]
    save("repeater", {key: {"1": {"repeat_threshold": 4}, "2": {"repeat_threshold": 6}}})
    save("repeater", {"__rollback__": {"id": batch["id"], "field": key, "group": "1"}})
    import json
    assert json.loads(rs.repo_env_raw_value(key.upper())) == {"1": {"repeat_threshold": 3}, "2": {"repeat_threshold": 6}}


def test_clear_override_validates_inherited_pair_and_keeps_other_settings(isolated_webui_settings, monkeypatch):
    from pallas.console.webui import plugin_api
    from pallas.core.foundation.config import repo_settings as rs

    monkeypatch.setattr(rs, "_original_environment", {})
    rs.repo_config_path().write_text('[env]\nANSWER_THRESHOLD = 2\nPALLAS_SMTP_PORT = 2525\n')
    rs.upsert_repo_settings_items({"ANSWER_THRESHOLD": "5", "PALLAS_SMTP_PORT": "465"})
    rs.clear_merged_repo_settings_cache()
    def preview(plugin, name):
        fields = plugin_api.plugin_config_payload(plugin)["fields"]
        return next(row for row in fields if row["name"] == name).get("inherit_preview")

    assert preview("repeater", "answer_threshold") == {"value": 2, "source": "pallas_toml"}
    monkeypatch.setenv("PALLAS_SMTP_PASSWORD", "private")
    rs.upsert_repo_settings_items({"PALLAS_SMTP_PASSWORD": "override"})
    assert preview("pb_core", "smtp_password") is None
    assert preview("pb_core", "smtp_port") == {"value": 2525, "source": "pallas_toml"}
    with pytest.raises(ValueError):
        plugin_api.apply_plugin_config_patch("repeater", {"__inherit__": ["answer_threshold"]})
    assert rs.repo_env_raw_value("ANSWER_THRESHOLD") == "5"
    plugin_api.apply_plugin_config_patch("repeater", {"__inherit__": ["answer_threshold"], "answer_threshold_weights": [1, 2]})
    assert rs.repo_env_raw_value("ANSWER_THRESHOLD") == "2"
    assert rs.repo_env_setting_sources_upper()["ANSWER_THRESHOLD"] == "pallas_toml"
    assert rs.repo_env_raw_value("PALLAS_SMTP_PORT") == "465"
    plugin_api.apply_plugin_config_patch("pb_core", {"__inherit__": ["smtp_port"]})
    assert rs.repo_env_raw_value("PALLAS_SMTP_PORT") == "2525"
    monkeypatch.setenv("REPEATER_LEARN_ENABLED", "false")
    rs.upsert_repo_settings_items({"REPEATER_LEARN_ENABLED": "true"})
    assert preview("repeater", "repeater_learn_enabled") == {"value": False, "source": "process_env"}
    plugin_api.apply_plugin_config_patch("repeater", {"__inherit__": ["repeater_learn_enabled"]})
    assert os.environ["REPEATER_LEARN_ENABLED"] == "false"
    assert rs.repo_env_setting_sources_upper()["REPEATER_LEARN_ENABLED"] == "process_env"
    with pytest.raises(ValueError):
        plugin_api.apply_plugin_config_patch("repeater", {"__inherit__": ["SMTP_PORT"]})


def test_llm_memory_ops_patch_roundtrip(isolated_webui_settings) -> None:
    from pallas.console.webui import apply_webui_env_section_patch
    from pallas.product.llm.ops_config import memory_ops_patch_dict

    patch = memory_ops_patch_dict({
        "llm_memory_graph_extract_enabled": False,
        "llm_relationship_affinity_silence_max_penalty": 12,
    })
    payload = apply_webui_env_section_patch("llm", patch)

    stored = json.loads(isolated_webui_settings.read_text(encoding="utf-8"))["env"]
    assert stored["LLM_MEMORY_GRAPH_EXTRACT_ENABLED"] == "false"
    assert stored["LLM_RELATIONSHIP_AFFINITY_SILENCE_MAX_PENALTY"] == "12"

    fields = {f["name"]: f for f in payload["fields"]}
    assert fields["llm_memory_graph_extract_enabled"]["current"] is False
    assert fields["llm_relationship_affinity_silence_max_penalty"]["current"] == 12


def test_llm_search_policy_patch_roundtrip(isolated_webui_settings) -> None:
    from pallas.console.webui import apply_webui_env_section_patch

    payload = apply_webui_env_section_patch("llm", {
        "web_search_provider": "deepseek",
        "web_search_strategy": "primary_only",
        "web_search_fallback_order": ["tavily", "keenable"],
    })

    stored = json.loads(isolated_webui_settings.read_text(encoding="utf-8"))["env"]
    assert stored["WEB_SEARCH_PROVIDER"] == "deepseek"
    assert stored["WEB_SEARCH_STRATEGY"] == "primary_only"
    assert json.loads(stored["WEB_SEARCH_FALLBACK_ORDER"]) == ["tavily", "keenable"]
    fields = {field["name"]: field for field in payload["fields"]}
    assert fields["web_search_provider"]["current"] == "deepseek"
    assert fields["web_search_strategy"]["current"] == "primary_only"
    assert fields["web_search_fallback_order"]["current"] == ["tavily", "keenable"]
    assert payload["application"]["runtime_status"] == "applied"
    key_only = apply_webui_env_section_patch("llm", {"keenable_api_key": "test-key"})
    assert key_only["application"]["runtime_status"] == "applied"
    mixed = apply_webui_env_section_patch("llm", {"keenable_api_key": "", "llm_runtime_snapshot_enabled": True})
    assert mixed["application"]["runtime_status"] == "unknown"


async def test_search_rotation_and_circuit_recovery(isolated_webui_settings, monkeypatch) -> None:
    import httpx

    from pallas.console.webui import apply_webui_env_section_patch
    from pallas.product.llm.tools import web
    from pallas.product.llm.search_health import SearchHealth

    now = 100
    online = True
    sent = []

    def handler(request):
        sent.append(request.url.host)
        if request.url.host == "s.jina.ai":
            assert request.headers["authorization"] == "Bearer jina-token"
            assert request.url.params["q"] == "test"
            return httpx.Response(200 if online else 503, json={"data": [{"title": "Jina"}]})
        if request.url.host == "api.search.brave.com":
            assert request.headers["x-subscription-token"] == "brave-token"
            return httpx.Response(200, json={"web": {"results": [{"title": "Brave"}]}})
        assert request.url.host == "api.stepfun.com"
        assert request.headers["authorization"] == "Bearer step-token"
        assert json.loads(request.content)["n"] == 8
        return httpx.Response(200, json={"results": [{"title": "Step"}]})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    apply_webui_env_section_patch("llm", {
        "web_search_provider": "jina", "web_search_strategy": "round_robin",
        "web_search_fallback_order": ["exa", "brave", "stepsearch", "jina"],
        "jina_api_key": "jina-token", "brave_api_key": "brave-token", "stepsearch_api_key": "step-token",
    })
    monkeypatch.setattr(web, "search_health", SearchHealth(clock=lambda: now))

    async def search():
        response = await web.handle_web_search({"query": "test"})
        return response["result"]["results"][0]["title"]

    assert [await search() for _ in range(4)] == ["Jina", "Brave", "Step", "Jina"]
    apply_webui_env_section_patch("llm", {"web_search_strategy": "error_switch"})
    online = False
    assert [await search() for _ in range(4)] == ["Brave"] * 4
    assert sent.count("s.jina.ai") == 5
    row = web.search_health.snapshot()["jina"]
    assert (row["requests"], row["successes"], row["cooldown_seconds"]) == (5, 2, 60)
    assert "token" not in str(row)
    online = True
    now += 61
    assert web.search_health.acquire("jina")
    assert not web.search_health.acquire("jina")
    web.search_health.finish("jina", "", 0)
    assert await search() == "Jina"
    assert web.search_health.snapshot()["jina"]["consecutive_failures"] == 0


async def test_web_search_opt_in_fallback_and_isolated_probe(isolated_webui_settings, monkeypatch) -> None:
    import httpx

    from pallas.console.webui import apply_webui_env_section_patch
    from pallas.product.llm.tools import web

    sent = []

    def handler(request):
        sent.append(request)
        if request.headers.get("authorization") == "Bearer invalid-key":
            return httpx.Response(401, json={"error": "invalid-key"})
        return httpx.Response(200, json={
            "api.anysearch.com": {"code": 0, "data": {"results": []}},
            "api.firecrawl.dev": {"success": True, "data": {"web": []}},
            "api.exa.ai": {"results": [{"highlights": ["one", "two"]}]},
            "api.bochaai.com": {"code": 200, "data": {"webPages": {"value": [{"name": "result"}]}}},
        }[request.url.host])

    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    payload = apply_webui_env_section_patch("llm", {
        "web_search_provider": "anysearch",
        "web_search_fallback_order": ["firecrawl", "exa", "bocha"],
    })
    fields = {f["name"]: f for f in payload["fields"]}
    assert fields["anysearch_anonymous"]["ui_group"] == "search-anysearch"
    assert (await web.handle_web_search({"query": "test"}))["error"] == "web_search_unconfigured"
    assert not sent
    apply_webui_env_section_patch("llm", {
        "anysearch_anonymous": True, "firecrawl_anonymous": True, "exa_api_key": "exa-key", "bocha_api_key": "bocha-key",
    })
    assert (await web.handle_web_search({"query": "test"}))["result"]["count"] == 0
    assert len(sent) == 1
    apply_webui_env_section_patch("llm", {"web_search_strategy": "empty_switch"})
    result = await web.handle_web_search({"query": "test"})
    assert result["result"]["results"][0]["snippet"] == "one two"
    assert [r.url.host for r in sent[1:]] == ["api.anysearch.com", "api.firecrawl.dev", "api.exa.ai"]
    assert all("authorization" not in r.headers for r in sent)
    assert sent[-1].headers["x-api-key"] == "exa-key"
    assert (await web.probe_web_search("bocha"))["count"] == 1
    assert sent[-1].headers["authorization"] == "Bearer bocha-key"
    assert len(sent) == 5
    apply_webui_env_section_patch("llm", {"anysearch_api_key": "invalid-key"})
    probe = await web.probe_web_search("anysearch")
    assert probe["status"] == "http_401" and "invalid-key" not in str(probe)
    assert len(sent) == 6


async def test_tinyfish_search_backend_sends_get_with_its_own_key(isolated_webui_settings, monkeypatch) -> None:
    import httpx

    from pallas.console.webui import apply_webui_env_section_patch
    from pallas.product.llm.tools import web

    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.params.get("query") == "401":
            return httpx.Response(401, json={"error": {"code": "unauthorized", "message": "bad key"}})
        return httpx.Response(200, json={"results": [{"title": "T", "url": "https://example.com/", "snippet": "S"}]})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))

    apply_webui_env_section_patch("llm", {"web_search_provider": "tinyfish", "tinyfish_api_key": " tf-test-key "})
    result = await web.handle_web_search({"query": "最新 Python 版本"})
    assert result["ok"] is True
    assert result["result"]["results"] == [{"title": "T", "url": "https://example.com/", "snippet": "S"}]
    sent = requests[-1]
    assert sent.method == "GET"
    assert sent.url.host == "api.search.tinyfish.ai"
    assert sent.url.params["query"] == "最新 Python 版本"
    assert sent.headers["X-API-Key"] == "tf-test-key"
    assert sent.headers["X-TF-Client-Name"] == "Pallas-Bot"
    assert "authorization" not in sent.headers

    count = len(requests)
    too_long = await web.handle_web_search({"query": "x" * 2001})
    assert too_long["error"] == "web_search_failed"
    assert len(requests) == count

    apply_webui_env_section_patch("llm", {"deepseek_search_api_key": "ds-test-key"})
    assert (await web.handle_web_search({"query": "401"}))["ok"] is True
    assert [r.url.host for r in requests[count:]] == ["api.search.tinyfish.ai", "api.deepseek.com"]


async def test_searchapi_search_backend_keeps_text_only_and_reports_failures(
    isolated_webui_settings, monkeypatch, caplog
) -> None:
    import httpx

    from pallas.console.webui import apply_webui_env_section_patch
    from pallas.product.llm.search_health import SearchHealth
    from pallas.product.llm.tools import web

    image = "data:image/png;base64,iVBORw0KGgo="
    goto = "https://www.google.com/goto?url=abc"
    ok = {"search_metadata": {"status": "Success"}}
    rows = [
        {
            "title": "Goto", "link": goto, "domain": "example.com", "date": "2 days ago", "snippet": "S",
            "favicon": image, "thumbnail": image, "sitelinks": {"inline": [{"image": image}]},
        },
        "not a result",
        {"title": "No link", "thumbnail": image},
        {"title": "L" * 200, "link": goto, "domain": "  example.org\n"},
        {"title": "Wide", "link": goto, "domain": "d" * 120 + ".example.net"},
        {"link": goto},
        *({"title": f"T{i}", "link": f"https://example.com/{i}", "domain": "example.com"} for i in range(8)),
    ]
    replies = {
        "rows": (200, {**ok, "organic_results": rows, "knowledge_graph": {"image": image}}),
        "missing": (200, ok),
        "empty": (200, {**ok, "organic_results": []}),
        "no results": (200, {**ok, "error": "Google didn't return any results."}),
        "401": (401, {"error": "secret body"}),
        "429": (429, {"error": "secret body"}),
        "error in 200": (200, {**ok, "error": "secret body"}),
        "failed": (200, {"search_metadata": {"status": "Error"}}),
        "no status": (200, {"organic_results": []}),
        "not an object": (200, ["secret body"]),
        "not a list": (200, {**ok, "organic_results": {"title": "secret body"}}),
        "empty dict": (200, {**ok, "organic_results": {}}),
        "no usable row": (200, {**ok, "organic_results": ["secret body"]}),
    }
    sent: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if request.url.host == "api.search.tinyfish.ai":
            return httpx.Response(200, json={"results": [{"title": "Fallback"}]})
        query = request.url.params["q"]
        if query == "offline":
            raise httpx.ConnectError("secret body")
        if query == "slow":
            await asyncio.sleep(5)
            return httpx.Response(200, json={**ok, "organic_results": [{"title": "Late", "link": "https://example.com/late"}]})
        status, body = replies[query]
        return httpx.Response(status, json=body)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setattr(web, "search_health", SearchHealth())

    apply_webui_env_section_patch("llm", {"searchapi_api_key": " sa-test-key ", "web_search_provider": "keenable"})
    assert (await web.handle_web_search({"query": "rows"}))["error"] == "web_search_unconfigured"
    assert not sent

    apply_webui_env_section_patch("llm", {"web_search_provider": "searchapi"})
    found, empty = await asyncio.gather(*(web.handle_web_search({"query": q}) for q in ("rows", "empty")))
    assert "data:image" not in json.dumps(found)
    results = found["result"]["results"]
    assert results[0] == {"title": "Goto (example.com)", "url": goto, "snippet": "2 days ago — S"}
    assert len(results[1]["title"]) == 160 and results[1]["title"].endswith("L (example.org)")
    assert len(results[2]["title"]) <= 160 and "\n" not in results[2]["title"]
    assert results[3] == {"title": goto, "url": goto, "snippet": ""}
    assert results[4] == {"title": "T0", "url": "https://example.com/0", "snippet": ""}
    assert len(results) == 8
    assert empty["result"]["count"] == 0
    assert sent[0].method == "GET"
    assert str(sent[0].url) == "https://www.searchapi.io/api/v1/search?engine=google&q=rows"
    assert sent[0].headers["authorization"] == "Bearer sa-test-key"

    for query in ("missing", "no results"):
        assert (await web.handle_web_search({"query": query}))["result"]["results"] == []
    caplog.set_level("DEBUG")
    monkeypatch.setattr(web, "WEB_SEARCH_BACKEND_TIMEOUT_SEC", 0.2)
    for query in (*list(replies)[4:], "offline", "slow"):
        monkeypatch.setattr(web, "search_health", SearchHealth())
        failed = await web.handle_web_search({"query": query})
        assert failed["error"] == "web_search_failed", query
        assert "sa-test-key" not in str(failed) + caplog.text
        assert "secret body" not in str(failed) + caplog.text

    apply_webui_env_section_patch("llm", {"tinyfish_api_key": "tf-test-key", "web_search_fallback_order": ["tinyfish"]})
    fallback = await web.handle_web_search({"query": "error in 200"})
    assert fallback["result"]["results"][0]["title"] == "Fallback"


def test_runtime_snapshot_webui_opt_in_roundtrip(isolated_webui_settings) -> None:
    from pallas.console.webui import apply_webui_env_section_patch

    payload = apply_webui_env_section_patch("llm", {"llm_runtime_snapshot_enabled": True})

    stored = json.loads(isolated_webui_settings.read_text(encoding="utf-8"))["env"]
    assert stored["LLM_RUNTIME_SNAPSHOT_ENABLED"] == "true"
    fields = {field["name"]: field for field in payload["fields"]}
    assert fields["llm_runtime_snapshot_enabled"]["current"] is True


def test_llm_section_payload_exposes_ui_metadata(isolated_webui_settings) -> None:
    from pallas.console.webui.env_sections import apply_webui_env_section_patch, webui_env_section_payload
    from pallas.product.llm.config import get_llm_config

    legacy = {"LLM_EMBEDDING_API_BACKENDS": '[{"provider_id":"old"}]'}
    isolated_webui_settings.write_text(json.dumps({"env": legacy}), encoding="utf-8")
    patch = {
        "llm_ambient_turn_window": False, "llm_ambient_turn_idle_sec": 2.25,
        "llm_account_choices_enabled": True, "llm_plan_checkin_enabled": True,
        "llm_reply_quote_frequency": "often", "llm_reply_quote_cooldown_sec": 0,
        "llm_reply_mention_enabled": False, "llm_background_mention_enabled": False,
    }
    saved = apply_webui_env_section_patch("llm", patch)
    stored = json.loads(isolated_webui_settings.read_text(encoding="utf-8"))["env"]
    assert legacy.items() <= stored.items()
    assert saved["application"]["runtime_status"] == "applied"
    assert all(getattr(get_llm_config(), key) == value for key, value in patch.items())

    data = webui_env_section_payload("llm")
    ui = data["llm_ui"]
    assert ui["strategy_areas"]
    assert ui["strategy_groups"]
    assert {panel["id"] for panel in ui["panels"]} == {
        "session",
        "memory",
        "budget",
        "search",
        "tools",
        "sticker",
        "advanced",
    }
    assert set(ui["hidden_fields"]) | {name for group in ui["strategy_groups"] for name in group["field_names"]} == {
        field["name"] for field in data["fields"]
    }
    assert data["field_groups"][0]["description"]
    assert data["field_groups"][0]["area"]

    by_name = {field["name"]: field for field in data["fields"]}
    assert all(by_name[key]["current"] == value for key, value in patch.items())
    assert by_name["llm_chat_char_budget"]["ui_surface"] == "budget"
    assert "llm_embedding_api_backends" not in by_name
    assert "backends" not in by_name["llm_embedding_provider_id"]["ui_gateway"]
    assert by_name["llm_chat_enabled"]["ui_surface"] == "internal"
    assert by_name["llm_chat_enabled"]["ui_group"] == ""
    assert by_name["llm_memory_decay_half_life_days"]["ui_surface"] == "advanced"
    assert by_name["web_search_provider"]["kind"] == "enum"
    assert by_name["web_search_strategy"]["kind"] == "enum"
    assert by_name["llm_reply_quote_frequency"]["kind"] == "enum"
    assert by_name["llm_reply_mention_cooldown_sec"]["ui_depends_on"] == {"llm_reply_mention_enabled": "true"}
    assert by_name["web_search_fallback_order"]["kind"] == "json"
    assert by_name["web_search_provider"]["ui_surface"] == "search"
    assert by_name["llm_reply_typo_rate"]["ui_depends_on"] == {
        "llm_reply_postprocess_enabled": "true",
        "llm_reply_typo_enabled": "true",
    }


def test_mcp_server_toggle_roundtrip_and_reload(isolated_webui_settings, monkeypatch):
    from pallas.console.webui import env_sections
    from pallas.product.llm.config import clear_llm_config_cache, get_llm_config

    reloads = []
    monkeypatch.setattr(
        "pallas.product.llm.tools.bootstrap.ensure_llm_tools_bootstrapped",
        lambda *, force: reloads.append((force, [server.enabled for server in get_llm_config().mcp_servers])),
    )
    clear_llm_config_cache()
    try:
        server = {"id": "demo", "transport": "stdio", "command": ["fixture-never-executed"], "enabled_tools": ["ping"]}
        for toggle in (False, True):
            result = env_sections.apply_webui_env_section_patch("llm", {"mcp_servers": [{**server, "enabled": toggle}]})
            assert result["application"]["saved"] is True
            persisted = json.loads(isolated_webui_settings.read_text())["env"]["LLM_MCP_SERVERS"]
            assert json.loads(persisted)[0]["enabled"] is toggle
            current = get_llm_config().mcp_servers[0]
            assert current.enabled is toggle and current.command == server["command"]
            assert current.enabled_tools == server["enabled_tools"]
        assert reloads == [(True, [False]), (True, [True])]
    finally:
        clear_llm_config_cache()


def test_core_checks_all_sections_before_writing(isolated_webui_settings):
    from packages.pb_core.config import apply_pb_core_patch
    from pallas.console.webui.env_sections import WebuiConfigInputError

    before = isolated_webui_settings.read_bytes() if isolated_webui_settings.exists() else None
    with pytest.raises(WebuiConfigInputError):
        apply_pb_core_patch({"smtp_server": "smtp.example.com", "claim_ttl_sec": 1})
    assert (isolated_webui_settings.read_bytes() if isolated_webui_settings.exists() else None) == before

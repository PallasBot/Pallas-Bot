from typing import Literal

import pytest
from pydantic import BaseModel, Field, ValidationError

from pallas.console.webui.plugin_api import (
    find_loaded_plugin,
    format_validation_error,
    normalize_patch_value,
    plugin_config_model_by_name,
    plugin_config_payload,
    plugin_field_env_key,
    plugin_nested_field_leaves,
)


class SampleConfig(BaseModel):
    tags: list[int] = Field(default_factory=list)
    ratio: float = Field(default=1.0, ge=0.0)
    interval_sec: Literal[60, 120, 300, 600, 900, 1800, 3600] = 300
    mode: Literal["auto", "session"] = "auto"


class NestedInner(BaseModel):
    github_proxy_url: str = ""
    check_res_update: bool = False


class NestedConfig(BaseModel):
    skland: NestedInner = Field(default_factory=NestedInner)
    gacha_render_max: int = 30


class RepeaterConfig(BaseModel):
    learn_concurrency: int = 1
    answer_threshold: int = 3
    answer_threshold_weights: list[int] = [7, 23, 70]
    reaction_probability: float = 0.1


def test_repeater_rejects_invalid_changes_before_writing(monkeypatch) -> None:
    from pallas.console.webui import plugin_api

    monkeypatch.setattr(plugin_api, "plugin_config_model_by_name", lambda _: (None, "repeater.config", RepeaterConfig))
    monkeypatch.setattr(plugin_api, "read_current_plugin_config", lambda *_: RepeaterConfig())
    monkeypatch.setattr(plugin_api, "upsert_repo_settings_items", lambda _: pytest.fail("unexpected write"))
    for patch in (
        {"answer_threshold": 2},
        {"answer_threshold_weights": []},
        {"answer_threshold_weights": [0, 0]},
        {"answer_threshold_weights": [-1, 2]},
        {"reaction_probability": 1.01},
    ):
        with pytest.raises(ValueError):
            plugin_api.apply_plugin_config_patch("repeater", patch)


def test_repeater_presets_round_trip_without_overwriting_legacy_values() -> None:
    from pallas.console.webui.repeater_settings import repeater_groups, validate_repeater_changes

    fields = [{"name": "answer_threshold"}, {"name": "answer_threshold_weights"}]
    repeater_groups(fields)
    for preset in fields[0]["ui_widget"]["presets"]:
        values = {"answer_threshold": preset["threshold"], "answer_threshold_weights": preset["weights"]}
        validate_repeater_changes(values, set(values))
    validate_repeater_changes({"answer_threshold": 0, "learn_concurrency": 4}, {"learn_concurrency"})


def test_normalize_patch_null_list_uses_empty_list() -> None:
    field = SampleConfig.model_fields["tags"]
    assert normalize_patch_value(field, None) == []


def test_normalize_patch_coerces_numeric_literal_string() -> None:
    field = SampleConfig.model_fields["interval_sec"]
    assert normalize_patch_value(field, "1800") == 1800
    assert normalize_patch_value(field, 1800) == 1800
    assert normalize_patch_value(field, 1800.0) == 1800


def test_normalize_patch_keeps_string_literal() -> None:
    field = SampleConfig.model_fields["mode"]
    assert normalize_patch_value(field, "session") == "session"


def test_plugin_field_env_key_repeater_learn() -> None:
    assert plugin_field_env_key("repeater", "learn_concurrency") == "PALLAS_REPEATER_LEARN_CONCURRENCY"
    assert plugin_field_env_key("repeater", "answer_threshold") == "ANSWER_THRESHOLD"
    assert plugin_field_env_key("sing", "sing_enable") == "SING_ENABLE"


def test_plugin_field_env_key_help_renderer() -> None:
    assert plugin_field_env_key("help", "renderer") == "PALLAS_HELP_RENDERER"


def test_nested_field_leaves_flattens_nested_model() -> None:
    """嵌套 BaseModel 字段应展开为叶字段，env 键用 ``__`` 分隔前缀。"""
    leaves = plugin_nested_field_leaves(NestedConfig)
    by_name = {leaf["name"]: leaf for leaf in leaves}
    # 嵌套字段展开为 skland.<field>
    assert "skland.github_proxy_url" in by_name
    assert "skland.check_res_update" in by_name
    # 顶层标量字段保留原名
    assert "gacha_render_max" in by_name
    # 嵌套字段 env 键带 SKLAND 前缀（大写 + __ 分隔）；标量不带前缀
    assert by_name["skland.github_proxy_url"]["env_key"] == "SKLAND__GITHUB_PROXY_URL"
    assert by_name["gacha_render_max"]["env_key"] == "GACHA_RENDER_MAX"


def test_nested_plugin_config_payload_expands_nested_model(monkeypatch, tmp_path) -> None:
    """plugin_config_payload 对嵌套 Config 展开为叶字段行。"""
    from pallas.console.webui import plugin_api

    def _fake_model_by_name(name):
        return object(), "nonebot_plugin_skland", NestedConfig

    def _fake_read_current(module_name, cfg_cls):
        return NestedConfig(
            skland=NestedInner(github_proxy_url="http://proxy", check_res_update=True), gacha_render_max=42
        )

    monkeypatch.setattr(plugin_api, "plugin_config_model_by_name", _fake_model_by_name)
    monkeypatch.setattr(plugin_api, "read_current_plugin_config", _fake_read_current)
    monkeypatch.setattr("pallas.core.foundation.config.repo_settings._REPO_ROOT", tmp_path)
    monkeypatch.setenv("SKLAND__GITHUB_PROXY_URL", "http://proxy")

    payload = plugin_config_payload("skland")

    names = [f["name"] for f in payload["fields"]]
    assert "skland.github_proxy_url" in names
    assert "skland.check_res_update" in names
    assert "gacha_render_max" in names
    by_name = {f["name"]: f for f in payload["fields"]}
    # 展开后字段 name 为点路径，env_key 带 __ 前缀
    assert by_name["skland.github_proxy_url"]["env_key"] == "SKLAND__GITHUB_PROXY_URL"
    assert by_name["skland.github_proxy_url"]["value_source"] == "process_env"
    assert by_name["skland.check_res_update"]["current"] is True
    assert by_name["gacha_render_max"]["current"] == 42


def test_apply_nested_plugin_config_patch_rebuilds_nested(monkeypatch) -> None:
    """apply 对嵌套点路径保存时重建嵌套 dict 并写 __ 分隔 env 键。"""
    from pallas.console.webui import plugin_api

    def _fake_model_by_name(name):
        return object(), "nonebot_plugin_skland", NestedConfig

    def _fake_read_current(module_name, cfg_cls):
        return NestedConfig()

    upserted: dict[str, str] = {}

    def _fake_upsert(items):
        upserted.update(items)

    monkeypatch.setattr(plugin_api, "plugin_config_model_by_name", _fake_model_by_name)
    monkeypatch.setattr(plugin_api, "read_current_plugin_config", _fake_read_current)
    monkeypatch.setattr(plugin_api, "upsert_repo_settings_items", _fake_upsert)
    monkeypatch.setattr(plugin_api, "reload_plugin_config", lambda _m: True)
    monkeypatch.setattr(
        "pallas.core.plugin_reload.metadata_index.reload_metadata_after_plugin_config_save",
        lambda _n: None,
    )

    payload = plugin_api.apply_plugin_config_patch(
        "skland",
        {"skland.github_proxy_url": "http://new-proxy", "gacha_render_max": 99},
    )

    # 嵌套 env 键用 __ 前缀，标量用原名大写
    assert upserted["SKLAND__GITHUB_PROXY_URL"] == "http://new-proxy"
    assert upserted["GACHA_RENDER_MAX"] == "99"
    # payload 回传 current 展开正确
    by_name = {f["name"]: f for f in payload["fields"]}
    assert by_name["skland.github_proxy_url"]["current"] == "http://new-proxy"
    assert by_name["gacha_render_max"]["current"] == 99
    assert payload["application"] == {
        "saved": True,
        "runtime_status": "unknown",
        "message": "配置已保存，但无法确认完整运行态已更新。",
    }


def test_apply_plugin_config_patch_reports_saved_reload_failure_without_details(monkeypatch) -> None:
    from pallas.console.webui import plugin_api

    def _fake_model_by_name(name):
        return object(), "sample_plugin", NestedConfig

    monkeypatch.setattr(plugin_api, "plugin_config_model_by_name", _fake_model_by_name)
    monkeypatch.setattr(plugin_api, "read_current_plugin_config", lambda _module, _cls: NestedConfig())
    monkeypatch.setattr(plugin_api, "upsert_repo_settings_items", lambda _items: None)
    monkeypatch.setattr(
        plugin_api,
        "reload_plugin_config",
        lambda _module: (_ for _ in ()).throw(RuntimeError("sensitive config value")),
    )
    monkeypatch.setattr(
        "pallas.core.plugin_reload.metadata_index.reload_metadata_after_plugin_config_save",
        lambda _name: None,
    )

    payload = plugin_api.apply_plugin_config_patch("sample_plugin", {"gacha_render_max": 99})

    assert payload["application"] == {
        "saved": True,
        "runtime_status": "reload_failed",
        "message": "配置已保存，但运行态热载失败，请检查服务日志。",
    }
    assert "sensitive config value" not in repr(payload["application"])


def test_repeater_reload_failure_after_write_reports_saved_reload_failed(monkeypatch) -> None:
    from pallas.console.webui import plugin_api

    upserted: dict[str, str] = {}
    monkeypatch.setattr(
        plugin_api, "plugin_config_model_by_name", lambda _name: (None, "repeater.config", RepeaterConfig)
    )
    monkeypatch.setattr(plugin_api, "read_current_plugin_config", lambda _module, _cls: RepeaterConfig())
    monkeypatch.setattr(plugin_api, "upsert_repo_settings_items", lambda items: upserted.update(items))
    monkeypatch.setattr(plugin_api, "reload_plugin_config", lambda _module: True)
    monkeypatch.setattr(
        "pallas.core.plugin_reload.metadata_index.reload_metadata_after_plugin_config_save",
        lambda _name: None,
    )
    monkeypatch.setattr(
        plugin_api,
        "schedule_repeater_learn_reload",
        lambda: (_ for _ in ()).throw(RuntimeError("sensitive reload value")),
    )
    monkeypatch.setattr(
        plugin_api,
        "plugin_config_payload",
        lambda name, **_kwargs: {"plugin": name, "fields": []},
    )

    payload = plugin_api.apply_plugin_config_patch("repeater", {"learn_concurrency": 4})

    assert upserted == {"PALLAS_REPEATER_LEARN_CONCURRENCY": "4"}
    assert payload["application"]["saved"] is True
    assert payload["application"]["runtime_status"] == "reload_failed"
    assert "sensitive reload value" not in repr(payload)


def test_plugin_config_response_failure_reports_confirmed_write_safely(monkeypatch) -> None:
    from pallas.console.webui import plugin_api
    from pallas.console.webui.plugin_api import PluginConfigApplyError

    monkeypatch.setattr(plugin_api, "plugin_config_model_by_name", lambda _name: (None, "sample_plugin", NestedConfig))
    monkeypatch.setattr(plugin_api, "read_current_plugin_config", lambda _module, _cls: NestedConfig())
    monkeypatch.setattr(plugin_api, "upsert_repo_settings_items", lambda _items: None)
    monkeypatch.setattr(plugin_api, "reload_plugin_config", lambda _module: True)
    monkeypatch.setattr(
        "pallas.core.plugin_reload.metadata_index.reload_metadata_after_plugin_config_save",
        lambda _name: None,
    )
    monkeypatch.setattr(
        plugin_api,
        "plugin_config_payload",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("sensitive response value")),
    )

    with pytest.raises(PluginConfigApplyError) as exc:
        plugin_api.apply_plugin_config_patch("sample_plugin", {"gacha_render_max": 99})

    assert exc.value.detail == {
        "code": "PLUGIN_CONFIG_PARTIAL_SAVE",
        "save_state": "unknown",
        "write_state": "written",
        "saved_sections": ["plugin_config"],
        "failed_section": "unknown",
        "message": "配置已写入，但响应构造失败，运行状态未知。请刷新配置核对。",
    }
    assert "sensitive response value" not in repr(exc.value.detail)


def test_plugin_without_reload_hook_reports_unknown_not_restart_required(monkeypatch) -> None:
    from pallas.console.webui import plugin_api

    monkeypatch.setattr(plugin_api, "plugin_config_model_by_name", lambda _name: (None, "sample_plugin", NestedConfig))
    monkeypatch.setattr(plugin_api, "read_current_plugin_config", lambda _module, _cls: NestedConfig())
    monkeypatch.setattr(plugin_api, "upsert_repo_settings_items", lambda _items: None)
    monkeypatch.setattr(plugin_api, "reload_plugin_config", lambda _module: False)
    monkeypatch.setattr(
        "pallas.core.plugin_reload.metadata_index.reload_metadata_after_plugin_config_save",
        lambda _name: None,
    )

    payload = plugin_api.apply_plugin_config_patch("sample_plugin", {"gacha_render_max": 99})

    assert payload["application"]["saved"] is True
    assert payload["application"]["runtime_status"] == "unknown"


def test_plugin_raw_toml_uses_the_same_application_result(monkeypatch) -> None:
    from pallas.console.webui import plugin_api

    class Config(BaseModel):
        enabled: bool = False

    monkeypatch.setattr(plugin_api, "plugin_config_model_by_name", lambda _name: (None, "fixture", Config))
    seen: dict[str, object] = {}

    def apply_patch(name, patch):
        seen["name"] = name
        seen["patch"] = patch
        return {
            "plugin": name,
            "module": "fixture",
            "fields": [],
            "application": {"saved": True, "runtime_status": "unknown", "message": "fixed"},
        }

    monkeypatch.setattr(plugin_api, "apply_plugin_config_patch", apply_patch)

    payload = plugin_api.apply_plugin_config_raw_toml("fixture", "[env]\nENABLED = true\n")

    assert seen == {"name": "fixture", "patch": {"enabled": True}}
    assert payload["application"]["saved"] is True


def test_format_validation_error_includes_field() -> None:
    with pytest.raises(ValidationError) as exc:
        SampleConfig(ratio=-1)

    msg = format_validation_error(exc.value)
    assert "ratio" in msg


def test_find_loaded_plugin_matches_official_pip_module(monkeypatch) -> None:
    class FakeLoadedPlugin:
        name = "pallas_plugin_draw"
        module = type("Mod", (), {"__name__": "pallas_plugin_draw"})()

    monkeypatch.setattr("pallas.console.webui.plugin_api.get_loaded_plugins", lambda: [FakeLoadedPlugin()])

    matched = find_loaded_plugin("draw")

    assert matched is not None
    assert matched.name == "pallas_plugin_draw"


def test_plugin_config_model_by_name_resolves_official_pip_module(monkeypatch) -> None:
    class Config(BaseModel):
        enabled: bool = True

    class FakeLoadedPlugin:
        name = "pallas_plugin_draw"
        module = type("Mod", (), {"__name__": "pallas_plugin_draw"})()

    monkeypatch.setattr("pallas.console.webui.plugin_api.get_loaded_plugins", lambda: [FakeLoadedPlugin()])
    monkeypatch.setattr(
        "importlib.import_module",
        lambda module_name: (
            type("CfgModule", (), {"Config": Config})() if module_name == "pallas_plugin_draw.config" else None
        ),
    )

    plugin_obj, module_name, cfg_cls = plugin_config_model_by_name("draw")

    assert plugin_obj is not None
    assert module_name == "pallas_plugin_draw"
    assert cfg_cls is Config


def test_config_search_indexes_metadata_without_reading_values_or_hidden_fields(monkeypatch) -> None:
    from pallas.console.webui import config_search

    class SearchConfig(BaseModel):
        enable_kick_ban: bool = Field(default=True, description="Bot 被踢出群时自动拉黑")
        api_key: str = Field(default="never-return-secret", description="服务密钥")
        hidden_field: str = Field(default="hidden-secret", json_schema_extra={"ui_hidden": True})

    monkeypatch.setattr(config_search, "plugin_config_model_by_name", lambda _: (None, "greeting", SearchConfig))
    index = config_search.config_search_index([
        {"resolved_plugin_id": "greeting", "configurable": True, "metadata": {"name": "牛牛欢迎"}},
    ])
    fields = [row for row in index["fields"] if row["source"] == "greeting"]
    assert {row["name"] for row in fields} == {"enable_kick_ban", "api_key"}
    assert fields[0]["label"] == "被踢出群时加入黑名单"
    assert all(row["source_label"] == "牛牛欢迎" for row in fields)
    assert "never-return-secret" not in repr(index)
    assert "hidden-secret" not in repr(index)
    assert all("current" not in row and "default" not in row for row in index["fields"])
    assert any(row["name"] == "web_search_provider" and row["surface"] == "search" for row in index["fields"])


def test_incomplete_group_rollback_cannot_restore_a_larger_scope(monkeypatch):
    from pallas.console.webui import config_history as history

    key = history.GROUPS
    fields = {key: {"env_key": "GROUPS", "can_inherit": True, "kind": "json"}}
    change = {"field": key, "before": None, "after": "{}", "hidden": False}
    monkeypatch.setattr(history, "history", lambda _: [{"id": "batch", "changes": [change]}])
    monkeypatch.setattr(history.repo, "_load_webui_json_upper", lambda: {"GROUPS": "{}"})
    for partial in ({"group": "1"}, {"field": key, "group": ""}, {"field": key, "group": None},
                    {"field": key, "group": "0"}, {"field": "other", "group": "1"}):
        with pytest.raises(ValueError, match="群"):
            history.rollback("repeater", {"id": "batch", **partial}, fields)

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, Request
from fastapi.routing import _IncludedRouter
from fastapi.testclient import TestClient

from packages.pb_webui import extended_api as mod
from packages.pb_webui import plugins_console_api
from packages.pb_webui.config import Config


def _find_console_route(app: FastAPI, path: str, method: str):
    """FastAPI 0.141 include_router 把路由包进 _IncludedRouter，需展开查找。"""

    def _walk(routes):
        for route in routes:
            if isinstance(route, _IncludedRouter):
                yield from _walk(route.effective_candidates())
            else:
                yield route

    for candidate in _walk(app.routes):
        if getattr(candidate, "path", "") == path and method in (
            getattr(getattr(candidate, "original_route", None), "methods", None) or set()
        ):
            return candidate
    raise LookupError(f"{method} {path}")


def _build_client(monkeypatch) -> TestClient:
    monkeypatch.setattr(mod, "_check_pallas_write_token", lambda *a, **k: None)
    monkeypatch.setattr(mod, "_require_pallas_token_configured", lambda *a, **k: None)
    monkeypatch.setattr(mod, "ensure_console_metrics_hooks", lambda: None)
    app = FastAPI()
    mod.register_extended_api(app, api_base="/pallas/api", plugin_config=Config())
    return TestClient(app)


def test_plugin_governance_get_returns_commands_and_runtime(monkeypatch) -> None:
    monkeypatch.setattr(
        "pallas.core.plugin_capabilities.build_plugin_capabilities_ui",
        lambda: {
            "plugins": [
                {
                    "plugin": "sing",
                    "title": "牛牛唱歌",
                    "commands": [
                        {
                            "command_id": "sing.play",
                            "label": "牛牛唱歌",
                            "default_level": "everyone",
                            "effective_level": "staff",
                            "default_cd_sec": 3,
                            "effective_cd_sec": 9,
                        }
                    ],
                    "llm_tools": [],
                    "storage_keys": [],
                    "reload_policy": "config_only",
                    "activation_policy": "workers-restart",
                }
            ],
            "levels": [],
        },
    )
    monkeypatch.setattr(
        "packages.pb_webui.plugins_console_api._list_plugins_dict",
        lambda: [
            {
                "package": "sing",
                "name": "sing",
                "global_disable_protected": True,
                "help_ignored": True,
                "usage": "唱歌",
                "metadata": {
                    "extra": {
                        "menu_data": [
                            {
                                "func": "唱歌",
                                "trigger_condition": "牛牛唱歌 xxx",
                                "trigger_scene": "群内",
                                "brief_des": "唱一首歌。",
                                "command_permission": "sing.play",
                            }
                        ]
                    }
                },
            }
        ],
    )
    monkeypatch.setattr("packages.help.visibility.load_help_hidden_plugins", lambda: ["help", "sing"])
    monkeypatch.setattr("packages.help.global_disable.load_global_disabled_plugins", lambda: ["sing"])

    async def fake_list_blocked(_plugin: str) -> list[int]:
        return [111, 222]

    monkeypatch.setattr(
        "pallas.core.perm.plugin_acl.list_plugin_blocked_user_ids",
        fake_list_blocked,
    )
    monkeypatch.setattr(
        "pallas.core.perm.schema.build_command_perm_ui",
        lambda _overrides: {
            "plugins": [
                {
                    "plugin": "sing",
                    "title": "牛牛唱歌",
                    "commands": [
                        {
                            "command_id": "sing.play",
                            "label": "牛牛唱歌",
                            "default_level": "everyone",
                            "effective_level": "staff",
                        }
                    ],
                }
            ],
            "levels": [],
        },
    )
    monkeypatch.setattr(
        "pallas.core.limits.schema.build_command_limits_ui",
        lambda _overrides: {
            "plugins": [
                {
                    "plugin": "sing",
                    "title": "牛牛唱歌",
                    "commands": [
                        {
                            "command_id": "sing.play",
                            "label": "牛牛唱歌",
                            "default_cd_sec": 3,
                            "effective_cd_sec": 9,
                        }
                    ],
                }
            ]
        },
    )

    client = _build_client(monkeypatch)
    response = client.get("/pallas/api/plugins/sing/governance")

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["ok"] is True
    assert payload["data"]["commands"][0]["command_id"] == "sing.play"
    assert payload["data"]["commands"][0]["trigger_condition"] == "牛牛唱歌 xxx"
    assert payload["data"]["perm_ui_filtered"]["plugins"][0]["commands"][0]["trigger_condition"] == "牛牛唱歌 xxx"
    assert payload["data"]["menu_items"][0]["command_permission"] == "sing.play"
    assert payload["data"]["runtime"]["global_disable"] is True
    assert payload["data"]["runtime"]["help_hidden"] is True
    assert payload["data"]["runtime"]["global_disable_protected"] is True
    assert payload["data"]["runtime"]["help_ignored"] is True
    assert payload["data"]["perm_ui_filtered"]["levels"] == []
    assert payload["data"]["perm_ui_filtered"]["plugins"][0]["commands"][0]["command_id"] == "sing.play"
    assert payload["data"]["limits_ui_filtered"]["plugins"][0]["commands"][0]["command_id"] == "sing.play"
    assert payload["data"]["blocked_user_ids"] == [111, 222]
    assert payload["data"]["activation_policy"] == "workers-restart"


def test_plugin_governance_put_filters_only_plugin_prefix(monkeypatch) -> None:
    saved_env: dict[str, str] = {}
    cleared: dict[str, bool] = {"perm": False, "limits": False}

    def fake_upsert_env(items):
        saved_env.update(items)

    async def fake_invalidate_disabled_plugin_gate_cache(*, clear_all: bool = False) -> None:
        assert clear_all is True

    monkeypatch.setattr("pallas.api.config.upsert_repo_settings_items", fake_upsert_env)
    monkeypatch.setattr(
        "pallas.core.perm.config.clear_cmd_perm_cache",
        lambda: cleared.__setitem__("perm", True),
    )
    monkeypatch.setattr(
        "pallas.core.limits.config.clear_command_limits_cache",
        lambda: cleared.__setitem__("limits", True),
    )
    monkeypatch.setattr("packages.help.visibility.load_help_hidden_plugins", list)
    monkeypatch.setattr("packages.help.global_disable.load_global_disabled_plugins", list)
    monkeypatch.setattr(
        "packages.help.visibility.save_help_hidden_plugins",
        lambda hidden: sorted(set(hidden)),
    )
    monkeypatch.setattr(
        "packages.help.global_disable.save_global_disabled_plugins",
        lambda disabled: sorted(set(disabled)),
    )
    monkeypatch.setattr(
        "packages.help.plugin_manager.invalidate_disabled_plugin_gate_cache",
        fake_invalidate_disabled_plugin_gate_cache,
    )
    monkeypatch.setattr(
        "pallas.core.perm.config.get_cmd_perm_config",
        lambda: type("_Cfg", (), {"command_permission_overrides": {}})(),
    )
    monkeypatch.setattr(
        "pallas.core.limits.config.get_command_limits_config",
        lambda: type("_Cfg", (), {"command_limit_overrides": {}})(),
    )
    monkeypatch.setattr(mod, "drop_read_cache", lambda *a, **k: None)

    async def fake_sync_blocked(plugin: str, user_ids: list[int]) -> list[int]:
        assert plugin == "sing"
        assert user_ids == [333]
        return [333]

    monkeypatch.setattr(
        "pallas.core.perm.plugin_acl.sync_plugin_blocked_user_ids",
        fake_sync_blocked,
    )
    monkeypatch.setattr("pallas.core.perm.plugin_acl.list_plugin_blocked_user_ids", AsyncMock(return_value=[]))

    client = _build_client(monkeypatch)
    response = client.put(
        "/pallas/api/plugins/sing/governance",
        json={
            "command_permission_overrides": {
                "sing.play": "staff",
                "other_plugin.run": "superuser",
            },
            "command_limit_overrides": {
                "sing.play": 12,
                "other_plugin.run": 99,
            },
            "global_disable": True,
            "help_hidden": True,
            "blocked_user_ids": [333],
        },
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["ok"] is True
    saved_perm = json.loads(saved_env["PALLAS_COMMAND_PERMISSION_OVERRIDES"])
    saved_limit = json.loads(saved_env["PALLAS_COMMAND_LIMIT_OVERRIDES"])
    assert saved_perm == {"sing.play": "staff"}
    assert saved_limit == {"sing.play": 12}
    assert cleared == {"perm": True, "limits": True}
    assert payload["data"]["runtime"]["global_disable"] is True
    assert payload["data"]["runtime"]["help_hidden"] is True
    assert payload["data"]["blocked_user_ids"] == [333]


async def test_plugin_governance_put_omitted_fields_keep_existing_state(monkeypatch) -> None:
    saved_disabled: list[list[str]] = []
    unexpected_writes: list[str] = []
    audit_messages: list[tuple[object, ...]] = []

    def record_env_write(_items) -> None:
        unexpected_writes.append("command_overrides")

    async def record_acl_write(_plugin: str, _user_ids: list[int]) -> list[int]:
        unexpected_writes.append("blocked_user_ids")
        return []

    async def fake_list_blocked(_plugin: str) -> list[int]:
        return []

    async def fake_invalidate_disabled_plugin_gate_cache(*, clear_all: bool = False) -> None:
        assert clear_all is True

    monkeypatch.setattr("pallas.api.config.upsert_repo_settings_items", record_env_write)
    monkeypatch.setattr(
        "pallas.core.perm.config.get_cmd_perm_config",
        lambda: type("_Cfg", (), {"command_permission_overrides": {}})(),
    )
    monkeypatch.setattr(
        "pallas.core.limits.config.get_command_limits_config",
        lambda: type("_Cfg", (), {"command_limit_overrides": {}})(),
    )
    monkeypatch.setattr("packages.help.visibility.load_help_hidden_plugins", list)
    monkeypatch.setattr("packages.help.global_disable.load_global_disabled_plugins", lambda: ["dream"])
    monkeypatch.setattr(
        "packages.help.visibility.save_help_hidden_plugins",
        lambda hidden: sorted(set(hidden)),
    )
    monkeypatch.setattr(
        "packages.help.global_disable.save_global_disabled_plugins",
        lambda disabled: saved_disabled.append(list(disabled)) or sorted(set(disabled)),
    )
    monkeypatch.setattr(
        "packages.help.plugin_manager.invalidate_disabled_plugin_gate_cache",
        fake_invalidate_disabled_plugin_gate_cache,
    )
    monkeypatch.setattr("pallas.core.perm.plugin_acl.sync_plugin_blocked_user_ids", record_acl_write)
    monkeypatch.setattr("pallas.core.perm.plugin_acl.list_plugin_blocked_user_ids", fake_list_blocked)
    monkeypatch.setattr(
        "packages.pb_webui.plugins_console_api.logger.info",
        lambda _message, *args: audit_messages.append(args),
    )
    monkeypatch.setattr("packages.pb_webui.plugins_console_api.check_pallas_write_token", lambda *a, **k: None)
    monkeypatch.setattr("packages.pb_webui.plugins_console_api.drop_read_cache", lambda *a, **k: None)
    monkeypatch.setattr(mod, "drop_read_cache", lambda *a, **k: None)

    app = FastAPI()
    mod.register_extended_api(app, api_base="/pallas/api", plugin_config=Config())
    route = _find_console_route(app, "/pallas/api/plugins/{plugin_name}/governance", "PUT")
    response = await route.endpoint(
        plugin_name="dream",
        body=plugins_console_api.PluginGovernanceBody(help_hidden=True),
        request=Request({"type": "http", "client": ("testclient", 123)}),
        token=None,
        x_pallas_token=None,
    )

    payload = json.loads(response.body)
    assert response.status_code == 200
    assert saved_disabled == []
    assert unexpected_writes == []
    assert payload["data"]["runtime"] == {
        "global_disable": True,
        "help_hidden": True,
        "global_disable_revision": "b98e544aebedb29d",
    }
    assert audit_messages[-1:] == [
        (
            "testclient",
            "dream",
            '{"help_hidden":{"before":false,"after":true}}',
        )
    ]


def test_plugin_governance_put_keeps_existing_overrides_and_honors_alias_prefix(monkeypatch) -> None:
    saved_env: dict[str, str] = {}

    def fake_upsert_env(items):
        saved_env.update(items)

    async def fake_invalidate_disabled_plugin_gate_cache(*, clear_all: bool = False) -> None:
        assert clear_all is True

    monkeypatch.setattr("pallas.api.config.upsert_repo_settings_items", fake_upsert_env)
    monkeypatch.setattr("packages.help.visibility.load_help_hidden_plugins", list)
    monkeypatch.setattr("packages.help.global_disable.load_global_disabled_plugins", list)
    monkeypatch.setattr(
        "packages.help.visibility.save_help_hidden_plugins",
        lambda hidden: sorted(set(hidden)),
    )
    monkeypatch.setattr(
        "packages.help.global_disable.save_global_disabled_plugins",
        lambda disabled: sorted(set(disabled)),
    )
    monkeypatch.setattr(
        "packages.help.plugin_manager.invalidate_disabled_plugin_gate_cache",
        fake_invalidate_disabled_plugin_gate_cache,
    )
    monkeypatch.setattr(
        "pallas.core.perm.config.get_cmd_perm_config",
        lambda: type(
            "_Cfg",
            (),
            {"command_permission_overrides": {"help.help": "everyone", "relogin.create": "superuser"}},
        )(),
    )
    monkeypatch.setattr(
        "pallas.core.limits.config.get_command_limits_config",
        lambda: type("_Cfg", (), {"command_limit_overrides": {"help.help": 3}})(),
    )
    monkeypatch.setattr(mod, "drop_read_cache", lambda *a, **k: None)

    async def fake_sync_blocked(_plugin: str, user_ids: list[int]) -> list[int]:
        return user_ids

    monkeypatch.setattr(
        "pallas.core.perm.plugin_acl.sync_plugin_blocked_user_ids",
        fake_sync_blocked,
    )
    monkeypatch.setattr("pallas.core.perm.plugin_acl.list_plugin_blocked_user_ids", AsyncMock(return_value=[]))

    client = _build_client(monkeypatch)
    response = client.put(
        "/pallas/api/plugins/relogin_bot/governance",
        json={
            "command_permission_overrides": {
                "relogin.create": "bot_moderator",
                "help.help": "group_moderator",
            },
            "command_limit_overrides": {},
            "global_disable": False,
            "help_hidden": False,
            "blocked_user_ids": [],
        },
    )

    assert response.status_code == 200, response.text
    saved_perm = json.loads(saved_env["PALLAS_COMMAND_PERMISSION_OVERRIDES"])
    assert saved_perm == {
        "help.help": "everyone",
        "relogin.create": "bot_moderator",
    }


def test_plugin_config_get_resolves_official_pip_plugin_short_name(tmp_path, monkeypatch) -> None:
    import sys
    from importlib.machinery import ModuleSpec
    from types import ModuleType

    from pydantic import BaseModel

    from pallas.console.webui import plugin_api, plugin_catalog
    from pallas.core.foundation.config import repo_settings
    from pallas.core.platform.plugin_runtime import resolve

    class DrawConfig(BaseModel):
        enabled: bool = True
        endpoint: str = "https://example.invalid"

    package = ModuleType("pallas_plugin_draw")
    package.__path__ = []
    package.__spec__ = ModuleSpec("pallas_plugin_draw", loader=None, is_package=True)
    config_module = ModuleType("pallas_plugin_draw.config")
    config_module.Config = DrawConfig
    config_module.migrate_legacy_gateway_config = lambda config: config
    monkeypatch.setitem(sys.modules, "pallas_plugin_draw", package)
    monkeypatch.setitem(sys.modules, "pallas_plugin_draw.config", config_module)

    repo_root = tmp_path / "repo"
    monkeypatch.setattr(repo_settings, "_REPO_ROOT", repo_root)
    monkeypatch.setattr(plugin_catalog, "PROJECT_ROOT", repo_root)
    monkeypatch.setattr(plugin_catalog, "_PLUGINS_ROOT", repo_root / "packages")
    monkeypatch.setattr(plugin_catalog, "_loaded_plugin_index", lambda: ({}, {}))
    monkeypatch.setattr(plugin_catalog, "discover_extra_plugin_packages", dict)
    monkeypatch.setattr(plugin_api, "get_loaded_plugins", list)
    monkeypatch.setattr(resolve, "get_loaded_plugins", list)

    client = _build_client(monkeypatch)
    response = client.get("/pallas/api/plugins/draw/config")

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["ok"] is True
    assert payload["data"]["module"]
    assert payload["data"]["fields"]


def test_plugin_config_get_preserves_field_groups_in_response_model(monkeypatch) -> None:
    """GET 经 response_model 序列化后须保留 field_groups，否则前端会退回单组面板。"""
    monkeypatch.setattr(
        "packages.pb_webui.plugins_console_api.plugin_config_payload",
        lambda _name: {
            "plugin": "pb_core",
            "module": "pb_core.config",
            "fields": [{
                "name": "enabled",
                "kind": "bool",
                "required": False,
                "description": "",
                "env_key": "PB_CORE_ENABLED",
                "default": False,
                "current": True,
            }],
            "unexpected_keys": [],
            "field_groups": [
                {"id": "core", "title": "核心", "field_names": ["enabled"]},
                {"id": "mail", "title": "邮件", "field_names": ["smtp_user"]},
            ],
            "hot_reload": True,
        },
    )
    client = _build_client(monkeypatch)
    response = client.get("/pallas/api/plugins/pb_core/config")

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    groups = data.get("field_groups") or []
    assert len(groups) == 2
    assert groups[0]["id"] == "core"
    assert data.get("hot_reload") is True


def test_plugin_config_put_adds_application_without_changing_get_shape(monkeypatch) -> None:
    config = {
        "plugin": "fixture",
        "module": "fixture.config",
        "fields": [],
        "unexpected_keys": [],
    }
    application = {
        "saved": True,
        "runtime_status": "unknown",
        "message": "配置已保存，但无法确认完整运行态已更新。",
    }
    monkeypatch.setattr(plugins_console_api, "plugin_config_payload", lambda _name: config)
    monkeypatch.setattr(
        plugins_console_api,
        "apply_plugin_config_patch",
        lambda *_args: {**config, "application": application},
    )
    monkeypatch.setattr(plugins_console_api, "check_pallas_write_token", lambda *_a, **_kw: None)

    client = _build_client(monkeypatch)
    saved = client.put("/pallas/api/plugins/fixture/config", json={"values": {"enabled": True}})
    fetched = client.get("/pallas/api/plugins/fixture/config")

    assert saved.status_code == 200
    assert saved.json()["data"]["application"] == application
    assert "application" not in fetched.json()["data"]


def test_pb_core_partial_config_save_is_non_2xx_and_does_not_echo_values(monkeypatch) -> None:
    from packages.pb_core import config as pb_core_config
    from pallas.console.webui import env_sections

    def apply_section(section_id, _patch):
        if section_id == "command_start":
            return {
                "fields": [{"name": "command_start", "current": ["!"]}],
                "application": {
                    "saved": True,
                    "runtime_status": "restart_required",
                    "message": "配置已保存，需重启 Bot 后生效。",
                },
            }
        assert section_id == "mail"
        raise ValueError("never-echo-this")

    monkeypatch.setattr(env_sections, "apply_webui_env_section_patch", apply_section)
    monkeypatch.setattr(
        pb_core_config,
        "pb_core_webui_payload",
        lambda **_kwargs: {"plugin": "pb_core", "module": "packages.pb_core", "fields": [], "field_groups": []},
    )
    monkeypatch.setattr(plugins_console_api, "check_pallas_write_token", lambda *_a, **_kw: None)

    response = _build_client(monkeypatch).put(
        "/pallas/api/plugins/pb_core/config",
        json={"values": {"command_start": ["!"], "smtp_password": "never-echo-this"}},
    )

    assert response.status_code == 500
    assert response.json() == {
        "ok": False,
        "error": "部分配置已保存；其余配置状态未确认。请保留草稿并检查服务日志。",
        "detail": {
            "code": "PLUGIN_CONFIG_PARTIAL_SAVE",
            "save_state": "partial",
            "write_state": "partial",
            "saved_sections": ["command_start"],
            "failed_section": "mail",
            "message": "部分配置已保存；其余配置状态未确认。请保留草稿并检查服务日志。",
        },
    }
    assert "never-echo-this" not in response.text
    assert "sensitive" not in response.text


@pytest.mark.parametrize("error_kind", ["value_error", "validation_error"])
def test_pb_core_first_section_error_after_write_is_unknown_not_validation(error_kind: str, monkeypatch) -> None:
    from pydantic import BaseModel, ValidationError

    from pallas.console.webui import env_sections

    attempted_writes: list[str] = []

    def write_then_fail(section_id: str, _patch: dict[str, object]) -> dict[str, object]:
        attempted_writes.append(section_id)
        if error_kind == "validation_error":

            class InputModel(BaseModel):
                count: int

            try:
                InputModel(count="sensitive post-write value")
            except ValidationError:
                raise
        raise ValueError("sensitive post-write value")

    monkeypatch.setattr(env_sections, "apply_webui_env_section_patch", write_then_fail)
    monkeypatch.setattr(plugins_console_api, "check_pallas_write_token", lambda *_a, **_kw: None)

    response = _build_client(monkeypatch).put(
        "/pallas/api/plugins/pb_core/config",
        json={"values": {"smtp_password": "never-echo-this"}},
    )

    assert attempted_writes == ["mail"]
    assert response.status_code == 500
    assert response.json()["detail"] == {
        "code": "PLUGIN_CONFIG_PARTIAL_SAVE",
        "save_state": "unknown",
        "write_state": "unknown",
        "saved_sections": [],
        "failed_section": "mail",
        "message": "配置保存结果无法确认。请保留草稿并检查服务日志。",
    }
    assert "sensitive post-write value" not in response.text
    assert "never-echo-this" not in response.text


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("command_start", "private-prewrite-sentinel"),
        ("claim_ttl_sec", "private-prewrite-sentinel"),
        ("community_enabled", "private-prewrite-sentinel"),
    ],
)
def test_pb_core_validation_error_before_write_remains_safe_400(field: str, value: str, monkeypatch) -> None:
    from pallas.console.webui import control_plane_section, corpus_federation_section, env_sections

    for module in (control_plane_section, corpus_federation_section, env_sections):
        monkeypatch.setattr(
            module,
            "upsert_repo_settings_items",
            lambda *_args: pytest.fail("invalid input must fail before persistence"),
        )
    monkeypatch.setattr(plugins_console_api, "check_pallas_write_token", lambda *_a, **_kw: None)

    response = _build_client(monkeypatch).put(
        "/pallas/api/plugins/pb_core/config",
        json={"values": {field: value}},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "配置输入无效，请检查字段格式。"
    assert value not in response.text
    assert "PLUGIN_CONFIG_PARTIAL_SAVE" not in response.text


@pytest.mark.parametrize("malformation", ["runtime_status", "field_row"])
def test_pb_core_malformed_section_payload_reports_safe_written_state(malformation: str, monkeypatch) -> None:
    from collections import UserDict

    from pallas.console.webui import env_sections

    class MalformedApplication(UserDict):
        def get(self, key, default=None):
            if key == "runtime_status":
                raise RuntimeError("private-payload-sentinel")

    class MalformedField(UserDict):
        def __getitem__(self, key):
            if key == "name":
                raise RuntimeError("private-payload-sentinel")

    writes: list[str] = []

    def write_then_return_malformed(section_id: str, _patch: dict[str, object]) -> dict[str, object]:
        writes.append(section_id)
        if malformation == "runtime_status":
            return {"application": MalformedApplication({"runtime_status": "unknown"}), "fields": []}
        return {"application": {"runtime_status": "unknown"}, "fields": [MalformedField()]}

    monkeypatch.setattr(env_sections, "apply_webui_env_section_patch", write_then_return_malformed)
    monkeypatch.setattr(plugins_console_api, "check_pallas_write_token", lambda *_a, **_kw: None)

    response = _build_client(monkeypatch).put(
        "/pallas/api/plugins/pb_core/config",
        json={"values": {"smtp_password": "private-payload-sentinel"}},
    )

    assert writes == ["mail"]
    assert response.status_code == 500
    assert response.json()["detail"] == {
        "code": "PLUGIN_CONFIG_PARTIAL_SAVE",
        "save_state": "unknown",
        "write_state": "written",
        "saved_sections": ["mail"],
        "failed_section": "mail",
        "message": "配置已写入，但响应构造失败，运行状态未知。请刷新配置核对。",
    }
    assert "private-payload-sentinel" not in response.text


def test_plugin_response_construction_failure_returns_safe_written_state(monkeypatch) -> None:
    from pydantic import BaseModel

    from pallas.console.webui import plugin_api

    class Config(BaseModel):
        api_token: str = ""

    writes: list[dict[str, str]] = []
    monkeypatch.setattr(plugin_api, "plugin_config_model_by_name", lambda _name: (None, "sample_plugin", Config))
    monkeypatch.setattr(plugin_api, "read_current_plugin_config", lambda _module, _cls: Config())
    monkeypatch.setattr(plugin_api, "upsert_repo_settings_items", lambda items: writes.append(dict(items)))
    monkeypatch.setattr(plugin_api, "reload_plugin_config", lambda _module: True)
    monkeypatch.setattr(
        "pallas.core.plugin_reload.metadata_index.reload_metadata_after_plugin_config_save",
        lambda _name: None,
    )
    monkeypatch.setattr(
        plugin_api,
        "plugin_config_payload",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("sensitive response token")),
    )
    monkeypatch.setattr(plugins_console_api, "check_pallas_write_token", lambda *_a, **_kw: None)

    response = _build_client(monkeypatch).put(
        "/pallas/api/plugins/sample_plugin/config",
        json={"values": {"api_token": "never-echo-this"}},
    )

    assert writes == [{"API_TOKEN": "never-echo-this"}]
    assert response.status_code == 500
    assert response.json()["detail"] == {
        "code": "PLUGIN_CONFIG_PARTIAL_SAVE",
        "save_state": "unknown",
        "write_state": "written",
        "saved_sections": ["plugin_config"],
        "failed_section": "unknown",
        "message": "配置已写入，但响应构造失败，运行状态未知。请刷新配置核对。",
    }
    assert "never-echo-this" not in response.text
    assert "sensitive response token" not in response.text


@pytest.mark.parametrize("method", ["get", "put"])
def test_pb_core_raw_config_is_explicitly_unsupported_and_safe(method: str, monkeypatch) -> None:
    from pallas.console.webui import plugin_api

    message = "pb_core 暂不支持 Raw TOML 配置，请使用表单配置。"
    monkeypatch.setattr(plugins_console_api, "check_pallas_write_token", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        plugin_api,
        "plugin_config_raw_toml",
        lambda *_args: pytest.fail("unsupported Raw GET must not build a TOML response"),
    )
    monkeypatch.setattr(
        plugin_api,
        "apply_plugin_config_raw_toml",
        lambda *_args: pytest.fail("unsupported Raw PUT must not invoke config saving"),
    )

    client = _build_client(monkeypatch)
    if method == "get":
        response = client.get("/pallas/api/plugins/pb_core/config/raw")
    else:
        response = client.put(
            "/pallas/api/plugins/pb_core/config/raw",
            json={"toml": '[env]\nSMTP_PASSWORD = "never-echo-this"\n'},
        )

    assert response.status_code == 501
    assert response.json() == {
        "ok": False,
        "error": message,
        "detail": {
            "code": "PLUGIN_CONFIG_RAW_UNSUPPORTED",
            "message": message,
        },
    }
    assert "never-echo-this" not in response.text
    assert "SMTP_PASSWORD" not in response.text

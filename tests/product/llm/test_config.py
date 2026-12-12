from __future__ import annotations

import json
import multiprocessing
from typing import TYPE_CHECKING

from pallas.product.llm import config as mod

if TYPE_CHECKING:
    import pytest


def _disable_snapshot_setting_in_child(webui_path: str) -> None:
    from pathlib import Path

    path = Path(webui_path)
    path.write_text(json.dumps({"env": {"LLM_RUNTIME_SNAPSHOT_ENABLED": "false"}}), encoding="utf-8")


def test_current_turn_decision_model_default_is_disabled() -> None:
    assert mod.LlmConfig().llm_current_turn_decision_enabled is False


def test_current_turn_decision_env_default_is_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mod, "repo_env_raw_value", lambda _key: None)
    mod.clear_llm_config_cache()
    try:
        assert mod.get_llm_config().llm_current_turn_decision_enabled is False
    finally:
        mod.clear_llm_config_cache()


def test_clear_llm_config_cache_invalidates_feedback_embeddings_without_backfill(monkeypatch) -> None:
    from pallas.product.llm import feedback_embedding_cache

    calls: list[str] = []
    monkeypatch.setattr(
        feedback_embedding_cache,
        "invalidate_feedback_embedding_caches",
        lambda: calls.append("invalidate"),
    )
    monkeypatch.setattr(
        feedback_embedding_cache,
        "schedule_feedback_trigger_backfill",
        lambda: calls.append("schedule"),
    )

    mod.clear_llm_config_cache()

    assert calls == ["invalidate"]


def test_runtime_snapshot_env_default_is_disabled_and_can_be_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    values: dict[str, str] = {}
    monkeypatch.setattr(mod, "repo_env_raw_value", lambda key: values.get(key))
    mod.clear_llm_config_cache()
    try:
        assert mod.get_llm_config().llm_runtime_snapshot_enabled is False
        values["LLM_RUNTIME_SNAPSHOT_ENABLED"] = "true"
        mod.clear_llm_config_cache()
        assert mod.get_llm_config().llm_runtime_snapshot_enabled is True
    finally:
        mod.clear_llm_config_cache()


def test_runtime_snapshot_request_setting_observes_other_process_disable(tmp_path, monkeypatch) -> None:
    from pallas.core.foundation.config import repo_settings
    from pallas.product.llm.runtime_debug import append_request_snapshot

    webui = tmp_path / "webui.json"
    webui.write_text(json.dumps({"env": {"LLM_RUNTIME_SNAPSHOT_ENABLED": "true"}}), encoding="utf-8")
    monkeypatch.setattr(repo_settings, "repo_config_path", lambda: tmp_path / "missing.toml")
    monkeypatch.setattr(repo_settings, "repo_webui_settings_path", lambda: webui)
    monkeypatch.setattr(repo_settings, "repo_env_path", lambda: tmp_path / "missing.env")
    monkeypatch.setattr(repo_settings, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(repo_settings, "nonebot_repo_dotenv_environment", lambda: "prod")
    monkeypatch.delenv("LLM_RUNTIME_SNAPSHOT_ENABLED", raising=False)
    runtime_root = tmp_path / "runtime"
    monkeypatch.setattr("pallas.product.llm.runtime_debug.runtime_debug_dir", lambda: runtime_root)
    mod.clear_llm_config_cache()
    try:
        cached_config = mod.get_llm_config()
        assert cached_config.llm_runtime_snapshot_enabled is True
        assert append_request_snapshot(
            enabled=mod.runtime_snapshot_enabled_for_request(),
            request_id="before-disable",
            task="llm_chat",
            system_prompt="private prompt",
            messages=[{"role": "user", "content": "private message"}],
            metadata={},
        )
        snapshot_path = next(runtime_root.glob("request_snapshots-*.jsonl"))
        old_record = snapshot_path.read_text(encoding="utf-8")

        context = multiprocessing.get_context("spawn")
        process = context.Process(target=_disable_snapshot_setting_in_child, args=(str(webui),))
        process.start()
        process.join(timeout=10)
        assert process.exitcode == 0

        assert cached_config.llm_runtime_snapshot_enabled is True
        assert mod.runtime_snapshot_enabled_for_request() is False
        assert (
            append_request_snapshot(
                enabled=mod.runtime_snapshot_enabled_for_request(),
                request_id="after-disable",
                task="llm_chat",
                system_prompt="new private prompt",
                messages=[{"role": "user", "content": "new private message"}],
                metadata={},
            )
            is None
        )
        assert snapshot_path.read_text(encoding="utf-8") == old_record
    finally:
        mod.clear_llm_config_cache()


def test_runtime_snapshot_request_setting_fails_closed_on_read_error(monkeypatch) -> None:
    def fail_read(_key: str) -> str | None:
        raise OSError("settings unavailable")

    monkeypatch.setattr(mod, "repo_env_raw_value_fresh", fail_read)
    assert mod.runtime_snapshot_enabled_for_request() is False


def test_runtime_snapshot_stops_using_a_warmed_opt_in_after_its_source_disappears(tmp_path, monkeypatch) -> None:
    from pallas.core.foundation.config import repo_settings

    webui = tmp_path / "webui.json"
    webui.write_text(json.dumps({"env": {"LLM_RUNTIME_SNAPSHOT_ENABLED": "true"}}), encoding="utf-8")
    monkeypatch.setattr(repo_settings, "repo_config_path", lambda: tmp_path / "pallas.toml")
    monkeypatch.setattr(repo_settings, "repo_webui_settings_path", lambda: webui)
    monkeypatch.setattr(repo_settings, "repo_env_path", lambda: tmp_path / ".env")
    monkeypatch.setattr(repo_settings, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(repo_settings, "nonebot_repo_dotenv_environment", lambda: "prod")
    monkeypatch.delenv("LLM_RUNTIME_SNAPSHOT_ENABLED", raising=False)
    monkeypatch.delenv("COMMAND_START", raising=False)
    monkeypatch.delenv("RENDER_BACKEND", raising=False)
    repo_settings.clear_merged_repo_settings_cache()
    mod.clear_llm_config_cache()
    try:
        cached_config = mod.get_llm_config()
        assert cached_config.llm_runtime_snapshot_enabled is True
        repo_settings.apply_repo_settings_to_environ()
        assert repo_settings.os.environ["LLM_RUNTIME_SNAPSHOT_ENABLED"] == "true"

        observed = {}
        webui.unlink()
        observed["deleted_file"] = mod.runtime_snapshot_enabled_for_request()
        webui.write_text("{}", encoding="utf-8")
        observed["empty_object"] = mod.runtime_snapshot_enabled_for_request()
        webui.write_text(json.dumps({"env": {}}), encoding="utf-8")
        observed["removed_opt_in"] = mod.runtime_snapshot_enabled_for_request()
        (tmp_path / "pallas.toml").write_text(
            '[env]\nLLM_RUNTIME_SNAPSHOT_ENABLED = "true"\n',
            encoding="utf-8",
        )
        webui.write_text(json.dumps({"env": []}), encoding="utf-8")
        observed["wrong_env_shape"] = mod.runtime_snapshot_enabled_for_request()
        webui.write_text(json.dumps({"env": {}}), encoding="utf-8")
        (tmp_path / "pallas.toml").write_text("env = []\n", encoding="utf-8")
        observed["wrong_toml_env_shape"] = mod.runtime_snapshot_enabled_for_request()
        (tmp_path / "pallas.toml").write_text(
            '[env]\nLLM_RUNTIME_SNAPSHOT_ENABLED = "true"\n',
            encoding="utf-8",
        )
        webui.write_text("{", encoding="utf-8")
        observed["malformed_json"] = mod.runtime_snapshot_enabled_for_request()
        webui.write_text(json.dumps({"env": {}}), encoding="utf-8")

        original_open = repo_settings.os.open

        def deny_webui_read(path, *args, **kwargs):
            if str(path) == str(webui):
                raise PermissionError("settings read denied")
            return original_open(path, *args, **kwargs)

        monkeypatch.setattr(repo_settings.os, "open", deny_webui_read)
        observed["read_error"] = mod.runtime_snapshot_enabled_for_request()

        assert observed == {
            "deleted_file": False,
            "empty_object": False,
            "removed_opt_in": False,
            "wrong_env_shape": False,
            "wrong_toml_env_shape": False,
            "malformed_json": False,
            "read_error": False,
        }
    finally:
        mod.clear_llm_config_cache()
        repo_settings.clear_merged_repo_settings_cache()


def test_runtime_snapshot_uses_disk_precedence_and_accepts_pallas_toml_opt_in(tmp_path, monkeypatch) -> None:
    from pallas.core.foundation.config import repo_settings

    config = tmp_path / "pallas.toml"
    webui = tmp_path / "webui.json"
    config.write_text('[env]\nLLM_RUNTIME_SNAPSHOT_ENABLED = "true"\n', encoding="utf-8")
    webui.write_text(json.dumps({"env": {"LLM_RUNTIME_SNAPSHOT_ENABLED": "false"}}), encoding="utf-8")
    monkeypatch.setattr(repo_settings, "repo_config_path", lambda: config)
    monkeypatch.setattr(repo_settings, "repo_webui_settings_path", lambda: webui)
    monkeypatch.setattr(repo_settings, "repo_env_path", lambda: tmp_path / ".env")
    monkeypatch.setattr(repo_settings, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(repo_settings, "nonebot_repo_dotenv_environment", lambda: "prod")
    monkeypatch.delenv("LLM_RUNTIME_SNAPSHOT_ENABLED", raising=False)

    assert mod.runtime_snapshot_enabled_for_request() is False

    webui.unlink()
    assert mod.runtime_snapshot_enabled_for_request() is True


def test_runtime_snapshot_does_not_treat_inherited_environment_as_fresh_opt_in(tmp_path, monkeypatch) -> None:
    from pallas.core.foundation.config import repo_settings

    monkeypatch.setattr(repo_settings, "repo_config_path", lambda: tmp_path / "missing.toml")
    monkeypatch.setattr(repo_settings, "repo_webui_settings_path", lambda: tmp_path / "missing.json")
    monkeypatch.setattr(repo_settings, "repo_env_path", lambda: tmp_path / "missing.env")
    monkeypatch.setattr(repo_settings, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(repo_settings, "nonebot_repo_dotenv_environment", lambda: "prod")
    monkeypatch.setenv("LLM_RUNTIME_SNAPSHOT_ENABLED", "true")

    assert mod.runtime_snapshot_enabled_for_request() is False


def test_runtime_snapshot_accepts_legacy_dotenv_opt_in(tmp_path, monkeypatch) -> None:
    from pallas.core.foundation.config import repo_settings

    dotenv = tmp_path / ".env"
    dotenv.write_text("LLM_RUNTIME_SNAPSHOT_ENABLED=true\n", encoding="utf-8")
    monkeypatch.setattr(repo_settings, "repo_config_path", lambda: tmp_path / "missing.toml")
    monkeypatch.setattr(repo_settings, "repo_webui_settings_path", lambda: tmp_path / "missing.json")
    monkeypatch.setattr(repo_settings, "repo_env_path", lambda: dotenv)
    monkeypatch.setattr(repo_settings, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(repo_settings, "nonebot_repo_dotenv_environment", lambda: "prod")
    monkeypatch.delenv("LLM_RUNTIME_SNAPSHOT_ENABLED", raising=False)

    assert mod.runtime_snapshot_enabled_for_request() is True

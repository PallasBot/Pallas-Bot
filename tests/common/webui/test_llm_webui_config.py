from __future__ import annotations

from pallas.product.llm.config import LlmConfig
from pallas.product.llm.webui_config import LlmWebuiConfig, get_llm_webui_config


def test_llm_webui_config_hides_retired_repeater_assist() -> None:
    retired = {
        "llm_repeater_mode",
        "llm_repeater_group_cooldown_sec",
        "llm_repeater_strong_cooldown_sec",
        "llm_repeater_strong_attempt_rate",
        "llm_repeater_max_inflight",
        "llm_repeater_global_rpm",
        "llm_output_filter_polish_lite_hard_phrases",
        "llm_output_filter_polish_lite_soft_phrases",
    }
    assert retired.isdisjoint(LlmWebuiConfig.model_fields)


def test_llm_webui_config_defaults_current_turn_model_decision_off() -> None:
    config = LlmWebuiConfig()
    assert config.llm_current_turn_decision_enabled is False


def test_dead_reply_split_randomize_fields_are_removed() -> None:
    for key in (
        "llm_reply_split_randomize_enabled",
        "llm_reply_split_randomize_keep_rate",
    ):
        assert key not in LlmWebuiConfig.model_fields
        assert not hasattr(LlmConfig(), key)


def test_runtime_snapshot_opt_in_defaults_off_and_reads_llm_config(monkeypatch) -> None:
    assert LlmConfig().llm_runtime_snapshot_enabled is False
    assert LlmWebuiConfig().llm_runtime_snapshot_enabled is False
    monkeypatch.setattr(
        "pallas.product.llm.webui_config.get_llm_config",
        lambda: LlmConfig(llm_runtime_snapshot_enabled=True),
    )

    assert get_llm_webui_config().llm_runtime_snapshot_enabled is True


def test_get_llm_webui_config_keeps_saved_persona_output_firewall(monkeypatch) -> None:
    saved_policy = {
        "version": 1,
        "enabled": True,
        "severity": "soft",
        "strategy": "fallback",
        "max_retries": 0,
    }
    monkeypatch.setattr(
        "pallas.product.llm.webui_config.get_llm_config",
        lambda: LlmConfig(llm_persona_output_firewall=saved_policy),
    )

    assert get_llm_webui_config().llm_persona_output_firewall == saved_policy


def test_get_llm_webui_config_reads_deepseek_search_api_key(monkeypatch) -> None:
    monkeypatch.setattr(
        "pallas.core.foundation.config.repo_settings.repo_env_raw_value",
        lambda key: "ds-test" if key == "DEEPSEEK_SEARCH_API_KEY" else None,
    )

    assert get_llm_webui_config().deepseek_search_api_key == "ds-test"


def test_get_llm_webui_config_reads_web_search_primary_and_fallback(monkeypatch) -> None:
    values = {
        "WEB_SEARCH_PROVIDER": "deepseek",
        "WEB_SEARCH_STRATEGY": "primary_only",
        "WEB_SEARCH_FALLBACK_ORDER": '["keenable", "tavily"]',
    }
    monkeypatch.setattr(
        "pallas.core.foundation.config.repo_settings.repo_env_raw_value",
        lambda key: values.get(key),
    )

    config = get_llm_webui_config()

    assert config.web_search_provider == "deepseek"
    assert config.web_search_strategy == "primary_only"
    assert config.web_search_fallback_order == ["keenable", "tavily"]

"""WebUI 通用配置各段注册与读写。"""

from __future__ import annotations

import importlib
from dataclasses import dataclass
from functools import lru_cache, partial
from typing import TYPE_CHECKING, Any

from nonebot.log import logger
from pydantic import BaseModel, ValidationError
from pydantic_core import PydanticUndefined

from pallas.core.foundation.config.repo_settings import (
    env_value_to_str,
    repo_env_setting_sources_upper,
    upsert_repo_settings_items,
)
from pallas.core.foundation.paths import PACKAGE_ROOT

if TYPE_CHECKING:
    from collections.abc import Callable


@lru_cache(maxsize=1)
def _message_scrub_models() -> tuple[type[BaseModel], Any]:
    mod = importlib.import_module("pallas.product.message_scrub.config")
    return mod.MessageScrubConfig, mod.get_message_scrub_config


def _field_kind_from_annotation(ann: Any) -> str:
    from .field_meta import field_kind_from_annotation as kind_from_ann

    return kind_from_ann(ann)


def _jsonable_value(v: Any) -> Any:
    if v is PydanticUndefined:
        return None
    if isinstance(v, BaseModel):
        return v.model_dump(mode="python")
    if isinstance(v, dict):
        return {str(k): _jsonable_value(val) for k, val in v.items()}
    if isinstance(v, list):
        return [_jsonable_value(x) for x in v]
    if isinstance(v, (set, tuple)):
        return [_jsonable_value(x) for x in v]
    return v


@dataclass(frozen=True)
class WebuiEnvSection:
    id: str
    title: str
    module_label: str
    model_cls: type[BaseModel]
    read_current: Any
    field_to_env: dict[str, str]
    skip_fields: frozenset[str]


class WebuiConfigInputError(ValueError):
    """配置段在持久化前拒绝了用户输入。"""

    def __init__(self) -> None:
        super().__init__("配置输入无效，请检查字段格式。")


def _message_scrub_section() -> WebuiEnvSection:
    msg_cfg_cls, get_msg_cfg = _message_scrub_models()
    field_to_env = {
        "inbound_filter_substrings": "PALLAS_INBOUND_FILTER_SUBSTRINGS",
        "scrub_history_retain": "PALLAS_SCRUB_HISTORY_RETAIN",
        "scrub_history_mark": "PALLAS_SCRUB_HISTORY_MARK",
        "scrub_history_ai": "PALLAS_SCRUB_HISTORY_AI",
        "scrub_history_memory": "PALLAS_SCRUB_HISTORY_MEMORY",
        "scrub_history_summary": "PALLAS_SCRUB_HISTORY_SUMMARY",
        "scrub_lexicon_path": "PALLAS_SCRUB_LEXICON_PATH",
        "scrub_lexicon_extra": "PALLAS_SCRUB_LEXICON_EXTRA",
        "scrub_review_providers": "PALLAS_SCRUB_REVIEW_PROVIDERS",
        "scrub_api_url": "PALLAS_SCRUB_API_URL",
        "inbound_filter_api_url": "PALLAS_INBOUND_FILTER_API_URL",
        "inbound_filter_api_key": "PALLAS_INBOUND_FILTER_API_KEY",
        "inbound_filter_api_timeout_sec": "PALLAS_INBOUND_FILTER_API_TIMEOUT_SEC",
        "inbound_filter_api_fail_open": "PALLAS_INBOUND_FILTER_API_FAIL_OPEN",
        "scrub_baidu_api_key": "PALLAS_SCRUB_BAIDU_API_KEY",
        "scrub_baidu_secret_key": "PALLAS_SCRUB_BAIDU_SECRET_KEY",
        "scrub_baidu_censor_url": "PALLAS_SCRUB_BAIDU_CENSOR_URL",
        "scrub_baidu_strategy_id": "PALLAS_SCRUB_BAIDU_STRATEGY_ID",
        "scrub_baidu_block_suspected": "PALLAS_SCRUB_BAIDU_BLOCK_SUSPECTED",
    }
    return WebuiEnvSection(
        id="message_scrub",
        title="消息审查",
        module_label="pallas.product.message_scrub",
        model_cls=msg_cfg_cls,
        read_current=get_msg_cfg,
        field_to_env=field_to_env,
        skip_fields=frozenset({"scrub_review_providers_key_present"}),
    )


def clear_webui_env_sections_cache() -> None:
    """供测试或热重载场景清空段注册缓存。"""
    global _sections_cache
    _sections_cache = None


def field_to_env_uppercase_keys(model_cls: type[BaseModel]) -> dict[str, str]:
    """与插件配置 PUT 一致：环境变量键为字段名的全大写形式。"""
    return {name: name.upper() for name in model_cls.model_fields}


def _control_plane_section() -> WebuiEnvSection:
    from pallas.product.control_plane.webui_config import ControlPlaneWebuiConfig, get_control_plane_webui_config

    return WebuiEnvSection(
        id="control_plane",
        title="多机协同",
        module_label="pallas.product.control_plane",
        model_cls=ControlPlaneWebuiConfig,
        read_current=get_control_plane_webui_config,
        field_to_env={
            "enabled": "PALLAS_CONTROL_PLANE_ENABLED",
            "bootstrap_url": "PALLAS_CONTROL_PLANE_BOOTSTRAP_URL",
            "instance_secret": "PALLAS_INSTANCE_SECRET",
            "federate_id": "PALLAS_FEDERATE_ID",
            "federate_ingress_enabled": "PALLAS_FEDERATE_INGRESS_ENABLED",
            "prefer_local_owner": "PALLAS_FEDERATE_PREFER_LOCAL_OWNER",
            "federate_redis_prefix": "PALLAS_FEDERATE_REDIS_PREFIX",
            "coord_redis_url": "PALLAS_FEDERATE_COORD_REDIS_URL",
        },
        skip_fields=frozenset(),
    )


def _ingress_fanout_section() -> WebuiEnvSection:
    from pallas.core.platform.ingress.config import IngressFanoutConfig, get_ingress_fanout_config

    return WebuiEnvSection(
        id="ingress_fanout",
        title="全员同响命令",
        module_label="pallas.core.platform.ingress",
        model_cls=IngressFanoutConfig,
        read_current=get_ingress_fanout_config,
        field_to_env={"greeting_fanout_texts": "PALLAS_INGRESS_FANOUT_GREETING"},
        skip_fields=frozenset(),
    )


_INGRESS_DISPATCH_SKIP = frozenset({
    "matcher_dispatch_overload_threshold",
    "route_index_strict",
    "conversation_scheduler_enabled",
    "conversation_scheduler_concurrency",
    "conversation_scheduler_adaptive_max",
    "conversation_scheduler_adaptive_interval_sec",
    "conversation_scheduler_max_pending",
    "conversation_scheduler_per_key_pending",
    "conversation_scheduler_startup_concurrency",
    "conversation_scheduler_llm_reserved",
    "cold_start_window_sec",
    "stale_message_sec",
    "passive_repeater_concurrency",
    "passive_llm_concurrency",
    "lane_acquire_timeout_sec",
    "lane_wait_overload_ms",
    "lane_busy_reply",
    "lane_command",
    "lane_chat",
    "lane_storage",
    "lane_remote",
    "send_queue_workers",
    "send_queue_max_depth",
    "send_queue_min_interval_ms",
    "send_queue_enqueue_timeout_sec",
})


def _ingress_dispatch_section() -> WebuiEnvSection:
    from pallas.core.platform.ingress.dispatch_runtime_config import (
        IngressDispatchRuntimeConfig,
        get_ingress_dispatch_runtime_config,
    )

    return WebuiEnvSection(
        id="ingress_dispatch",
        title="消息处理与发送",
        module_label="pallas.core.platform.ingress",
        model_cls=IngressDispatchRuntimeConfig,
        read_current=get_ingress_dispatch_runtime_config,
        field_to_env={
            "matcher_dispatch_enabled": "PALLAS_MATCHER_DISPATCH_ENABLED",
            "matcher_dispatch_overload_threshold": "PALLAS_MATCHER_DISPATCH_OVERLOAD_THRESHOLD",
            "chat_drop_on_overload": "PALLAS_INGRESS_CHAT_DROP_ON_OVERLOAD",
            "route_index_enabled": "PALLAS_ROUTE_INDEX_ENABLED",
            "route_index_strict": "PALLAS_ROUTE_INDEX_STRICT",
            "dispatch_lanes_enabled": "PALLAS_DISPATCH_LANES_ENABLED",
            "conversation_scheduler_enabled": "PALLAS_CONVERSATION_SCHEDULER_ENABLED",
            "conversation_scheduler_concurrency": "PALLAS_CONVERSATION_SCHEDULER_CONCURRENCY",
            "conversation_scheduler_adaptive_max": "PALLAS_CONVERSATION_SCHEDULER_ADAPTIVE_MAX",
            "conversation_scheduler_adaptive_interval_sec": "PALLAS_CONVERSATION_SCHEDULER_ADAPTIVE_INTERVAL_SEC",
            "conversation_scheduler_max_pending": "PALLAS_CONVERSATION_SCHEDULER_MAX_PENDING",
            "conversation_scheduler_per_key_pending": "PALLAS_CONVERSATION_SCHEDULER_PER_KEY_PENDING",
            "passive_repeater_concurrency": "PALLAS_INGRESS_PASSIVE_REPEATER_CONCURRENCY",
            "passive_llm_concurrency": "PALLAS_INGRESS_PASSIVE_LLM_CONCURRENCY",
            "lane_acquire_timeout_sec": "PALLAS_LANE_ACQUIRE_TIMEOUT_SEC",
            "lane_wait_overload_ms": "PALLAS_LANE_WAIT_OVERLOAD_MS",
            "lane_busy_reply": "PALLAS_LANE_BUSY_REPLY",
            "lane_command": "PALLAS_LANE_COMMAND",
            "lane_chat": "PALLAS_LANE_CHAT",
            "lane_chat_adaptive_max": "PALLAS_LANE_CHAT_ADAPTIVE_MAX",
            "lane_storage": "PALLAS_LANE_STORAGE",
            "lane_remote": "PALLAS_LANE_REMOTE",
            "send_queue_enabled": "PALLAS_SEND_QUEUE_ENABLED",
            "send_queue_workers": "PALLAS_SEND_QUEUE_WORKERS",
            "send_queue_max_depth": "PALLAS_SEND_QUEUE_MAX_DEPTH",
            "send_queue_min_interval_ms": "PALLAS_SEND_QUEUE_MIN_INTERVAL_MS",
            "send_queue_enqueue_timeout_sec": "PALLAS_SEND_QUEUE_ENQUEUE_TIMEOUT_SEC",
            "gate_queue_warn_ms": "PALLAS_GATE_QUEUE_WARN_MS",
        },
        skip_fields=_INGRESS_DISPATCH_SKIP,
    )


def _mail_section() -> WebuiEnvSection:
    from pallas.core.shared.utils.mail import SmtpConfig, get_smtp_config

    return WebuiEnvSection(
        id="mail",
        title="邮件发送（SMTP）",
        module_label="pallas.core.shared.utils.mail",
        model_cls=SmtpConfig,
        read_current=get_smtp_config,
        field_to_env={
            "smtp_user": "PALLAS_SMTP_USER",
            "smtp_password": "PALLAS_SMTP_PASSWORD",
            "smtp_server": "PALLAS_SMTP_SERVER",
            "smtp_port": "PALLAS_SMTP_PORT",
            "smtp_notice_email": "PALLAS_SMTP_NOTICE_EMAIL",
        },
        skip_fields=frozenset(),
    )


def _command_start_section() -> WebuiEnvSection:
    from pallas.core.foundation.command_start_config import (
        CommandStartConfig,
        get_command_start_config,
    )

    return WebuiEnvSection(
        id="command_start",
        title="命令前缀",
        module_label="pallas.core.foundation.command_start_config",
        model_cls=CommandStartConfig,
        read_current=get_command_start_config,
        field_to_env={"command_start": "COMMAND_START"},
        skip_fields=frozenset(),
    )


def _log_level_section() -> WebuiEnvSection:
    from pallas.core.foundation.log_level_config import (
        LogLevelConfig,
        get_log_level_config,
    )

    return WebuiEnvSection(
        id="log_level",
        title="日志级别",
        module_label="pallas.core.foundation.log_level_config",
        model_cls=LogLevelConfig,
        read_current=get_log_level_config,
        field_to_env={"log_level": "LOG_LEVEL"},
        skip_fields=frozenset(),
    )


def _llm_section() -> WebuiEnvSection:
    # LLM 段字段与读写逻辑归 `pallas.product.llm.webui_config` 所有。
    from pallas.product.llm.search_providers import PROVIDERS
    from pallas.product.llm.webui_config import LlmWebuiConfig, get_llm_webui_config

    return WebuiEnvSection(
        id="llm",
        title="智能对话与媒体服务",
        module_label="pallas.product.llm",
        model_cls=LlmWebuiConfig,
        read_current=get_llm_webui_config,
        field_to_env={
            "ai_server_host": "AI_SERVER_HOST",
            "ai_server_port": "AI_SERVER_PORT",
            "llm_chat_enabled": "LLM_CHAT_ENABLED",
            "llm_runtime_snapshot_enabled": "LLM_RUNTIME_SNAPSHOT_ENABLED",
            "chat_enable": "CHAT_ENABLE",
            "chat_tts_enable": "CHAT_TTS_ENABLE",
            "drunk_tts_min_drunkenness": "DRUNK_TTS_MIN_DRUNKENNESS",
            "drunk_tts_min_chars": "DRUNK_TTS_MIN_CHARS",
            "llm_governance_enabled": "LLM_GOVERNANCE_ENABLED",
            "llm_session_enabled": "LLM_SESSION_ENABLED",
            "llm_session_user_window": "LLM_SESSION_USER_WINDOW",
            "llm_session_user_storage_window": "LLM_SESSION_USER_STORAGE_WINDOW",
            "llm_session_group_window": "LLM_SESSION_GROUP_WINDOW",
            "llm_session_group_ambient_enabled": "LLM_SESSION_GROUP_AMBIENT_ENABLED",
            "llm_session_user_ttl_sec": "LLM_SESSION_USER_TTL_SEC",
            "llm_session_private_ttl_sec": "LLM_SESSION_PRIVATE_TTL_SEC",
            "llm_session_max_content_len": "LLM_SESSION_MAX_CONTENT_LEN",
            "llm_session_strip_vision_enabled": "LLM_SESSION_STRIP_VISION_ENABLED",
            "llm_session_summary_enabled": "LLM_SESSION_SUMMARY_ENABLED",
            "llm_session_summary_threshold": "LLM_SESSION_SUMMARY_THRESHOLD",
            "llm_session_summary_keep_messages": "LLM_SESSION_SUMMARY_KEEP_MESSAGES",
            "llm_session_summary_cooldown_sec": "LLM_SESSION_SUMMARY_COOLDOWN_SEC",
            "llm_session_summary_daily_budget": "LLM_SESSION_SUMMARY_DAILY_BUDGET",
            "llm_speak_perception_enabled": "LLM_SPEAK_PERCEPTION_ENABLED",
            "llm_speak_mention_enabled": "LLM_SPEAK_MENTION_ENABLED",
            "llm_speak_ambient_enabled": "LLM_SPEAK_AMBIENT_ENABLED",
            "llm_ambient_turn_window": "PALLAS_LLM_AMBIENT_TURN_WINDOW",
            "llm_ambient_turn_idle_sec": "PALLAS_LLM_AMBIENT_TURN_IDLE_SEC",
            "llm_account_choices_enabled": "LLM_ACCOUNT_CHOICES_ENABLED",
            "llm_plan_checkin_enabled": "LLM_PLAN_CHECKIN_ENABLED",
            "llm_observation_frequency": "LLM_SPEAK_AMBIENT_RATE",
            "llm_speak_ambient_cooldown_sec": "LLM_SPEAK_AMBIENT_COOLDOWN_SEC",
            "llm_speak_ambient_budget_limit": "LLM_SPEAK_AMBIENT_BUDGET_LIMIT",
            "llm_speak_ambient_budget_window_sec": "LLM_SPEAK_AMBIENT_BUDGET_WINDOW_SEC",
            "llm_speak_min_alias_len": "LLM_SPEAK_MIN_ALIAS_LEN",
            "llm_speak_followup_enabled": "LLM_SPEAK_FOLLOWUP_ENABLED",
            "llm_speak_followup_window_sec": "LLM_SPEAK_FOLLOWUP_WINDOW_SEC",
            "llm_speak_followup_max_total_sec": "LLM_SPEAK_FOLLOWUP_MAX_TOTAL_SEC",
            "llm_chat_char_budget": "LLM_CHAT_CHAR_BUDGET",
            "llm_agent_followup_daily_limit": "LLM_AGENT_FOLLOWUP_DAILY_LIMIT",
            "llm_chat_daily_calls_limit": "LLM_CHAT_DAILY_CALLS_LIMIT",
            "llm_chat_daily_tokens_limit": "LLM_CHAT_DAILY_TOKENS_LIMIT",
            "llm_tools_enabled": "LLM_TOOLS_ENABLED",
            "llm_tools_selective": "LLM_TOOLS_SELECTIVE",
            "llm_tools_soft_recall_enabled": "LLM_TOOLS_SOFT_RECALL_ENABLED",
            "llm_tools_soft_recall_min_score": "LLM_TOOLS_SOFT_RECALL_MIN_SCORE",
            "llm_tools_soft_recall_max_candidates": "LLM_TOOLS_SOFT_RECALL_MAX_CANDIDATES",
            "llm_tools_max_rounds": "LLM_TOOLS_MAX_ROUNDS",
            "llm_chat_turn_timeout_sec": "LLM_CHAT_TURN_TIMEOUT_SEC",
            "llm_chat_turn_max_http_attempts": "LLM_CHAT_TURN_MAX_HTTP_ATTEMPTS",
            "llm_tools_blacklist": "LLM_TOOLS_BLACKLIST",
            "llm_tools_desc_max_len": "LLM_TOOLS_DESC_MAX_LEN",
            "llm_tools_history_daily_budget": "LLM_TOOLS_HISTORY_DAILY_BUDGET",
            "mcp_servers": "LLM_MCP_SERVERS",
            "llm_mcp_http_allowlist": "LLM_MCP_HTTP_ALLOWLIST",
            "web_search_provider": "WEB_SEARCH_PROVIDER",
            "web_search_strategy": "WEB_SEARCH_STRATEGY",
            "web_search_fallback_order": "WEB_SEARCH_FALLBACK_ORDER",
            **{name: name.upper() for service in PROVIDERS.values() for name in service.fields},
            "llm_chat_max_concurrency": "LLM_CHAT_MAX_CONCURRENCY",
            "llm_chat_queue_enabled": "LLM_CHAT_QUEUE_ENABLED",
            "llm_chat_queue_max": "LLM_CHAT_QUEUE_MAX",
            "llm_chat_queue_wait_sec": "LLM_CHAT_QUEUE_WAIT_SEC",
            "conversation_feature_level": "CONVERSATION_FEATURE_LEVEL",
            "llm_reply_gate_enabled": "LLM_REPLY_GATE_ENABLED",
            "llm_shut_up_silence_enabled": "LLM_SHUT_UP_SILENCE_ENABLED",
            "llm_shut_up_silence_min_sec": "LLM_SHUT_UP_SILENCE_MIN_SEC",
            "llm_shut_up_silence_max_sec": "LLM_SHUT_UP_SILENCE_MAX_SEC",
            "llm_chat_queue_merge": "LLM_CHAT_QUEUE_MERGE",
            "llm_output_filter_enabled": "LLM_OUTPUT_FILTER_ENABLED",
            "llm_output_filter_chat_hard_phrases": "LLM_OUTPUT_FILTER_CHAT_HARD_PHRASES",
            "llm_output_filter_chat_soft_phrases": "LLM_OUTPUT_FILTER_CHAT_SOFT_PHRASES",
            "llm_persona_output_firewall": "LLM_PERSONA_OUTPUT_FIREWALL",
            "llm_reply_postprocess_enabled": "LLM_REPLY_POSTPROCESS_ENABLED",
            "llm_reply_trim_terminal_period_enabled": "LLM_REPLY_TRIM_TERMINAL_PERIOD_ENABLED",
            "llm_reply_trim_terminal_period_rate": "LLM_REPLY_TRIM_TERMINAL_PERIOD_RATE",
            "llm_reply_typo_enabled": "LLM_REPLY_TYPO_ENABLED",
            "llm_reply_typo_rate": "LLM_REPLY_TYPO_RATE",
            "llm_bubble_delay_base_sec": "LLM_BUBBLE_DELAY_BASE_SEC",
            "llm_bubble_delay_per_char": "LLM_BUBBLE_DELAY_PER_CHAR",
            "llm_bubble_delay_jitter": "LLM_BUBBLE_DELAY_JITTER",
            "llm_reply_quote_frequency": "LLM_REPLY_QUOTE_FREQUENCY",
            "llm_reply_quote_cooldown_sec": "LLM_REPLY_QUOTE_COOLDOWN_SEC",
            "llm_reply_quote_overlap_enabled": "LLM_REPLY_QUOTE_OVERLAP_ENABLED",
            "llm_reply_mention_enabled": "LLM_REPLY_MENTION_ENABLED",
            "llm_reply_mention_cooldown_sec": "LLM_REPLY_MENTION_COOLDOWN_SEC",
            "llm_reminder_mention_enabled": "LLM_REMINDER_MENTION_ENABLED",
            "llm_background_mention_enabled": "LLM_BACKGROUND_MENTION_ENABLED",
            "llm_followup_mention_enabled": "LLM_FOLLOWUP_MENTION_ENABLED",
            "llm_sticker_fit_enabled": "LLM_STICKER_FIT_ENABLED",
            "llm_chat_sticker_enabled": "LLM_CHAT_STICKER_ENABLED",
            "llm_chat_sticker_cooldown_sec": "LLM_CHAT_STICKER_COOLDOWN_SEC",
            "llm_chat_sticker_max_per_hour": "LLM_CHAT_STICKER_MAX_PER_HOUR",
            "llm_sticker_vision_enabled": "LLM_STICKER_VISION_ENABLED",
            "llm_sticker_vision_candidate_count": "LLM_STICKER_VISION_CANDIDATE_COUNT",
            "llm_sticker_vision_timeout_sec": "LLM_STICKER_VISION_TIMEOUT_SEC",
            "llm_sticker_vision_max_per_hour": "LLM_STICKER_VISION_MAX_PER_HOUR",
            "llm_sticker_label_backfill_enabled": "LLM_STICKER_LABEL_BACKFILL_ENABLED",
            "llm_sticker_label_backfill_daily_limit": "LLM_STICKER_LABEL_BACKFILL_DAILY_LIMIT",
            "llm_sticker_label_realtime_daily_limit": "LLM_STICKER_LABEL_REALTIME_DAILY_LIMIT",
            "llm_sticker_label_timeout_sec": "LLM_STICKER_LABEL_TIMEOUT_SEC",
            "llm_sticker_habit_enabled": "LLM_STICKER_HABIT_ENABLED",
            "llm_sticker_habit_min_count": "LLM_STICKER_HABIT_MIN_COUNT",
            "llm_sticker_habit_top_k": "LLM_STICKER_HABIT_TOP_K",
            "llm_sticker_habit_backfill_days": "LLM_STICKER_HABIT_BACKFILL_DAYS",
            "llm_sticker_library_enabled": "LLM_STICKER_LIBRARY_ENABLED",
            "llm_sticker_library_auto_collect": "LLM_STICKER_LIBRARY_AUTO_COLLECT",
            "llm_sticker_library_max_items": "LLM_STICKER_LIBRARY_MAX_ITEMS",
            "llm_reply_effect_eval_enabled": "LLM_REPLY_EFFECT_EVAL_ENABLED",
            "llm_memory_rag_enabled": "LLM_MEMORY_RAG_ENABLED",
            "llm_vector_retrieve": "LLM_VECTOR_RETRIEVE",
            "llm_embedding_model": "LLM_EMBEDDING_MODEL",
            "llm_embedding_provider": "LLM_EMBEDDING_PROVIDER",
            "llm_embedding_provider_id": "LLM_EMBEDDING_PROVIDER_ID",
            "llm_embedding_base_url": "LLM_EMBEDDING_BASE_URL",
            "llm_embedding_api_key": "LLM_EMBEDDING_API_KEY",
            "llm_memory_rag_top_k": "LLM_MEMORY_RAG_TOP_K",
            "llm_memory_max_per_group": "LLM_MEMORY_MAX_PER_GROUP",
            "llm_memory_content_max_len": "LLM_MEMORY_CONTENT_MAX_LEN",
            "llm_memory_auto_episode_enabled": "LLM_MEMORY_AUTO_EPISODE_ENABLED",
            "llm_memory_auto_episode_summary_enabled": "LLM_MEMORY_AUTO_EPISODE_SUMMARY_ENABLED",
            "llm_memory_auto_episode_cooldown_sec": "LLM_MEMORY_AUTO_EPISODE_COOLDOWN_SEC",
            "llm_memory_auto_episode_daily_budget": "LLM_MEMORY_AUTO_EPISODE_DAILY_BUDGET",
            "llm_memory_auto_ip_enabled": "LLM_MEMORY_AUTO_IP_ENABLED",
            "llm_memory_auto_ip_daily_budget": "LLM_MEMORY_AUTO_IP_DAILY_BUDGET",
            "llm_memory_auto_ip_cooldown_sec": "LLM_MEMORY_AUTO_IP_COOLDOWN_SEC",
            "llm_memory_auto_person_facts_enabled": "LLM_MEMORY_AUTO_PERSON_FACTS_ENABLED",
            "llm_memory_auto_person_facts_cooldown_sec": "LLM_MEMORY_AUTO_PERSON_FACTS_COOLDOWN_SEC",
            "llm_memory_auto_person_facts_daily_budget": "LLM_MEMORY_AUTO_PERSON_FACTS_DAILY_BUDGET",
            "llm_memory_graph_extract_enabled": "LLM_MEMORY_GRAPH_EXTRACT_ENABLED",
            "llm_memory_graph_extract_on_write": "LLM_MEMORY_GRAPH_EXTRACT_ON_WRITE",
            "llm_memory_graph_extract_on_write_group_ids": "LLM_MEMORY_GRAPH_EXTRACT_ON_WRITE_GROUP_IDS",
            "llm_memory_graph_extract_daily_budget": "LLM_MEMORY_GRAPH_EXTRACT_DAILY_BUDGET",
            "llm_memory_graph_retrieve_enabled": "LLM_MEMORY_GRAPH_RETRIEVE_ENABLED",
            "llm_memory_hiergraph_max_layers": "LLM_MEMORY_HIERGRAPH_MAX_LAYERS",
            "llm_memory_decay_half_life_days": "LLM_MEMORY_DECAY_HALF_LIFE_DAYS",
            "llm_memory_decay_min_importance": "LLM_MEMORY_DECAY_MIN_IMPORTANCE",
            "llm_memory_hit_boost_enabled": "LLM_MEMORY_HIT_BOOST_ENABLED",
            "llm_memory_hit_boost_sec": "LLM_MEMORY_HIT_BOOST_SEC",
            "llm_relationship_notes_enabled": "LLM_RELATIONSHIP_NOTES_ENABLED",
            "llm_relationship_affinity_enabled": "LLM_RELATIONSHIP_AFFINITY_ENABLED",
            "llm_relationship_affinity_ambient_enabled": "LLM_RELATIONSHIP_AFFINITY_AMBIENT_ENABLED",
            "llm_relationship_affinity_delta_max": "LLM_RELATIONSHIP_AFFINITY_DELTA_MAX",
            "llm_relationship_affinity_llm_cooldown_s": "LLM_RELATIONSHIP_AFFINITY_LLM_COOLDOWN_S",
            "llm_relationship_affinity_llm_daily_limit": "LLM_RELATIONSHIP_AFFINITY_LLM_DAILY_LIMIT",
            "llm_relationship_affinity_daily_decay_step": "LLM_RELATIONSHIP_AFFINITY_DAILY_DECAY_STEP",
            "llm_relationship_affinity_silence_threshold": "LLM_RELATIONSHIP_AFFINITY_SILENCE_THRESHOLD",
            "llm_relationship_affinity_silence_max_penalty": "LLM_RELATIONSHIP_AFFINITY_SILENCE_MAX_PENALTY",
        },
        skip_fields=frozenset(),
    )


def _arknights_kb_section() -> WebuiEnvSection:
    from pallas.product.arknights_kb.config import ArknightsKbConfig, get_arknights_kb_config

    return WebuiEnvSection(
        id="arknights_kb",
        title="方舟知识库",
        module_label="pallas.product.arknights_kb",
        model_cls=ArknightsKbConfig,
        read_current=get_arknights_kb_config,
        field_to_env={
            "arknights_kb_enabled": "ARKNIGHTS_KB_ENABLED",
            "arknights_kb_auto_sync": "ARKNIGHTS_KB_AUTO_SYNC",
            "prts_corpus_enabled": "PRTS_CORPUS_ENABLED",
            "prts_corpus_packs": "PRTS_CORPUS_PACKS",
            "prts_corpus_include_endfield": "PRTS_CORPUS_INCLUDE_ENDFIELD",
            "prts_corpus_search_limit": "PRTS_CORPUS_SEARCH_LIMIT",
            "prts_corpus_read_max_lines": "PRTS_CORPUS_READ_MAX_LINES",
            "prts_corpus_read_max_chars": "PRTS_CORPUS_READ_MAX_CHARS",
            "prts_corpus_download_timeout_sec": "PRTS_CORPUS_DOWNLOAD_TIMEOUT_SEC",
            "prts_corpus_cache_max_mb": "PRTS_CORPUS_CACHE_MAX_MB",
            "prts_corpus_query_max_mb": "PRTS_CORPUS_QUERY_MAX_MB",
        },
        skip_fields=frozenset(),
    )


def _base_section_by_id(section_id: str) -> WebuiEnvSection | None:
    builders: dict[str, Any] = {
        "mail": _mail_section,
        "command_start": _command_start_section,
        "log_level": _log_level_section,
        "llm": _llm_section,
        "arknights_kb": _arknights_kb_section,
    }
    if (PACKAGE_ROOT / "product" / "control_plane" / "webui_config.py").is_file():
        builders["control_plane"] = _control_plane_section
    if (PACKAGE_ROOT / "core" / "platform" / "ingress" / "config.py").is_file():
        builders["ingress_fanout"] = _ingress_fanout_section
    if (PACKAGE_ROOT / "core" / "platform" / "ingress" / "dispatch_runtime_config.py").is_file():
        builders["ingress_dispatch"] = _ingress_dispatch_section
    from pallas.product.message_scrub.config import is_message_scrub_enabled

    if (PACKAGE_ROOT / "product" / "message_scrub" / "config.py").is_file() and is_message_scrub_enabled():
        builders["message_scrub"] = _message_scrub_section
    builder = builders.get(section_id)
    return builder() if builder is not None else None


_sections_cache: tuple[WebuiEnvSection, ...] | None = None


def _registered_sections() -> tuple[WebuiEnvSection, ...]:
    global _sections_cache
    if _sections_cache is not None:
        return _sections_cache
    parts: list[WebuiEnvSection] = [
        _llm_section(),
        _arknights_kb_section(),
    ]
    _sections_cache = tuple(parts)
    return _sections_cache


def list_webui_env_sections() -> list[dict[str, str]]:
    """通用配置页已移除；段 payload 仍经 ``webui_env_section_payload`` 供 AI 内嵌与插件聚合。"""
    return []


_REMOVED_FROM_COMMON_CONFIG_LIST = frozenset({
    "mail",
    "command_start",
    "message_scrub",
    "ingress_fanout",
    "ingress_dispatch",
    "control_plane",
    "corpus_federation",
})


def _resolve_webui_env_section(section_id: str) -> WebuiEnvSection:
    from pallas.core.platform.bot_runtime.plugin_package_aliases import canonical_plugin_package

    sid = canonical_plugin_package((section_id or "").strip())
    base = _base_section_by_id(sid)
    if base is not None:
        return base
    for s in _registered_sections():
        if s.id == sid:
            return s
    raise ValueError(f"未知 common-config: {section_id}")


def get_webui_env_section(section_id: str) -> WebuiEnvSection:
    sid = (section_id or "").strip()
    if sid in _REMOVED_FROM_COMMON_CONFIG_LIST:
        raise ValueError(f"{sid} 已迁至 pb_core 插件配置页")
    from .control_plane_section import CONTROL_PLANE_SECTION_ID
    from .corpus_federation_section import CORPUS_FEDERATION_SECTION_ID

    if sid in (CORPUS_FEDERATION_SECTION_ID, CONTROL_PLANE_SECTION_ID):
        raise ValueError(f"{sid} 已迁至 pb_core 插件配置页")
    return _resolve_webui_env_section(sid)


def webui_env_section_payload(
    section_id: str,
    *,
    current_values: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """GET 默认读进程内配置；PUT 后应传 ``validated``，与刚写入 ``.env`` 的值一致。"""
    from .control_plane_section import CONTROL_PLANE_SECTION_ID
    from .corpus_federation_section import CORPUS_FEDERATION_SECTION_ID
    from .service_gateways_section import SERVICE_GATEWAYS_SECTION_ID

    if section_id == CONTROL_PLANE_SECTION_ID:
        from .control_plane_section import control_plane_payload

        return control_plane_payload(current_values=current_values)
    if section_id == CORPUS_FEDERATION_SECTION_ID:
        from .corpus_federation_section import corpus_federation_payload

        return corpus_federation_payload(current_values=current_values)
    if section_id == SERVICE_GATEWAYS_SECTION_ID:
        from .service_gateways_section import service_gateways_payload

        return service_gateways_payload(current_values=current_values)
    if section_id == "llm":
        from pallas.core.foundation.config.repo_settings import purge_misplaced_ai_env_keys_from_webui

        purge_misplaced_ai_env_keys_from_webui()
    s = _resolve_webui_env_section(section_id)
    cfg_obj = s.read_current()
    value_sources = repo_env_setting_sources_upper()
    fields: list[dict[str, Any]] = []
    for key, f in s.model_cls.model_fields.items():
        if key in s.skip_fields:
            continue
        env_key = s.field_to_env.get(key)
        if not env_key:
            continue
        if current_values is not None:
            cur = current_values.get(key, getattr(cfg_obj, key, f.default))
        else:
            cur = getattr(cfg_obj, key, f.default)
        default_value = None if f.default is PydanticUndefined else f.default
        from .field_meta import field_meta_for_model_field

        fields.append(
            field_meta_for_model_field(
                key=key,
                field=f,
                env_key=env_key,
                cur=cur,
                default_value=default_value,
                value_source=value_sources.get(str(env_key).upper(), "default"),
            )
        )
    base: dict[str, Any] = {
        "plugin": s.id,
        "module": s.module_label,
        "fields": fields,
    }
    if section_id == "llm":
        from pallas.product.llm.webui_ui import attach_llm_ui_field_meta, llm_ui_payload

        attach_llm_ui_field_meta(fields)
        ui = llm_ui_payload()
        base.update({
            "llm_model_admin": True,
            "llm_ui": ui,
            "field_groups": [
                {
                    "id": group["id"],
                    "title": group["title"],
                    "field_names": group["field_names"],
                    "description": group["description"],
                    "area": group["area"],
                    "tier": group["tier"],
                    "anchor_id": group["anchor_id"],
                }
                for group in ui["strategy_groups"]
            ],
        })
    elif section_id == "ingress_dispatch":
        base.update(_ingress_dispatch_payload_extras())
    elif section_id == "message_scrub":
        base.update(_message_scrub_payload_extras())
    return base


def _ingress_dispatch_payload_extras() -> dict[str, Any]:
    return {
        "field_groups": [
            {
                "id": "matcher",
                "title": "无关消息预筛",
                "description": "先用轻量规则跳过与牛牛无关的消息，减少后续排队和模型开销。",
                "field_names": [
                    "matcher_dispatch_enabled",
                    "matcher_dispatch_overload_threshold",
                    "chat_drop_on_overload",
                ],
            },
            {
                "id": "route_index",
                "title": "命令快速定位",
                "description": "命令消息走快速定位，减少遍历全部命令。",
                "field_names": ["route_index_enabled", "route_index_strict"],
            },
            {
                "id": "conversation_scheduler",
                "title": "群消息公平调度",
                "description": "群消息很多时按群公平排队并限制并发。",
                "advanced": True,
                "field_names": [
                    "conversation_scheduler_enabled",
                    "conversation_scheduler_concurrency",
                    "conversation_scheduler_adaptive_max",
                    "conversation_scheduler_adaptive_interval_sec",
                    "conversation_scheduler_max_pending",
                    "conversation_scheduler_per_key_pending",
                ],
            },
            {
                "id": "lanes",
                "title": "同时处理上限",
                "description": "统一限制同时处理的消息数量，避免过载。",
                "advanced": True,
                "field_names": [
                    "dispatch_lanes_enabled",
                    "lane_acquire_timeout_sec",
                    "lane_wait_overload_ms",
                    "lane_busy_reply",
                    "lane_command",
                    "lane_chat",
                    "lane_chat_adaptive_max",
                    "lane_storage",
                    "lane_remote",
                ],
            },
            {
                "id": "send_queue",
                "title": "发送排队",
                "description": "发送消息排队，防止刷屏或触发平台限流。",
                "advanced": True,
                "field_names": [
                    "send_queue_enabled",
                    "send_queue_workers",
                    "send_queue_max_depth",
                    "send_queue_min_interval_ms",
                    "send_queue_enqueue_timeout_sec",
                ],
            },
            {
                "id": "gate_queue",
                "title": "门控线程池诊断",
                "description": "门控线程池排队告警阈值。",
                "advanced": True,
                "field_names": ["gate_queue_warn_ms"],
            },
        ],
    }


def _message_scrub_payload_extras() -> dict[str, Any]:
    return {
        "field_groups": [
            {
                "id": "keywords",
                "title": "关键词与本地词表",
                "description": "入站文本先按本地关键词与词表过滤。",
                "field_names": ["inbound_filter_substrings", "scrub_lexicon_path", "scrub_lexicon_extra"],
            },
            {
                "id": "history",
                "title": "历史与使用策略",
                "description": "本地词表命中后默认保留记录，限制 AI 使用；在线审查结果不参与历史标记",
                "field_names": [
                    "scrub_history_retain",
                    "scrub_history_mark",
                    "scrub_history_ai",
                    "scrub_history_memory",
                    "scrub_history_summary",
                ],
            },
            {
                "id": "review",
                "title": "在线审查",
                "description": "按顺序调用在线审查服务；未配置的服务会被跳过。",
                "field_names": [
                    "scrub_review_providers",
                    "scrub_api_url",
                    "inbound_filter_api_url",
                    "inbound_filter_api_key",
                    "inbound_filter_api_timeout_sec",
                    "inbound_filter_api_fail_open",
                ],
            },
            {
                "id": "baidu",
                "title": "百度内容审查（进阶）",
                "description": "接入百度内容审核时的密钥、策略与疑似违规处理；一般无需修改。",
                "advanced": True,
                "field_names": [
                    "scrub_baidu_api_key",
                    "scrub_baidu_secret_key",
                    "scrub_baidu_censor_url",
                    "scrub_baidu_strategy_id",
                    "scrub_baidu_block_suspected",
                ],
            },
        ],
    }


def common_config_application(runtime_status: str) -> dict[str, Any]:
    messages = {
        "applied": "配置已保存，运行态已更新。",
        "restart_required": "配置已保存，需重启 Bot 后生效。",
        "reload_failed": "配置已保存，但运行态热载失败，请检查服务日志。",
        "unknown": "配置已保存，但无法确认完整运行态已更新。",
    }
    if runtime_status not in messages:
        raise ValueError(f"未知配置生效状态: {runtime_status}")
    return {
        "saved": True,
        "runtime_status": runtime_status,
        "message": messages[runtime_status],
    }


def validate_env_patch(s: WebuiEnvSection, current: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    allowed = s.field_to_env.keys() - set(s.skip_fields)
    if not patch.keys() <= allowed:
        raise WebuiConfigInputError
    try:
        return s.model_cls(**{**current, **patch}).model_dump(mode="python")
    except ValidationError:
        raise WebuiConfigInputError from None


@dataclass(frozen=True)
class PreparedSection:
    items: dict[str, str]
    activate: Callable[[], dict[str, Any]]
    remove: frozenset[str] = frozenset()


def core_field_names(section_id: str) -> frozenset[str]:
    if section_id == "control_plane":
        from .control_plane_section import _FIELD_ORDER

        return frozenset(_FIELD_ORDER)
    if section_id == "corpus_federation":
        from .corpus_federation_section import _WEBUI_FIELD_NAMES

        return frozenset(_WEBUI_FIELD_NAMES)
    section = _resolve_webui_env_section(section_id)
    return frozenset(section.field_to_env) - section.skip_fields


def prepare_section(section_id: str, patch: dict[str, Any]) -> PreparedSection:
    if section_id == "control_plane":
        from .control_plane_section import activate_control_plane, cleared_coord_keys, prepare_control_plane_patch

        items, values = prepare_control_plane_patch(patch)
        return PreparedSection(items, partial(activate_control_plane, items, values), cleared_coord_keys(items))
    if section_id == "corpus_federation":
        from .corpus_federation_section import activate_corpus, prepare_corpus_patch

        items, values = prepare_corpus_patch(patch)
        return PreparedSection(items, partial(activate_corpus, patch, values))
    section = _resolve_webui_env_section(section_id)
    current = section.read_current().model_dump(mode="python")
    validated = validate_env_patch(section, current, patch)
    items = {section.field_to_env[k]: env_value_to_str(validated[k]) for k in patch}
    return PreparedSection(items, partial(activate_section, section, patch, current, validated, items))


def apply_webui_env_section_patch(
    section_id: str, patch: dict[str, Any], *, inherit: frozenset[str] = frozenset()
) -> dict[str, Any]:
    from .control_plane_section import CONTROL_PLANE_SECTION_ID, apply_control_plane_patch
    from .corpus_federation_section import CORPUS_FEDERATION_SECTION_ID, apply_corpus_federation_patch
    from .service_gateways_section import (
        SERVICE_GATEWAYS_SECTION_ID,
        apply_service_gateways_patch,
    )

    if section_id == CONTROL_PLANE_SECTION_ID:
        return apply_control_plane_patch(patch)
    if section_id == CORPUS_FEDERATION_SECTION_ID:
        return apply_corpus_federation_patch(patch)
    if section_id == SERVICE_GATEWAYS_SECTION_ID:
        data = apply_service_gateways_patch(patch)
        data["application"] = common_config_application("unknown")
        return data
    prepared = prepare_section(section_id, patch)
    items = prepared.items
    if inherit:
        upsert_repo_settings_items(items, inherit=inherit.intersection(items))
    else:
        upsert_repo_settings_items(items)
    return prepared.activate()


def activate_section(s: WebuiEnvSection, patch: dict, current: dict, validated: dict, items: dict) -> dict:
    section_id = s.id
    runtime_status = "unknown"
    if section_id == "llm":
        from pallas.core.foundation.config.repo_settings import purge_misplaced_ai_env_keys_from_webui

        purge_misplaced_ai_env_keys_from_webui()
    if section_id == "message_scrub":
        try:
            from pallas.product.message_scrub import reload_message_scrub_caches

            reload_message_scrub_caches()
        except Exception as e:
            runtime_status = "reload_failed"
            logger.warning("配置保存后 message_scrub 缓存刷新失败: {}", e)
    if section_id == "ingress_fanout":
        try:
            from pallas.core.platform.ingress.config import clear_ingress_fanout_config_cache

            clear_ingress_fanout_config_cache()
        except Exception as e:
            runtime_status = "reload_failed"
            logger.warning("配置保存后 ingress_fanout 缓存刷新失败: {}", e)
    elif section_id == "command_start":
        try:
            from pallas.core.foundation.command_start_config import clear_command_start_config_cache

            clear_command_start_config_cache()
            runtime_status = "restart_required"
        except Exception as e:
            runtime_status = "reload_failed"
            logger.warning("配置保存后 command_start 缓存刷新失败: {}", e)
    elif section_id == "log_level":
        try:
            from pallas.core.foundation.log_level_config import clear_log_level_config_cache
            from pallas.core.foundation.logging import reapply_runtime_log_level

            clear_log_level_config_cache()
            reapply_runtime_log_level()
        except Exception as e:
            runtime_status = "reload_failed"
            logger.warning("配置保存后日志级别刷新失败: {}", e)
    elif section_id == "ingress_dispatch":
        try:
            from pallas.core.platform.ingress.dispatch_lanes import clear_dispatch_lanes_cache
            from pallas.core.platform.ingress.dispatch_runtime_config import clear_ingress_dispatch_runtime_config_cache
            from pallas.core.platform.ingress.fast_path import gate_queue_warn_ms, set_gate_queue_warn_ms
            from pallas.core.platform.ingress.route_index import clear_route_index_cache

            clear_ingress_dispatch_runtime_config_cache()
            clear_dispatch_lanes_cache()
            clear_route_index_cache()
            set_gate_queue_warn_ms(validated["gate_queue_warn_ms"])
            if set(patch) == {"gate_queue_warn_ms"} and gate_queue_warn_ms() == validated["gate_queue_warn_ms"]:
                runtime_status = "applied"
        except Exception as e:
            runtime_status = "reload_failed"
            logger.warning("配置保存后 ingress_dispatch 缓存刷新失败: {}", e)
    elif section_id == "llm":
        try:
            from pallas.core.foundation.config.repo_settings import repo_env_raw_value
            from pallas.product.llm.config import clear_llm_config_cache
            from pallas.product.llm.webui_ui import REPLY_TARGET_FIELD_NAMES, SEARCH_FIELD_NAMES

            clear_llm_config_cache()
            live_fields = {
                *SEARCH_FIELD_NAMES,
                *REPLY_TARGET_FIELD_NAMES,
                "llm_ambient_turn_window",
                "llm_ambient_turn_idle_sec",
                "llm_account_choices_enabled",
                "llm_plan_checkin_enabled",
            }
            if patch and set(patch).issubset(live_fields):
                if all(repo_env_raw_value(key) == value for key, value in items.items()):
                    runtime_status = "applied"
            if any(
                key in patch and current.get(key) != validated[key]
                for key in ("llm_embedding_provider", "llm_embedding_model")
            ):
                from .embedding_setup import schedule_setup

                schedule_setup(changed=True)
        except Exception as e:
            runtime_status = "reload_failed"
            logger.warning("配置保存后 llm 缓存刷新失败: {}", e)
        if "mcp_servers" in patch or "llm_mcp_http_allowlist" in patch:
            old_mcp = {
                "mcp_servers": current.get("mcp_servers") or [],
                "llm_mcp_http_allowlist": str(current.get("llm_mcp_http_allowlist") or "").strip(),
            }
            new_mcp = {
                "mcp_servers": validated.get("mcp_servers") or [],
                "llm_mcp_http_allowlist": str(validated.get("llm_mcp_http_allowlist") or "").strip(),
            }
            if old_mcp != new_mcp:
                try:
                    from pallas.product.llm.tools.bootstrap import ensure_llm_tools_bootstrapped

                    ensure_llm_tools_bootstrapped(force=True)
                except Exception as e:
                    runtime_status = "reload_failed"
                    logger.warning("配置保存后 LLM 工具重载失败: {}", e)
        if "ai_server_host" in patch or "ai_server_port" in patch:
            try:
                from pallas.console.webui.ai_install_writeback import (
                    sync_extension_base_url_from_ai_server,
                )

                sync_extension_base_url_from_ai_server(
                    str(validated.get("ai_server_host") or ""),
                    validated.get("ai_server_port") or "",
                )
            except Exception as e:
                runtime_status = "reload_failed"
                logger.warning("配置保存后 AI server 回写失败: {}", e)
    else:
        plugin_module = s.module_label if s.module_label.startswith(("pallas.", "packages.")) else ""
        if plugin_module:
            try:
                from .registry import reload_plugin_config

                reload_plugin_config(plugin_module)
            except Exception as e:
                runtime_status = "reload_failed"
                logger.warning("配置保存后插件配置重载失败 plugin [{}]: {}", plugin_module, e)
        if section_id == "arknights_kb" and validated["arknights_kb_enabled"] and validated["arknights_kb_auto_sync"]:
            resource_keys = {
                "arknights_kb_enabled",
                "arknights_kb_auto_sync",
                "prts_corpus_enabled",
                "prts_corpus_packs",
                "prts_corpus_include_endfield",
            }
            if any(current.get(key) != validated[key] for key in resource_keys & patch.keys()):
                from pallas.product.arknights_kb.packs import manager

                manager.schedule("arknights_operators", automatic=True)
                manager.schedule("prts", automatic=True)
        if (
            section_id == "arknights_kb"
            and {
                "prts_corpus_cache_max_mb",
                "prts_corpus_query_max_mb",
            }
            & patch.keys()
            and runtime_status == "unknown"
        ):
            runtime_status = "restart_required"
    data = webui_env_section_payload(section_id, current_values=validated)
    data["application"] = common_config_application(runtime_status)
    return data


_COMMON_CONFIG_RAW_UNSUPPORTED = frozenset({
    "corpus_federation",
    "service_gateways",
    "control_plane",
    "mail",
    "message_scrub",
    "ingress_fanout",
    "ingress_dispatch",
})


def common_config_section_supports_raw(section_id: str) -> bool:
    sid = (section_id or "").strip()
    if sid in _COMMON_CONFIG_RAW_UNSUPPORTED:
        return False
    try:
        _resolve_webui_env_section(sid)
    except ValueError:
        return False
    return True


def webui_env_section_raw_toml(section_id: str) -> str:
    import json

    if not common_config_section_supports_raw(section_id):
        raise ValueError(f"{section_id} 不支持 Raw TOML 编辑")
    s = _resolve_webui_env_section(section_id)
    from pallas.core.foundation.config.repo_settings import _load_webui_json_upper

    env = _load_webui_json_upper()
    lines = [f"# common-config: {section_id}", f"# module: {s.module_label}", "", "[env]"]
    allowed = set(s.field_to_env.keys()) - set(s.skip_fields)
    for field_key in sorted(allowed):
        env_key = s.field_to_env[field_key]
        if env_key in env:
            lines.append(f"{env_key} = {json.dumps(str(env[env_key]), ensure_ascii=False)}")
    lines.append("")
    return "\n".join(lines)


def apply_webui_env_section_raw_toml(section_id: str, text: str) -> dict[str, Any]:
    import tomllib

    from .plugin_api import normalize_patch_value

    if not common_config_section_supports_raw(section_id):
        raise ValueError(f"{section_id} 不支持 Raw TOML 编辑")
    raw = (text or "").strip()
    if not raw:
        raise ValueError("TOML 内容为空")
    try:
        doc = tomllib.loads(raw)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"TOML 解析失败: {exc}") from exc
    env_block = doc.get("env") if isinstance(doc.get("env"), dict) else doc
    if not isinstance(env_block, dict):
        raise ValueError("缺少 [env] 表")
    s = _resolve_webui_env_section(section_id)
    reverse = {str(v).upper(): k for k, v in s.field_to_env.items()}
    allowed = set(s.field_to_env.keys()) - set(s.skip_fields)
    patch: dict[str, Any] = {}
    for env_key, value in env_block.items():
        field_key = reverse.get(str(env_key).upper())
        if field_key and field_key in allowed:
            patch[field_key] = normalize_patch_value(s.model_cls.model_fields[field_key], value)
    if not patch:
        raise ValueError("没有可识别的配置键")
    return apply_webui_env_section_patch(section_id, patch)

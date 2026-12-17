"""LLM 配置在控制台的展示元数据：策略分组、子面板、字段依赖的单一来源。"""

from __future__ import annotations

from typing import Any


def _group(
    group_id: str,
    title: str,
    area: str,
    tier: str,
    field_names: tuple[str, ...],
    *,
    description: str = "",
    anchor_id: str = "",
) -> dict[str, Any]:
    return {
        "id": group_id,
        "title": title,
        "area": area,
        "tier": tier,
        "description": description,
        "anchor_id": anchor_id,
        "field_names": list(field_names),
    }


STRATEGY_AREAS: list[dict[str, str]] = [
    {"id": "timing", "label": "发言时机"},
    {"id": "reply", "label": "回复表现"},
    {"id": "queue", "label": "并发与队列"},
    {"id": "advanced", "label": "进阶设置"},
]

STRATEGY_GROUPS: list[dict[str, Any]] = [
    _group(
        "service",
        "对话服务",
        "service",
        "essential",
        ("llm_chat_enabled",),
        description="智能对话负责生成回复；工具调用开关与规则在「工具与 MCP」页配置。",
    ),
    _group(
        "speak-perception",
        "发言触发",
        "timing",
        "essential",
        (
            "llm_speak_perception_enabled",
            "llm_speak_mention_enabled",
            "llm_speak_ambient_enabled",
            "llm_speak_followup_enabled",
            "llm_reply_gate_enabled",
        ),
        description="决定被 @、被喊名字、群聊接话或续聊时，哪些消息可以触发智能对话。",
        anchor_id="llm-speak-perception",
    ),
    _group(
        "speak-tuning",
        "主动发言与续聊",
        "timing",
        "advanced",
        (
            "llm_speak_ambient_rate",
            "llm_speak_ambient_min_score",
            "llm_speak_ambient_cooldown_sec",
            "llm_speak_ambient_budget_limit",
            "llm_speak_ambient_budget_window_sec",
            "llm_speak_min_alias_len",
            "llm_speak_followup_window_sec",
            "llm_speak_followup_max_total_sec",
            "llm_current_turn_decision_enabled",
        ),
        description="主动接话可以限制频率；点名后可以设置多长时间内不用再 @。动作决策会额外请求一次模型。",
        anchor_id="llm-speak-perception-tuning",
    ),
    _group(
        "shut-up-silence",
        "闭嘴静默",
        "timing",
        "advanced",
        (
            "llm_shut_up_silence_enabled",
            "llm_shut_up_silence_min_sec",
            "llm_shut_up_silence_max_sec",
        ),
        description="群里让牛牛「闭嘴」时随机静默一段时间；说「说话 / 回话」可提前解除，静默期内仍执行命令。",
    ),
    _group(
        "output-filter",
        "输出过滤",
        "reply",
        "advanced",
        (
            "llm_output_filter_enabled",
            "llm_output_filter_chat_hard_phrases",
            "llm_output_filter_chat_soft_phrases",
            "llm_persona_output_firewall",
        ),
        description="发送前检查客服套话、不合适的邀约等。人设检查是另一道规则，用来拦截自称模型、泄露提示词等回复。",
    ),
    _group(
        "queue",
        "对话排队",
        "queue",
        "advanced",
        (
            "llm_chat_queue_enabled",
            "llm_chat_queue_max",
            "llm_chat_queue_wait_sec",
            "llm_chat_queue_merge",
        ),
        description="同时处理不过来时，决定 @ 消息要不要排队、等多久，以及是否合并同一个人的连发消息。",
    ),
    _group(
        "concurrency",
        "并发与保护",
        "queue",
        "advanced",
        ("llm_chat_max_concurrency", "llm_governance_enabled"),
        description="限制同一时间能处理的智能对话数量，并启用排队、冷却与背压保护；不控制单次回复字数。",
    ),
    _group(
        "reply-format",
        "回复格式",
        "reply",
        "advanced",
        (
            "llm_reply_postprocess_enabled",
            "llm_reply_typo_enabled",
            "llm_reply_typo_rate",
            "llm_reply_trim_terminal_period_enabled",
            "llm_reply_trim_terminal_period_rate",
        ),
        description="调整发出的文字：错别字与省略句号。各选项的生效条件见说明。",
    ),
    _group(
        "bubble-mention",
        "气泡与提及",
        "reply",
        "advanced",
        (
            "llm_bubble_delay_base_sec",
            "llm_bubble_delay_per_char",
            "llm_bubble_delay_jitter",
            "llm_reply_mention_cooldown_sec",
        ),
        description="多气泡之间的停顿节奏，以及模型在回复里主动 @ 群成员的最短间隔。",
    ),
]

SESSION_FIELD_NAMES: tuple[str, ...] = (
    "llm_session_user_window",
    "llm_session_group_window",
    "llm_session_group_ambient_enabled",
    "llm_session_user_ttl_sec",
    "llm_session_private_ttl_sec",
    "llm_session_max_content_len",
    "llm_session_strip_vision_enabled",
    "llm_session_user_storage_window",
    "llm_session_summary_enabled",
    "llm_session_summary_threshold",
    "llm_session_summary_keep_messages",
    "llm_session_summary_cooldown_sec",
    "llm_session_summary_daily_budget",
)

MEMORY_GROUPS: list[dict[str, Any]] = [
    _group(
        "vector",
        "检索方式",
        "memory",
        "essential",
        (
            "llm_embedding_provider",
            "llm_embedding_model",
            "llm_embedding_provider_id",
            "llm_embedding_base_url",
            "llm_embedding_api_key",
        ),
        description="同时用于记忆和知识库。语义服务不可用时，仍可按关键词查找。",
    ),
    _group(
        "retrieve",
        "检索细节",
        "memory",
        "essential",
        ("llm_vector_retrieve", "llm_memory_rag_top_k"),
        description="使用语义检索时，建议保留关键词匹配。",
    ),
    _group(
        "retain",
        "记忆怎么存",
        "memory",
        "essential",
        (
            "llm_memory_max_per_group",
            "llm_memory_content_max_len",
            "llm_memory_auto_episode_enabled",
            "llm_memory_auto_episode_summary_enabled",
            "llm_memory_auto_episode_cooldown_sec",
            "llm_memory_auto_episode_daily_budget",
        ),
        description="控制每群保留多少记忆、单条长度，以及自动沉淀与群事件摘要。",
    ),
    _group(
        "auto",
        "自动提炼",
        "memory",
        "advanced",
        (
            "llm_memory_auto_ip_enabled",
            "llm_memory_auto_ip_cooldown_sec",
            "llm_memory_auto_ip_daily_budget",
            "llm_memory_auto_person_facts_enabled",
            "llm_memory_auto_person_facts_cooldown_sec",
            "llm_memory_auto_person_facts_daily_budget",
        ),
        description="自动提炼 IP 知识与群友长期偏好。会额外调用模型，预算项用于控制每日费用。",
    ),
    _group(
        "graph",
        "人物与关系",
        "memory",
        "advanced",
        (
            "llm_memory_graph_extract_enabled",
            "llm_memory_graph_extract_on_write",
            "llm_memory_graph_extract_on_write_group_ids",
            "llm_memory_graph_extract_daily_budget",
            "llm_memory_graph_retrieve_enabled",
            "llm_memory_hiergraph_max_layers",
            "llm_relationship_notes_enabled",
            "llm_relationship_affinity_enabled",
            "llm_relationship_affinity_ambient_enabled",
        ),
        description="控制图谱抽取与检索、关系备注与好感度。自动抽取可能额外调用模型。",
    ),
    _group(
        "affinity",
        "好感度细节",
        "memory",
        "advanced",
        (
            "llm_relationship_affinity_delta_max",
            "llm_relationship_affinity_llm_cooldown_s",
            "llm_relationship_affinity_llm_daily_limit",
            "llm_relationship_affinity_daily_decay_step",
            "llm_relationship_affinity_silence_threshold",
            "llm_relationship_affinity_silence_max_penalty",
        ),
        description="好感度单次变动上限、模型判定冷却与每日上限、每日回落，以及低好感静默阈值与最大扣分。",
    ),
    _group(
        "lifecycle",
        "淡出与命中",
        "memory",
        "advanced",
        (
            "llm_memory_decay_half_life_days",
            "llm_memory_decay_min_importance",
            "llm_memory_hit_boost_enabled",
            "llm_memory_hit_boost_sec",
        ),
        description="低重要性记忆按半衰期慢慢淡出；近期被用到的记忆临时加权。",
    ),
]

MEMORY_FIELD_NAMES: tuple[str, ...] = (
    "llm_vector_retrieve",
    "llm_embedding_provider",
    "llm_embedding_provider_id",
    "llm_embedding_model",
    "llm_embedding_base_url",
    "llm_embedding_api_key",
    "llm_embedding_api_backends",
    "llm_memory_rag_top_k",
    "llm_memory_max_per_group",
    "llm_memory_content_max_len",
    "llm_memory_auto_episode_enabled",
    "llm_memory_auto_episode_summary_enabled",
    "llm_memory_auto_episode_cooldown_sec",
    "llm_memory_auto_episode_daily_budget",
    "llm_memory_auto_ip_enabled",
    "llm_memory_auto_ip_cooldown_sec",
    "llm_memory_auto_ip_daily_budget",
    "llm_memory_auto_person_facts_enabled",
    "llm_memory_auto_person_facts_cooldown_sec",
    "llm_memory_auto_person_facts_daily_budget",
    "llm_memory_graph_extract_enabled",
    "llm_memory_graph_extract_on_write",
    "llm_memory_graph_extract_on_write_group_ids",
    "llm_memory_graph_extract_daily_budget",
    "llm_memory_graph_retrieve_enabled",
    "llm_memory_hiergraph_max_layers",
    "llm_memory_decay_half_life_days",
    "llm_memory_decay_min_importance",
    "llm_memory_hit_boost_enabled",
    "llm_memory_hit_boost_sec",
    "llm_relationship_notes_enabled",
    "llm_relationship_affinity_enabled",
    "llm_relationship_affinity_ambient_enabled",
    "llm_relationship_affinity_delta_max",
    "llm_relationship_affinity_llm_cooldown_s",
    "llm_relationship_affinity_llm_daily_limit",
    "llm_relationship_affinity_daily_decay_step",
    "llm_relationship_affinity_silence_threshold",
    "llm_relationship_affinity_silence_max_penalty",
)

BUDGET_GROUPS: list[dict[str, Any]] = [
    _group(
        "followup",
        "Agent 主动跟进",
        "budget",
        "essential",
        ("llm_agent_followup_daily_limit",),
        description="每群每天默认 3 次，填 0 关闭。重启后重新计数。此限额不影响复读主动发言和普通接话。",
    ),
    _group(
        "chat",
        "智能对话",
        "budget",
        "essential",
        ("llm_chat_daily_calls_limit", "llm_chat_daily_tokens_limit"),
        description=(
            "分别限制每天的对话模型调用次数和总 Token（输入 + 输出）。"
            "任一项达到上限后，当天不再开启新的智能对话。填 0 不限。"
        ),
    ),
    _group(
        "context",
        "单次输入长度",
        "budget",
        "essential",
        ("llm_chat_char_budget",),
        description=(
            "限制一次对话附带的记忆、群聊记录等上下文字符数。填 0 不限。"
            "它不是每日 Token 上限，也不改变模型本身的上下文容量。"
        ),
    ),
]

BUDGET_FIELD_NAMES: tuple[str, ...] = (
    "llm_agent_followup_daily_limit",
    "llm_chat_daily_calls_limit",
    "llm_chat_daily_tokens_limit",
    "llm_chat_char_budget",
)

SEARCH_FIELD_NAMES: tuple[str, ...] = (
    "keenable_api_key",
    "deepseek_search_api_key",
    "web_search_api_url",
    "tavily_api_key",
)

SEARCH_GROUPS: list[dict[str, Any]] = [
    _group(
        "keenable",
        "1. Keenable",
        "search",
        "essential",
        ("keenable_api_key",),
        description="填入搜索密钥后优先尝试。",
    ),
    _group(
        "deepseek",
        "2. DeepSeek Search API",
        "search",
        "essential",
        ("deepseek_search_api_key",),
        description="使用独立的搜索密钥，不是对话模型的密钥。",
    ),
    _group(
        "tavily",
        "3. Tavily 或兼容接口",
        "search",
        "essential",
        ("web_search_api_url", "tavily_api_key"),
        description="地址和密钥都填了才会参与回退。",
    ),
]

MEDIA_FIELD_NAMES: tuple[str, ...] = ("ai_server_host", "ai_server_port")
TOOLS_PANEL_FIELD_NAMES: tuple[str, ...] = ("mcp_servers", "llm_mcp_http_allowlist")

TOOLS_GROUPS: list[dict[str, Any]] = [
    _group(
        "tool-policy",
        "调用规则",
        "tools",
        "essential",
        (
            "llm_tools_enabled",
            "llm_tools_selective",
            "llm_tools_soft_recall_enabled",
            "llm_tools_soft_recall_min_score",
            "llm_tools_soft_recall_max_candidates",
            "llm_tools_max_rounds",
            "llm_tools_blacklist",
            "llm_tools_desc_max_len",
            "llm_tools_history_daily_budget",
        ),
        description="控制对话是否可调用工具、如何筛选与召回工具，以及黑名单与调用预算。MCP 服务器由下方卡片维护。",
    ),
]
TOOLS_FIELD_NAMES: tuple[str, ...] = tuple(name for group in TOOLS_GROUPS for name in group["field_names"])

STICKER_GROUPS: list[dict[str, Any]] = [
    _group(
        "sticker-reply",
        "表情图与视觉选图",
        "sticker",
        "essential",
        (
            "llm_chat_sticker_enabled",
            "llm_chat_sticker_cooldown_sec",
            "llm_chat_sticker_max_per_hour",
            "llm_sticker_vision_enabled",
            "llm_sticker_vision_candidate_count",
            "llm_sticker_vision_timeout_sec",
            "llm_sticker_vision_max_per_hour",
            "llm_sticker_fit_enabled",
        ),
        description="文字回复后按需附带 Repeater 表情图；视觉模型可从候选中挑选更贴的图，也复用于聊天看图。",
    ),
    _group(
        "sticker-label",
        "标签标注与回填",
        "sticker",
        "advanced",
        (
            "llm_sticker_label_realtime_daily_limit",
            "llm_sticker_label_backfill_enabled",
            "llm_sticker_label_backfill_daily_limit",
            "llm_sticker_label_timeout_sec",
        ),
        description="新图实时标注与历史图补标分开计数；填 0 会关闭对应标注，不是不限制。",
    ),
    _group(
        "sticker-habit",
        "表情包习惯",
        "sticker",
        "advanced",
        (
            "llm_sticker_habit_enabled",
            "llm_sticker_habit_min_count",
            "llm_sticker_habit_top_k",
            "llm_sticker_habit_backfill_days",
        ),
        description="统计群友常用表情包并写进人物事实；只统计图片消息，商城表情暂不计入。",
    ),
    _group(
        "sticker-library",
        "表情库",
        "sticker",
        "advanced",
        (
            "llm_sticker_library_enabled",
            "llm_sticker_library_auto_collect",
            "llm_sticker_library_max_items",
        ),
        description="独立持久表情库：标签识别为表情包时自动收集；满额优先淘汰最少使用的自动条目。",
    ),
]
STICKER_FIELD_NAMES: tuple[str, ...] = tuple(name for group in STICKER_GROUPS for name in group["field_names"])

LEARNING_GROUPS: list[dict[str, Any]] = [
    _group(
        "learning-budget",
        "学习标注预算",
        "learning",
        "essential",
        ("llm_semantic_style_realtime_daily_limit",),
        description="群洞察处理器从 message 表重建成对样本后调用 LLM 标注语料的每日次数上限；0 表示不限制。",
    ),
]
LEARNING_FIELD_NAMES: tuple[str, ...] = ("llm_semantic_style_realtime_daily_limit",)

DIAGNOSTICS_GROUPS: list[dict[str, Any]] = [
    _group(
        "diagnostic-debug",
        "调试快照与评分",
        "diagnostics",
        "essential",
        ("llm_runtime_snapshot_enabled", "llm_reply_effect_eval_enabled"),
        description="请求快照会保存提示词与正文（最多 7 天，默认关）；回复效果评分异步记录到数据目录。",
    ),
    _group(
        "diagnostic-request",
        "请求稳定性",
        "diagnostics",
        "advanced",
        ("llm_chat_turn_timeout_sec", "llm_chat_turn_max_http_attempts"),
        description="单轮模型请求的超时与最大尝试次数；日常无需调整。",
    ),
]
DIAGNOSTICS_FIELD_NAMES: tuple[str, ...] = tuple(name for group in DIAGNOSTICS_GROUPS for name in group["field_names"])

DRINK_GROUPS: list[dict[str, Any]] = [
    _group(
        "drink-dialogue",
        "酒后对话与附带语音",
        "drink",
        "essential",
        (
            "chat_enable",
            "chat_tts_enable",
            "drunk_tts_min_drunkenness",
            "drunk_tts_min_chars",
        ),
        description="酒后 RWKV 通道与酒后回复附带 TTS 语音；与日常智能对话总闸独立。",
    ),
]
DRINK_FIELD_NAMES: tuple[str, ...] = tuple(name for group in DRINK_GROUPS for name in group["field_names"])

INTERNAL_FIELD_NAMES: tuple[str, ...] = ("conversation_feature_level",)

PANELS: list[dict[str, Any]] = [
    {
        "id": "session",
        "title": "会话",
        "lead": "设置连续对话保留多少消息、何时过期，以及是否生成摘要。",
        "master_field": "llm_session_enabled",
        "master_label": "启用会话",
        "disabled_hint": "已关闭多轮会话。启用后可设置保留条数、有效时间和摘要。",
        "save_only_changed": False,
        "show_application_feedback": True,
        "show_fields_when_master_off": False,
        "gateway_group_id": "",
        "field_names": list(SESSION_FIELD_NAMES),
        "groups": [],
    },
    {
        "id": "memory",
        "title": "记忆检索与维护",
        "lead": "向量检索可按意思找回记忆。自动记录和人物关系可分别开启。",
        "master_field": "llm_memory_rag_enabled",
        "master_label": "回复时参考记忆",
        "disabled_hint": "回复时不会通过这项设置检索记忆；已保存的记忆不会删除。",
        "save_only_changed": True,
        "show_application_feedback": True,
        "show_fields_when_master_off": True,
        "gateway_group_id": "vector",
        "field_names": list(MEMORY_FIELD_NAMES),
        "groups": MEMORY_GROUPS,
    },
    {
        "id": "budget",
        "title": "限额规则",
        "lead": "按任务设置每日用量上限，另设单次上下文长度。这里不设金额上限。",
        "master_field": "",
        "master_label": "",
        "disabled_hint": "",
        "save_only_changed": True,
        "show_application_feedback": True,
        "show_fields_when_master_off": False,
        "gateway_group_id": "",
        "field_names": list(BUDGET_FIELD_NAMES),
        "groups": BUDGET_GROUPS,
    },
    {
        "id": "search",
        "title": "搜索服务",
        "lead": "填写要使用的服务配置。未配置的服务会被跳过。",
        "master_field": "",
        "master_label": "",
        "disabled_hint": "",
        "save_only_changed": True,
        "show_application_feedback": True,
        "show_fields_when_master_off": False,
        "gateway_group_id": "",
        "field_names": list(SEARCH_FIELD_NAMES),
        "groups": SEARCH_GROUPS,
    },
    {
        "id": "tools",
        "title": "对话工具策略",
        "lead": "配置工具开关、筛选、软召回、最大轮数与限额。MCP 服务器在「MCP 服务器」分区维护。",
        "master_field": "",
        "master_label": "",
        "disabled_hint": "",
        "save_only_changed": True,
        "show_application_feedback": True,
        "show_fields_when_master_off": False,
        "gateway_group_id": "",
        "field_names": list(TOOLS_FIELD_NAMES),
        "groups": TOOLS_GROUPS,
    },
    {
        "id": "sticker",
        "title": "表情与标注",
        "lead": "表情图跟随、视觉选图、标签标注与回填、表情包习惯与独立表情库。",
        "master_field": "",
        "master_label": "",
        "disabled_hint": "",
        "save_only_changed": True,
        "show_application_feedback": True,
        "show_fields_when_master_off": False,
        "gateway_group_id": "",
        "field_names": list(STICKER_FIELD_NAMES),
        "groups": STICKER_GROUPS,
    },
    {
        "id": "learning",
        "title": "学习与标注预算",
        "lead": "表达样本标注的每日调用预算；各群的采集与注入开关在下方学习设置维护。",
        "master_field": "",
        "master_label": "",
        "disabled_hint": "",
        "save_only_changed": True,
        "show_application_feedback": True,
        "show_fields_when_master_off": False,
        "gateway_group_id": "",
        "field_names": list(LEARNING_FIELD_NAMES),
        "groups": LEARNING_GROUPS,
    },
    {
        "id": "diagnostics",
        "title": "调试与运行维护",
        "lead": "保存请求快照（含提示词与正文，最多 7 天，默认关）、回复效果评分，以及请求超时与重试。",
        "master_field": "",
        "master_label": "",
        "disabled_hint": "",
        "save_only_changed": True,
        "show_application_feedback": True,
        "show_fields_when_master_off": False,
        "gateway_group_id": "",
        "field_names": list(DIAGNOSTICS_FIELD_NAMES),
        "groups": DIAGNOSTICS_GROUPS,
    },
    {
        "id": "drink",
        "title": "酒后对话与附带语音",
        "lead": "酒后 RWKV 通道与酒后回复附带语音；与日常智能对话总闸独立。",
        "master_field": "",
        "master_label": "",
        "disabled_hint": "",
        "save_only_changed": True,
        "show_application_feedback": True,
        "show_fields_when_master_off": False,
        "gateway_group_id": "",
        "field_names": list(DRINK_FIELD_NAMES),
        "groups": DRINK_GROUPS,
    },
]

PRESETS: list[dict[str, Any]] = [
    {
        "id": "speak-quiet",
        "panel": "",
        "group": "speak-tuning",
        "label": "安静",
        "description": "偶尔接话，尽量不打扰",
        "values": {
            "llm_speak_ambient_rate": "0.02",
            "llm_speak_ambient_min_score": "50",
            "llm_speak_ambient_cooldown_sec": "300",
            "llm_speak_ambient_budget_limit": "1",
            "llm_speak_ambient_budget_window_sec": "1800",
        },
    },
    {
        "id": "speak-standard",
        "panel": "",
        "group": "speak-tuning",
        "label": "标准",
        "description": "默认节奏",
        "values": {
            "llm_speak_ambient_rate": "0.08",
            "llm_speak_ambient_min_score": "35",
            "llm_speak_ambient_cooldown_sec": "120",
            "llm_speak_ambient_budget_limit": "2",
            "llm_speak_ambient_budget_window_sec": "900",
        },
    },
    {
        "id": "speak-lively",
        "panel": "",
        "group": "speak-tuning",
        "label": "活泼",
        "description": "更常主动接话，群聊存在感更强",
        "values": {
            "llm_speak_ambient_rate": "0.18",
            "llm_speak_ambient_min_score": "20",
            "llm_speak_ambient_cooldown_sec": "45",
            "llm_speak_ambient_budget_limit": "5",
            "llm_speak_ambient_budget_window_sec": "900",
        },
    },
    {
        "id": "memory-light",
        "panel": "memory",
        "group": "",
        "label": "轻量",
        "description": "少记少召回，控制成本",
        "values": {
            "llm_memory_rag_top_k": "2",
            "llm_memory_decay_half_life_days": "14",
            "llm_memory_decay_min_importance": "0.7",
            "llm_memory_hit_boost_sec": "1800",
            "llm_memory_auto_episode_summary_enabled": "false",
            "llm_memory_auto_episode_daily_budget": "10",
        },
    },
    {
        "id": "memory-standard",
        "panel": "memory",
        "group": "",
        "label": "标准",
        "description": "默认记忆范围与衰减",
        "values": {
            "llm_memory_rag_top_k": "3",
            "llm_memory_decay_half_life_days": "30",
            "llm_memory_decay_min_importance": "0.6",
            "llm_memory_hit_boost_sec": "3600",
            "llm_memory_auto_episode_summary_enabled": "true",
            "llm_memory_auto_episode_daily_budget": "30",
        },
    },
    {
        "id": "memory-sticky",
        "panel": "memory",
        "group": "",
        "label": "长记性",
        "description": "多召回、慢淡出、更积极沉淀",
        "values": {
            "llm_memory_rag_top_k": "5",
            "llm_memory_decay_half_life_days": "90",
            "llm_memory_decay_min_importance": "0.35",
            "llm_memory_hit_boost_sec": "7200",
            "llm_memory_auto_episode_summary_enabled": "true",
            "llm_memory_auto_episode_daily_budget": "80",
        },
    },
]

FIELD_DEPENDENCIES: list[dict[str, Any]] = [
    {
        "field": "llm_reply_typo_enabled",
        "depends_on": {"llm_reply_postprocess_enabled": "true"},
        "effect": "disable",
    },
    {
        "field": "llm_reply_typo_rate",
        "depends_on": {"llm_reply_postprocess_enabled": "true", "llm_reply_typo_enabled": "true"},
        "effect": "disable",
    },
    {
        "field": "llm_sticker_vision_candidate_count",
        "depends_on": {"llm_sticker_vision_enabled": "true"},
        "effect": "disable",
    },
    {
        "field": "llm_sticker_vision_timeout_sec",
        "depends_on": {"llm_sticker_vision_enabled": "true"},
        "effect": "disable",
    },
    {
        "field": "llm_sticker_vision_max_per_hour",
        "depends_on": {"llm_sticker_vision_enabled": "true"},
        "effect": "disable",
    },
    {
        "field": "llm_chat_sticker_cooldown_sec",
        "depends_on": {"llm_chat_sticker_enabled": "true"},
        "effect": "disable",
    },
    {
        "field": "llm_chat_sticker_max_per_hour",
        "depends_on": {"llm_chat_sticker_enabled": "true"},
        "effect": "disable",
    },
    {
        "field": "llm_sticker_label_backfill_daily_limit",
        "depends_on": {"llm_sticker_label_backfill_enabled": "true"},
        "effect": "disable",
    },
    {
        "field": "llm_sticker_habit_min_count",
        "depends_on": {"llm_sticker_habit_enabled": "true"},
        "effect": "disable",
    },
    {
        "field": "llm_sticker_habit_top_k",
        "depends_on": {"llm_sticker_habit_enabled": "true"},
        "effect": "disable",
    },
    {
        "field": "llm_sticker_habit_backfill_days",
        "depends_on": {"llm_sticker_habit_enabled": "true"},
        "effect": "disable",
    },
    {
        "field": "llm_sticker_library_auto_collect",
        "depends_on": {"llm_sticker_library_enabled": "true"},
        "effect": "disable",
    },
    {
        "field": "llm_sticker_library_max_items",
        "depends_on": {"llm_sticker_library_enabled": "true"},
        "effect": "disable",
    },
    {
        "field": "llm_session_summary_threshold",
        "depends_on": {"llm_session_summary_enabled": "true"},
        "effect": "disable",
    },
    {
        "field": "llm_session_summary_keep_messages",
        "depends_on": {"llm_session_summary_enabled": "true"},
        "effect": "disable",
    },
    {
        "field": "llm_session_summary_cooldown_sec",
        "depends_on": {"llm_session_summary_enabled": "true"},
        "effect": "disable",
    },
    {
        "field": "llm_session_summary_daily_budget",
        "depends_on": {"llm_session_summary_enabled": "true"},
        "effect": "disable",
    },
    {
        "field": "llm_speak_ambient_rate",
        "depends_on": {"llm_speak_ambient_enabled": "true"},
        "effect": "disable",
    },
    {
        "field": "llm_speak_ambient_min_score",
        "depends_on": {"llm_speak_ambient_enabled": "true"},
        "effect": "disable",
    },
    {
        "field": "llm_speak_ambient_cooldown_sec",
        "depends_on": {"llm_speak_ambient_enabled": "true"},
        "effect": "disable",
    },
    {
        "field": "llm_speak_ambient_budget_limit",
        "depends_on": {"llm_speak_ambient_enabled": "true"},
        "effect": "disable",
    },
    {
        "field": "llm_speak_ambient_budget_window_sec",
        "depends_on": {"llm_speak_ambient_enabled": "true"},
        "effect": "disable",
    },
    {
        "field": "llm_speak_followup_window_sec",
        "depends_on": {"llm_speak_followup_enabled": "true"},
        "effect": "disable",
    },
    {
        "field": "llm_speak_followup_max_total_sec",
        "depends_on": {"llm_speak_followup_enabled": "true"},
        "effect": "disable",
    },
    {
        "field": "llm_shut_up_silence_min_sec",
        "depends_on": {"llm_shut_up_silence_enabled": "true"},
        "effect": "disable",
    },
    {
        "field": "llm_shut_up_silence_max_sec",
        "depends_on": {"llm_shut_up_silence_enabled": "true"},
        "effect": "disable",
    },
    {
        "field": "llm_memory_auto_ip_cooldown_sec",
        "depends_on": {"llm_memory_auto_ip_enabled": "true"},
        "effect": "disable",
    },
    {
        "field": "llm_memory_auto_ip_daily_budget",
        "depends_on": {"llm_memory_auto_ip_enabled": "true"},
        "effect": "disable",
    },
    {
        "field": "llm_memory_auto_person_facts_cooldown_sec",
        "depends_on": {"llm_memory_auto_person_facts_enabled": "true"},
        "effect": "disable",
    },
    {
        "field": "llm_memory_auto_person_facts_daily_budget",
        "depends_on": {"llm_memory_auto_person_facts_enabled": "true"},
        "effect": "disable",
    },
    {
        "field": "llm_memory_graph_extract_on_write_group_ids",
        "depends_on": {"llm_memory_graph_extract_on_write": "true"},
        "effect": "disable",
    },
]


def llm_ui_payload() -> dict[str, Any]:
    hidden_fields = [name for name, meta in field_surface_map().items() if str(meta.get("surface") or "") != "strategy"]
    return {
        "strategy_areas": STRATEGY_AREAS,
        "strategy_groups": STRATEGY_GROUPS,
        "panels": PANELS,
        "media_fields": list(MEDIA_FIELD_NAMES),
        "tools_fields": list(TOOLS_PANEL_FIELD_NAMES),
        "hidden_fields": hidden_fields,
        "field_dependencies": FIELD_DEPENDENCIES,
        "presets": PRESETS,
    }


def field_surface_map() -> dict[str, dict[str, Any]]:
    """字段 → 编辑表面标记（用于校验与附加行元数据）。"""
    result: dict[str, dict[str, Any]] = {}
    for group in STRATEGY_GROUPS:
        for order, name in enumerate(group["field_names"]):
            result[name] = {
                "surface": "strategy",
                "group": group["id"],
                "tier": group["tier"],
                "order": order,
            }
    for panel in PANELS:
        master = str(panel.get("master_field") or "").strip()
        if master:
            result[master] = {
                "surface": str(panel["id"]),
                "group": "",
                "tier": "essential",
                "order": -1,
            }
        for order, name in enumerate(panel["field_names"]):
            result[name] = {
                "surface": str(panel["id"]),
                "group": "",
                "tier": "advanced",
                "order": order,
            }
    for name in MEDIA_FIELD_NAMES:
        result[name] = {"surface": "media", "group": "", "tier": "advanced", "order": 0}
    for name in TOOLS_PANEL_FIELD_NAMES:
        result[name] = {"surface": "tools", "group": "", "tier": "advanced", "order": 0}
    for name in INTERNAL_FIELD_NAMES:
        result[name] = {"surface": "internal", "group": "", "tier": "advanced", "order": 0}
    return result


def attach_llm_ui_field_meta(fields: list[dict[str, Any]]) -> None:
    surfaces = field_surface_map()
    deps = {item["field"]: item["depends_on"] for item in FIELD_DEPENDENCIES}
    for row in fields:
        name = str(row.get("name") or "")
        meta = surfaces.get(name)
        if meta:
            row.setdefault("ui_surface", meta["surface"])
            row.setdefault("ui_group", meta["group"])
            row.setdefault("ui_tier", meta["tier"])
            row.setdefault("ui_order", meta["order"])
        if name in deps:
            row["ui_depends_on"] = deps[name]

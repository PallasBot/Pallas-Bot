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


def _flatten_groups(groups: list[dict[str, Any]]) -> list[str]:
    return [name for group in groups for name in group["field_names"]]


STRATEGY_AREAS: list[dict[str, str]] = [
    {"id": "timing", "label": "发言时机"},
    {"id": "reply", "label": "回复表现"},
    {"id": "queue", "label": "并发与队列"},
    {"id": "advanced", "label": "进阶设置"},
]

STRATEGY_GROUPS: list[dict[str, Any]] = [
    _group(
        "speak-perception",
        "发言触发",
        "timing",
        "essential",
        (
            "llm_speak_perception_enabled",
            "llm_speak_mention_enabled",
            "llm_speak_ambient_enabled",
            "llm_plan_checkin_enabled",
            "llm_account_choices_enabled",
            "llm_speak_followup_enabled",
            "llm_reply_gate_enabled",
        ),
        description="决定被 @、被喊名字、群聊接话或续聊时，哪些消息可以触发智能对话。",
        anchor_id="llm-speak-perception",
    ),
    _group(
        "output-filter",
        "回复过滤",
        "reply",
        "essential",
        (
            "llm_output_filter_enabled",
            "llm_output_filter_chat_hard_phrases",
            "llm_output_filter_chat_soft_phrases",
        ),
        description="发送前检查客服套话、不合适的邀约等；命中的回复会被拦截或重新生成。",
    ),
    _group(
        "persona-firewall",
        "人设输出防火墙",
        "reply",
        "essential",
        ("llm_persona_output_firewall",),
        description="拦截泄漏提示词、舞台旁白、自称模型、重复垫词等人设崩坏回复；默认关闭。",
    ),
    _group(
        "queue",
        "对话排队",
        "queue",
        "advanced",
        (
            "llm_chat_queue_enabled",
            "llm_chat_queue_merge",
            "llm_chat_queue_max",
            "llm_chat_queue_wait_sec",
        ),
        description="同时处理不过来时，决定 @ 消息是否排队、等多久，以及是否合并同一人的连发消息。",
    ),
    _group(
        "concurrency",
        "并发与决策",
        "queue",
        "advanced",
        (
            "llm_governance_enabled",
            "llm_current_turn_decision_enabled",
            "llm_chat_max_concurrency",
        ),
        description="限制同时处理的智能对话数量，启用排队与背压保护，并可开启本轮动作决策。",
    ),
    _group(
        "speak-tuning",
        "主动发言与续聊",
        "advanced",
        "advanced",
        (
            "llm_speak_ambient_rate",
            "llm_ambient_turn_window",
            "llm_ambient_turn_idle_sec",
            "llm_speak_ambient_min_score",
            "llm_speak_ambient_cooldown_sec",
            "llm_speak_ambient_budget_limit",
            "llm_speak_ambient_budget_window_sec",
            "llm_speak_min_alias_len",
            "llm_speak_followup_window_sec",
            "llm_speak_followup_max_total_sec",
        ),
        description="调整主动接话频率与续聊时长，可使用快速预设；开启对应触发开关后生效。",
        anchor_id="llm-speak-perception-tuning",
    ),
    _group(
        "shut-up-silence",
        "闭嘴静默",
        "advanced",
        "advanced",
        (
            "llm_shut_up_silence_enabled",
            "llm_shut_up_silence_min_sec",
            "llm_shut_up_silence_max_sec",
        ),
        description="群里让牛牛「闭嘴」时随机静默一段时间；说「说话 / 回话」可提前解除。",
    ),
    _group(
        "reply-format",
        "回复格式",
        "advanced",
        "advanced",
        (
            "llm_reply_postprocess_enabled",
            "llm_reply_typo_enabled",
            "llm_reply_typo_rate",
            "llm_reply_trim_terminal_period_enabled",
            "llm_reply_trim_terminal_period_rate",
        ),
        description="调整发出的文字：错别字与省略句号；各选项的生效条件见字段说明。",
    ),
    _group(
        "bubble-mention",
        "气泡与提及",
        "advanced",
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

SESSION_GROUPS: list[dict[str, Any]] = [
    _group(
        "session-window",
        "保留范围",
        "session",
        "essential",
        (
            "llm_session_user_window",
            "llm_session_group_window",
            "llm_session_group_ambient_enabled",
            "llm_session_strip_vision_enabled",
            "llm_session_max_content_len",
            "llm_session_user_ttl_sec",
            "llm_session_private_ttl_sec",
        ),
        description="设置每个用户与群聊保留多少条消息、多久过期，以及是否过滤旧图片消息。",
    ),
    _group(
        "session-summary",
        "会话摘要",
        "session",
        "essential",
        (
            "llm_session_summary_enabled",
            "llm_session_summary_threshold",
            "llm_session_summary_keep_messages",
        ),
        description="长对话自动压缩成摘要并保留最近消息，减少上下文占用。",
    ),
]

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
        description="同时用于记忆和知识库；语义服务不可用时仍可按关键词查找。",
    ),
    _group(
        "retrieve",
        "检索范围",
        "memory",
        "essential",
        (
            "llm_vector_retrieve",
            "llm_memory_rag_top_k",
        ),
        description="选择混合或关键词检索，并设置每次参考多少条记忆。",
    ),
    _group(
        "retain",
        "记忆保存",
        "memory",
        "essential",
        (
            "llm_memory_max_per_group",
            "llm_memory_content_max_len",
            "llm_memory_auto_episode_summary_enabled",
            "llm_memory_auto_episode_daily_budget",
        ),
        description="控制每群保留多少记忆、单条长度，以及群事件摘要与每日预算。",
    ),
    _group(
        "auto",
        "自动提炼",
        "memory",
        "advanced",
        (
            "llm_memory_auto_ip_enabled",
            "llm_memory_auto_ip_daily_budget",
            "llm_memory_auto_person_facts_enabled",
            "llm_memory_auto_person_facts_daily_budget",
        ),
        description="自动提炼 IP 知识与群友长期偏好；会额外调用模型，可分别控制每日预算。",
    ),
    _group(
        "graph",
        "图谱抽取与检索",
        "memory",
        "advanced",
        (
            "llm_memory_graph_extract_enabled",
            "llm_memory_graph_extract_on_write",
            "llm_memory_graph_extract_daily_budget",
            "llm_memory_hiergraph_max_layers",
            "llm_memory_graph_retrieve_enabled",
        ),
        description="控制记忆图谱的自动抽取、每日预算与检索层数；自动抽取可能额外调用模型。",
    ),
    _group(
        "relationship",
        "关系与好感度",
        "memory",
        "advanced",
        (
            "llm_relationship_notes_enabled",
            "llm_relationship_affinity_enabled",
            "llm_relationship_affinity_ambient_enabled",
        ),
        description="记录人物关系备注与好感度；可在普通群聊中观察好感度变化。",
    ),
]

MEMORY_FIELD_NAMES: tuple[str, ...] = (
    "llm_vector_retrieve",
    "llm_embedding_provider",
    "llm_embedding_provider_id",
    "llm_embedding_model",
    "llm_embedding_base_url",
    "llm_embedding_api_key",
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
        "chat",
        "智能对话",
        "budget",
        "essential",
        (
            "llm_chat_daily_calls_limit",
            "llm_chat_daily_tokens_limit",
            "llm_chat_char_budget",
        ),
        description="限制每天对话模型调用次数、总 Token 与单次上下文字符数；填 0 不限。",
    ),
    _group(
        "features",
        "功能任务",
        "budget",
        "essential",
        (
            "llm_semantic_style_realtime_daily_limit",
            "llm_relationship_affinity_llm_daily_limit",
            "llm_sticker_label_realtime_daily_limit",
            "llm_sticker_label_backfill_daily_limit",
        ),
        description="表达学习、关系判定与表情标注的每日次数上限；填 0 不限。",
    ),
    _group(
        "followup",
        "Agent 主动跟进",
        "budget",
        "essential",
        ("llm_agent_followup_daily_limit",),
        description="每群每天主动跟进次数，填 0 关闭；重启后重新计数，不影响普通接话。",
    ),
]

BUDGET_FIELD_NAMES: tuple[str, ...] = (
    "llm_chat_daily_calls_limit",
    "llm_chat_daily_tokens_limit",
    "llm_chat_char_budget",
    "llm_semantic_style_realtime_daily_limit",
    "llm_relationship_affinity_llm_daily_limit",
    "llm_sticker_label_realtime_daily_limit",
    "llm_sticker_label_backfill_daily_limit",
    "llm_agent_followup_daily_limit",
)
SEARCH_GROUPS: list[dict[str, Any]] = [
    _group(
        "search-policy",
        "主用与回退",
        "search",
        "essential",
        (
            "web_search_provider",
            "web_search_strategy",
            "web_search_fallback_order",
        ),
        description="选择主用搜索服务、失败时是否切换备用，以及备用服务的尝试顺序。",
    ),
    _group(
        "search-keenable",
        "Keenable",
        "search",
        "essential",
        ("keenable_api_key",),
        description="优先尝试；填入搜索密钥后生效。",
    ),
    _group(
        "search-deepseek",
        "DeepSeek 搜索",
        "search",
        "essential",
        ("deepseek_search_api_key",),
        description="使用独立的搜索密钥，不是对话模型的密钥。",
    ),
    _group(
        "search-tavily",
        "Tavily / 兼容接口",
        "search",
        "essential",
        (
            "web_search_api_url",
            "tavily_api_key",
        ),
        description="地址和密钥都填了才会参与回退。",
    ),
    _group(
        "search-tinyfish",
        "TinyFish",
        "search",
        "essential",
        ("tinyfish_api_key",),
        description="填入 TinyFish 密钥后生效；默认排在备用顺序最后，已自定义备用顺序时需手动加入。",
    ),
]

SEARCH_FIELD_NAMES: tuple[str, ...] = (
    "web_search_provider",
    "web_search_strategy",
    "web_search_fallback_order",
    "keenable_api_key",
    "deepseek_search_api_key",
    "web_search_api_url",
    "tavily_api_key",
    "tinyfish_api_key",
)

MEDIA_FIELD_NAMES: tuple[str, ...] = ("ai_server_host", "ai_server_port")
TOOLS_PANEL_FIELD_NAMES: tuple[str, ...] = ("mcp_servers", "llm_mcp_http_allowlist")

TOOLS_GROUPS: list[dict[str, Any]] = [
    _group(
        "tool-toggle",
        "调用开关",
        "tools",
        "essential",
        (
            "llm_tools_enabled",
            "llm_tools_selective",
            "llm_tools_max_rounds",
        ),
        description="是否允许模型调用工具、是否按需筛选候选工具，以及单轮最多调用几轮。",
    ),
    _group(
        "tool-policy",
        "筛选与预算",
        "tools",
        "essential",
        (
            "llm_tools_soft_recall_enabled",
            "llm_tools_history_daily_budget",
            "llm_tools_blacklist",
        ),
        description="设置工具黑名单与每日调用预算；召回评分等细项在「高级设置」。",
    ),
]

TOOLS_FIELD_NAMES: tuple[str, ...] = (
    "llm_tools_enabled",
    "llm_tools_selective",
    "llm_tools_max_rounds",
    "llm_tools_soft_recall_enabled",
    "llm_tools_history_daily_budget",
    "llm_tools_blacklist",
)

STICKER_GROUPS: list[dict[str, Any]] = [
    _group(
        "sticker-reply",
        "表情图与视觉选图",
        "sticker",
        "essential",
        (
            "llm_chat_sticker_enabled",
            "llm_sticker_fit_enabled",
            "llm_sticker_vision_enabled",
        ),
        description="文字回复后按需附带 Repeater 表情图；视觉模型可从候选图中挑选更贴的图。",
    ),
    _group(
        "sticker-extra",
        "标签、习惯与表情库",
        "sticker",
        "essential",
        (
            "llm_sticker_label_backfill_enabled",
            "llm_sticker_habit_enabled",
            "llm_sticker_library_enabled",
            "llm_sticker_library_auto_collect",
        ),
        description="配置标签回填、表情包习惯沉淀与独立表情库；预算与细项在「调用限额」「高级设置」。",
    ),
]

STICKER_FIELD_NAMES: tuple[str, ...] = (
    "llm_chat_sticker_enabled",
    "llm_sticker_fit_enabled",
    "llm_sticker_vision_enabled",
    "llm_sticker_label_backfill_enabled",
    "llm_sticker_habit_enabled",
    "llm_sticker_library_enabled",
    "llm_sticker_library_auto_collect",
)

ADVANCED_GROUPS: list[dict[str, Any]] = [
    _group(
        "adv-session",
        "会话摘要调优",
        "advanced",
        "advanced",
        (
            "llm_session_user_storage_window",
            "llm_session_summary_cooldown_sec",
            "llm_session_summary_daily_budget",
        ),
        description="用户历史存储条数与会话摘要冷却、每日预算。",
    ),
    _group(
        "adv-memory-sediment",
        "记忆沉淀与冷却",
        "advanced",
        "advanced",
        (
            "llm_memory_auto_episode_enabled",
            "llm_memory_auto_episode_cooldown_sec",
            "llm_memory_auto_ip_cooldown_sec",
            "llm_memory_auto_person_facts_cooldown_sec",
            "llm_memory_graph_extract_on_write_group_ids",
        ),
        description="旧版逐条沉淀、各类冷却与灰度群号。",
    ),
    _group(
        "adv-memory-decay",
        "记忆衰减与命中加权",
        "advanced",
        "advanced",
        (
            "llm_memory_decay_half_life_days",
            "llm_memory_decay_min_importance",
            "llm_memory_hit_boost_enabled",
            "llm_memory_hit_boost_sec",
        ),
        description="低重要性记忆按半衰期淡出；近期被用到的记忆临时加权。",
    ),
    _group(
        "adv-affinity",
        "好感度细节",
        "advanced",
        "advanced",
        (
            "llm_relationship_affinity_delta_max",
            "llm_relationship_affinity_llm_cooldown_s",
            "llm_relationship_affinity_daily_decay_step",
            "llm_relationship_affinity_silence_threshold",
            "llm_relationship_affinity_silence_max_penalty",
        ),
        description="好感度单次变动上限、模型判定冷却、每日回落与低好感静默阈值。",
    ),
    _group(
        "adv-tools",
        "工具召回调优",
        "advanced",
        "advanced",
        (
            "llm_tools_soft_recall_min_score",
            "llm_tools_soft_recall_max_candidates",
            "llm_tools_desc_max_len",
        ),
        description="工具软召回阈值、候选数与描述截断长度。",
    ),
    _group(
        "adv-sticker-reply",
        "表情图与视觉调优",
        "advanced",
        "advanced",
        (
            "llm_chat_sticker_cooldown_sec",
            "llm_chat_sticker_max_per_hour",
            "llm_sticker_vision_candidate_count",
            "llm_sticker_vision_timeout_sec",
            "llm_sticker_vision_max_per_hour",
        ),
        description="表情图冷却与每小时上限、视觉选图候选与超时。",
    ),
    _group(
        "adv-sticker-meta",
        "标签、习惯与表情库调优",
        "advanced",
        "advanced",
        (
            "llm_sticker_label_timeout_sec",
            "llm_sticker_habit_min_count",
            "llm_sticker_habit_top_k",
            "llm_sticker_habit_backfill_days",
            "llm_sticker_library_max_items",
        ),
        description="标签超时、表情包习惯阈值与表情库容量。",
    ),
    _group(
        "adv-request",
        "调试与请求稳定性",
        "advanced",
        "advanced",
        (
            "llm_runtime_snapshot_enabled",
            "llm_reply_effect_eval_enabled",
            "llm_chat_turn_timeout_sec",
            "llm_chat_turn_max_http_attempts",
        ),
        description="保存请求快照（含提示词与正文，最多 7 天，默认关）、回复效果评分，以及超时与重试。",
    ),
    _group(
        "adv-drink",
        "酒后对话与语音",
        "advanced",
        "advanced",
        (
            "chat_enable",
            "chat_tts_enable",
            "drunk_tts_min_drunkenness",
            "drunk_tts_min_chars",
        ),
        description="酒后 RWKV 通道与酒后回复附带语音；与日常智能对话总闸独立。",
    ),
]

ADVANCED_FIELD_NAMES: tuple[str, ...] = (
    "llm_session_user_storage_window",
    "llm_session_summary_cooldown_sec",
    "llm_session_summary_daily_budget",
    "llm_memory_auto_episode_enabled",
    "llm_memory_auto_episode_cooldown_sec",
    "llm_memory_auto_ip_cooldown_sec",
    "llm_memory_auto_person_facts_cooldown_sec",
    "llm_memory_graph_extract_on_write_group_ids",
    "llm_memory_decay_half_life_days",
    "llm_memory_decay_min_importance",
    "llm_memory_hit_boost_enabled",
    "llm_memory_hit_boost_sec",
    "llm_relationship_affinity_delta_max",
    "llm_relationship_affinity_llm_cooldown_s",
    "llm_relationship_affinity_daily_decay_step",
    "llm_relationship_affinity_silence_threshold",
    "llm_relationship_affinity_silence_max_penalty",
    "llm_tools_soft_recall_min_score",
    "llm_tools_soft_recall_max_candidates",
    "llm_tools_desc_max_len",
    "llm_chat_sticker_cooldown_sec",
    "llm_chat_sticker_max_per_hour",
    "llm_sticker_vision_candidate_count",
    "llm_sticker_vision_timeout_sec",
    "llm_sticker_vision_max_per_hour",
    "llm_sticker_label_timeout_sec",
    "llm_sticker_habit_min_count",
    "llm_sticker_habit_top_k",
    "llm_sticker_habit_backfill_days",
    "llm_sticker_library_max_items",
    "llm_runtime_snapshot_enabled",
    "llm_reply_effect_eval_enabled",
    "llm_chat_turn_timeout_sec",
    "llm_chat_turn_max_http_attempts",
    "chat_enable",
    "chat_tts_enable",
    "drunk_tts_min_drunkenness",
    "drunk_tts_min_chars",
)

INTERNAL_FIELD_NAMES: tuple[str, ...] = (
    "llm_chat_enabled",
    "conversation_feature_level",
)

SESSION_PANEL_FIELDS = _flatten_groups(SESSION_GROUPS)
MEMORY_PANEL_FIELDS = _flatten_groups(MEMORY_GROUPS)

PANELS: list[dict[str, Any]] = [
    {
        "id": "session",
        "title": "会话与上下文",
        "lead": "设置连续对话保留多少消息、何时过期，以及是否生成摘要。",
        "master_field": "llm_session_enabled",
        "master_label": "启用会话",
        "disabled_hint": "已关闭多轮会话。启用后可设置保留条数、有效时间和摘要。",
        "save_only_changed": False,
        "show_application_feedback": True,
        "show_fields_when_master_off": False,
        "gateway_group_id": "",
        "field_names": list(SESSION_PANEL_FIELDS),
        "groups": SESSION_GROUPS,
    },
    {
        "id": "memory",
        "title": "记忆与向量",
        "lead": "向量检索可按意思找回记忆。自动记录和人物关系可分别开启；冷却、衰减等细项在「高级设置」。",
        "master_field": "llm_memory_rag_enabled",
        "master_label": "回复时参考记忆",
        "disabled_hint": "回复时不会通过这项设置检索记忆；已保存的记忆不会删除。",
        "save_only_changed": True,
        "show_application_feedback": True,
        "show_fields_when_master_off": True,
        "gateway_group_id": "vector",
        "field_names": list(MEMORY_PANEL_FIELDS),
        "groups": MEMORY_GROUPS,
    },
    {
        "id": "budget",
        "title": "调用限额",
        "lead": "设置每日调用次数、Token、单次上下文长度与各功能任务预算；这里不设金额上限。",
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
        "title": "联网搜索",
        "lead": "选择主用搜索服务与失败回退顺序，并按服务填写密钥；未配置的服务会被跳过。",
        "master_field": "",
        "master_label": "",
        "disabled_hint": "",
        "save_only_changed": True,
        "show_application_feedback": True,
        "show_fields_when_master_off": False,
        "gateway_group_id": "",
        "field_names": list(SEARCH_FIELD_NAMES),
        "groups": [
            *SEARCH_GROUPS,
        ],
    },
    {
        "id": "tools",
        "title": "对话工具策略",
        "lead": "配置工具开关、筛选、最大轮数、黑名单与调用预算；MCP 服务器在「MCP 服务器」页签维护。",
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
        "lead": "表情图跟随、视觉选图、标签回填、表情包习惯与独立表情库；细项调优在「高级设置」。",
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
        "id": "advanced",
        "title": "高级设置",
        "lead": "以下为运维、调试与专家调优选项，日常无需修改；也可直接编辑原始 TOML。",
        "master_field": "",
        "master_label": "",
        "disabled_hint": "",
        "save_only_changed": True,
        "show_application_feedback": True,
        "show_fields_when_master_off": False,
        "gateway_group_id": "",
        "field_names": list(ADVANCED_FIELD_NAMES),
        "groups": ADVANCED_GROUPS,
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
    *[
        {"field": name, "depends_on": {"llm_speak_ambient_enabled": "true"}, "effect": "disable"}
        for name in (
            "llm_ambient_turn_window",
            "llm_plan_checkin_enabled",
            "llm_speak_ambient_rate",
            "llm_speak_ambient_min_score",
            "llm_speak_ambient_cooldown_sec",
            "llm_speak_ambient_budget_limit",
            "llm_speak_ambient_budget_window_sec",
        )
    ],
    {
        "field": "llm_ambient_turn_idle_sec",
        "depends_on": {"llm_speak_ambient_enabled": "true", "llm_ambient_turn_window": "true"},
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

"""控制台 OpenAPI response_model（codegen 第二波）。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class _ApiOkResponse[T](BaseModel):
    ok: Literal[True] = True
    data: T
    error: None = None


class ApiErrResponse(BaseModel):
    ok: Literal[False] = False
    error: str = ""
    data: Any = None


class McpServerStatusData(BaseModel):
    id: str
    enabled: bool = True
    transport: str
    command: list[str]
    url: str
    enabled_tools: list[str]


class McpRegistrationStatusData(BaseModel):
    server_toggle_supported: bool
    server_probe_supported: bool
    servers: list[McpServerStatusData]
    registered_tool_names: list[str]
    registered_count: int
    errors: list[dict[str, str]]
    sessions: list[dict[str, Any]]


class LlmToolsCatalogPolicyData(BaseModel):
    model_config = ConfigDict(extra="allow")

    mcp: McpRegistrationStatusData


class LlmToolsCatalogItemData(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str


class LlmToolsCatalogData(BaseModel):
    model_config = ConfigDict(extra="allow")

    items: list[LlmToolsCatalogItemData]
    count: int
    policy: LlmToolsCatalogPolicyData
    overrides: dict[str, Any]


class PluginCatalogMetadata(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str | None
    description: str = ""
    usage: str = ""
    extra: Any = None
    type: str = ""


class PluginCatalogRow(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str
    nb_plugin_name: str
    module: str
    resolved_plugin_id: str
    resolved_module: str
    metadata: PluginCatalogMetadata | None
    load_role: str
    loaded_in_process: bool
    has_config: bool
    configurable: bool
    help_visible: bool
    help_ignored: bool
    help_hidden: bool
    globally_disabled: bool
    global_disable_protected: bool
    plugin_source: str
    plugin_source_dir: str | None
    plugin_version: str | None
    extra_package: str | None
    uninstallable: bool
    uninstall_kind: str | None
    uninstall_target: str | None
    deps_missing: list[str]
    avatar: str | None
    icon: str | None
    cover: str | None
    catalog_process_role: str
    expected_in_catalog_process: bool


class InstanceBotRow(BaseModel):
    model_config = ConfigDict(extra="allow")

    connection_key: str
    self_id: str
    adapter: str
    connected_at_unix: int | None = None
    ws_port: int | None = None
    shard_id: int | None = None
    nickname: str | None = None
    online: bool | None = None


class AccountPersonaProfileData(BaseModel):
    model_config = ConfigDict(extra="allow")

    energy: float
    warmth: float
    mischief: float
    restraint: float
    source: Literal["derived", "manual", "legacy_migrated"]


class BotConfigPublicData(BaseModel):
    model_config = ConfigDict(extra="allow")

    account: int
    admins: list[int]
    auto_accept_friend: bool
    auto_accept_group: bool
    security: bool
    taken_name: dict[str, int]
    drunk: dict[str, float]
    disabled_plugins: list[str]
    community_roster_show_qq: bool
    persona: dict[str, Any] | None
    account_profile_effective: AccountPersonaProfileData
    group_style_enabled: bool


class ProtocolAccountSnapshot(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str | None = None
    qq: str | None = None
    display_name: str | None = None
    webui_port: int | str | None = None
    ws_url: str | None = None


class PallasProtocolSnapshot(BaseModel):
    model_config = ConfigDict(extra="allow")

    plugin: str
    webui_enabled: bool
    webui_path: str
    console_auth_configured: bool
    accounts: list[ProtocolAccountSnapshot]


class ProtocolExtensionStatusData(BaseModel):
    model_config = ConfigDict(extra="allow")

    installed: bool
    package: str
    uv_extra: str | None
    install_cli: str | None
    activation_policy: str | None
    repository_url: str | None


class InstanceBotProfileData(BaseModel):
    model_config = ConfigDict(extra="allow")

    nickname: str | None = None
    user_id: int | None = None
    connection_key: str | None = None
    adapter: str | None = None
    shard_id: int | None = None


class InstancesData(BaseModel):
    model_config = ConfigDict(extra="allow")

    nonebot_bots: list[InstanceBotRow]
    db_bot_configs: list[BotConfigPublicData]
    pallas_protocol: PallasProtocolSnapshot | None
    protocol_extension: ProtocolExtensionStatusData
    bot_profiles: dict[str, InstanceBotProfileData]
    napcat: PallasProtocolSnapshot | None = None


class ConsoleSetupStatusData(BaseModel):
    auth_configured: bool
    setup_completed: bool
    default_password_active: bool
    requires_setup: bool
    first_completed_at: str | None = None
    updated_at: str | None = None


class ConsoleLoginChangeData(BaseModel):
    message: str


class LlmHealthProviderRow(BaseModel):
    id: str
    kind: str = ""
    enabled: bool = False
    configured: bool = False
    reachable: bool | None = None
    health_state: str | None = None
    circuit_state: str | None = None


class LlmHealthSummaryData(BaseModel):
    health_state: str | None = None
    degraded_state: str | None = None
    circuit_state: str | None = None
    recent_failure_class: str | None = None
    consecutive_failures: int | None = None
    provider_status: list[LlmHealthProviderRow] = Field(default_factory=list)


class LlmImageHealthData(BaseModel):
    circuit_state: str | None = None
    consecutive_failures: int | None = None
    recent_failure_class: str | None = None
    health_state: str | None = None
    degraded_state: str | None = None


class LlmTtsHealthData(BaseModel):
    capability: str | None = None
    health_state: str | None = None
    degraded_state: str | None = None
    circuit_state: str | None = None
    celery_enabled: bool | None = None


class LlmMediaTaskCapabilityRow(BaseModel):
    capability: str
    queue_depth: int = 0
    active_tasks: int = 0
    health_state: str | None = None


class LlmMediaTasksHealthData(BaseModel):
    queue_depth: int = 0
    active_tasks: int = 0
    total_tasks: int = 0
    health_state: str | None = None
    degraded_state: str | None = None
    circuit_state: str | None = None
    recent_failure_class: str | None = None
    capabilities: list[LlmMediaTaskCapabilityRow] = Field(default_factory=list)


class AiServiceHealthProbeData(BaseModel):
    ok: bool
    url: str = ""
    status_code: int | None = None
    error: str = ""


class LlmRuntimeOverviewHealthData(BaseModel):
    ok: bool
    url: str = ""
    status_code: int | None = None
    error: str = ""
    llm_runtime_detail: str | None = None
    llm_health: LlmHealthSummaryData | None = None
    llm_circuit: dict[str, Any] | None = None
    image_health: LlmImageHealthData | None = None
    draw_runtime_mode: str | None = None
    tts_health: LlmTtsHealthData | None = None
    media_tasks: LlmMediaTasksHealthData | None = None
    ai_service: AiServiceHealthProbeData | None = None
    submit_gate: dict[str, Any] | None = None


class LlmRuntimeOverviewData(BaseModel):
    health: LlmRuntimeOverviewHealthData
    model_admin: dict[str, Any] = Field(default_factory=dict)
    task_stats: dict[str, Any] = Field(default_factory=dict)
    conversation_kernel: dict[str, Any] = Field(default_factory=dict)
    task_routing_preview: dict[str, Any] = Field(default_factory=dict)


class LlmProviderTestData(BaseModel):
    ok: bool
    provider_id: str = ""
    model: str = ""
    latency_ms: float | None = None
    error: str = ""
    detail: str = ""


class LlmProvidersConfigData(BaseModel):
    model_config = ConfigDict(extra="allow")

    providers: list[dict[str, Any]] = Field(default_factory=list)
    routing: dict[str, Any] = Field(default_factory=dict)
    provider_status: list[dict[str, Any]] = Field(default_factory=list)


class ServiceGatewaysConnectivityCheckData(BaseModel):
    ok: bool
    results: list[dict[str, Any]] = Field(default_factory=list)
    lines: list[str] = Field(default_factory=list)


class AiExtensionTestData(BaseModel):
    model_config = ConfigDict(extra="allow")

    ok: bool
    status_code: int | None = None
    health_url: str = ""
    tried_urls: list[str] = Field(default_factory=list)
    error: str | None = None
    media_tasks: dict[str, Any] | None = None
    llm_detail: str | None = None
    image_circuit: dict[str, Any] | None = None
    llm_health: dict[str, Any] | None = None
    tts_health: dict[str, Any] | None = None


class LogEntryData(BaseModel):
    id: int
    time: str = ""
    level: str = "info"
    scope: str = ""
    message: str = ""
    facet: str | None = None


class LogsData(BaseModel):
    lines: list[str] = Field(default_factory=list)
    entries: list[LogEntryData] = Field(default_factory=list)
    max: int = 0
    scope: str | None = None
    source: str | None = None
    sharded_logs: bool = False
    log_sources: list[str] = Field(default_factory=list)


class PluginGovernanceCommandData(BaseModel):
    model_config = ConfigDict(extra="allow")

    command_id: str
    label: str
    trigger_condition: str | None = None
    default_level: str | None = None
    effective_level: str | None = None
    default_cd_sec: int | None = None
    effective_cd_sec: int | None = None


class PluginGovernanceMenuItemData(BaseModel):
    model_config = ConfigDict(extra="allow")

    func: Any = None
    group: Any = None
    trigger_method: Any = None
    trigger_scene: Any = None
    trigger_condition: Any = None
    brief_des: Any = None
    detail_des: Any = None
    command_permission: Any = None
    command_permissions: Any = None


class PluginGovernanceRuntimeData(BaseModel):
    model_config = ConfigDict(extra="allow")

    global_disable: bool
    global_disable_revision: str
    help_hidden: bool
    global_disable_protected: bool
    help_ignored: bool


class PluginCommandPermLevelData(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    label: str


class PluginCommandPermCommandData(BaseModel):
    model_config = ConfigDict(extra="allow")

    command_id: str
    label: str
    default_level: str
    effective_level: str
    trigger_condition: str | None = None


class PluginCommandPermPluginData(BaseModel):
    model_config = ConfigDict(extra="allow")

    plugin: str
    title: str
    commands: list[PluginCommandPermCommandData]


class PluginCommandPermUiData(BaseModel):
    model_config = ConfigDict(extra="allow")

    levels: list[PluginCommandPermLevelData]
    plugins: list[PluginCommandPermPluginData]


class PluginCommandLimitCommandData(BaseModel):
    model_config = ConfigDict(extra="allow")

    command_id: str
    label: str
    default_cd_sec: int
    effective_cd_sec: int
    trigger_condition: str | None = None


class PluginCommandLimitPluginData(BaseModel):
    model_config = ConfigDict(extra="allow")

    plugin: str
    title: str
    commands: list[PluginCommandLimitCommandData]


class PluginCommandLimitsUiData(BaseModel):
    model_config = ConfigDict(extra="allow")

    plugins: list[PluginCommandLimitPluginData]


class PluginGovernanceData(BaseModel):
    model_config = ConfigDict(extra="allow")

    plugin: str
    title: str
    commands: list[PluginGovernanceCommandData]
    menu_items: list[PluginGovernanceMenuItemData]
    runtime: PluginGovernanceRuntimeData
    perm_ui_filtered: PluginCommandPermUiData
    limits_ui_filtered: PluginCommandLimitsUiData
    blocked_user_ids: list[int]
    reload_policy: str | None
    activation_policy: str | None


class PluginGovernanceUpdateRuntimeData(BaseModel):
    global_disable: bool
    global_disable_revision: str
    help_hidden: bool


class PluginGovernanceUpdateData(BaseModel):
    model_config = ConfigDict(extra="allow")

    plugin: str
    command_permission_overrides: dict[str, str]
    command_limit_overrides: dict[str, int]
    blocked_user_ids: list[int]
    runtime: PluginGovernanceUpdateRuntimeData


class PluginGovernanceBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    command_permission_overrides: dict[str, str] = Field(default_factory=dict)
    command_limit_overrides: dict[str, int] = Field(default_factory=dict)
    global_disable: bool = False
    global_disable_revision: str | None = None
    help_hidden: bool = False
    blocked_user_ids: list[int] = Field(default_factory=list)


class PluginConfigFieldData(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str
    kind: str
    required: bool
    description: str
    env_key: str
    default: Any
    current: Any
    ui_group: Any = None
    ui_order: Any = None
    ui_hidden: Any = None
    ui_tier: Any = None
    ui_surface: Any = None
    ui_depends_on: dict[str, str] | None = None
    ui_widget: Any = None
    ui_gateway: dict[str, Any] | None = None
    value_source: str | None = None
    impact: str | None = None


class PluginConfigFieldGroupData(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    title: str
    field_names: list[str]
    description: str = ""
    area: str = ""
    tier: str = ""
    anchor_id: str = ""


class LlmUiPanelData(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    title: str
    lead: str = ""
    master_field: str = ""
    master_label: str = ""
    disabled_hint: str = ""
    save_only_changed: bool = False
    show_application_feedback: bool = False
    show_fields_when_master_off: bool = False
    gateway_group_id: str = ""
    field_names: list[str] = Field(default_factory=list)
    groups: list[PluginConfigFieldGroupData] = Field(default_factory=list)


class LlmUiDependencyData(BaseModel):
    field: str
    depends_on: dict[str, str] = Field(default_factory=dict)
    effect: Literal["disable", "hide"] = "disable"


class LlmUiStrategyAreaData(BaseModel):
    id: str
    label: str


class LlmUiPresetData(BaseModel):
    id: str
    panel: str = ""
    group: str = ""
    label: str
    description: str = ""
    values: dict[str, str] = Field(default_factory=dict)


class LlmUiData(BaseModel):
    strategy_areas: list[LlmUiStrategyAreaData] = Field(default_factory=list)
    strategy_groups: list[PluginConfigFieldGroupData] = Field(default_factory=list)
    panels: list[LlmUiPanelData] = Field(default_factory=list)
    media_fields: list[str] = Field(default_factory=list)
    tools_fields: list[str] = Field(default_factory=list)
    hidden_fields: list[str] = Field(default_factory=list)
    field_dependencies: list[LlmUiDependencyData] = Field(default_factory=list)
    presets: list[LlmUiPresetData] = Field(default_factory=list)


class PluginConfigUnexpectedKeyData(BaseModel):
    env_key: str
    value_preview: str


class ConfigSearchField(BaseModel):
    scope: str
    source: str
    source_label: str
    name: str
    label: str
    description: str
    env_key: str
    group: str = ""
    surface: str = ""
    anchor: str = ""


class ConfigSearchIndexData(BaseModel):
    fields: list[ConfigSearchField]
    complete: bool


class PluginConfigData(BaseModel):
    """插件 / 通用配置表单载荷。须声明 field_groups 等扩展键，否则 GET 的 response_model 会剥掉分组。"""

    model_config = ConfigDict(extra="allow")

    plugin: str
    revision: str | None = None
    module: str = ""
    fields: list[PluginConfigFieldData]
    unexpected_keys: list[PluginConfigUnexpectedKeyData] = Field(default_factory=list)
    field_groups: list[PluginConfigFieldGroupData] = Field(default_factory=list)
    llm_ui: LlmUiData | None = None
    hot_reload: bool | None = None
    gateway_editor: bool | None = None
    supports_connectivity_check: bool | None = None
    llm_model_admin: bool | None = None
    dev_mode_hot_reload: bool | None = None
    command_perm_ui: PluginCommandPermUiData | None = None
    command_limits_ui: PluginCommandLimitsUiData | None = None


class ConfigApplicationData(BaseModel):
    saved: Literal[True]
    runtime_status: Literal["applied", "restart_required", "reload_failed", "unknown"]
    message: str


class CommonConfigApplyData(PluginConfigData):
    application: ConfigApplicationData


class PluginConfigApplyData(PluginConfigData):
    application: ConfigApplicationData


PluginConfigSection = Literal[
    "plugin_config",
    "command_start",
    "message_scrub",
    "ingress_fanout",
    "ingress_dispatch",
    "mail",
    "control_plane",
    "corpus_federation",
]


class PluginConfigApplyErrorDetail(BaseModel):
    code: Literal["PLUGIN_CONFIG_PARTIAL_SAVE"]
    save_state: Literal["partial", "unknown"]
    write_state: Literal["partial", "written", "unknown"]
    saved_sections: list[PluginConfigSection]
    failed_section: PluginConfigSection | Literal["unknown"]
    message: str


class PluginConfigApplyErrorResponse(BaseModel):
    ok: Literal[False] = False
    error: str
    detail: PluginConfigApplyErrorDetail


class PluginConfigRawUnsupportedDetail(BaseModel):
    code: Literal["PLUGIN_CONFIG_RAW_UNSUPPORTED"]
    message: str


class PluginConfigRawUnsupportedResponse(BaseModel):
    ok: Literal[False] = False
    error: str
    detail: PluginConfigRawUnsupportedDetail


class LlmOpsConfigData(BaseModel):
    model_config = ConfigDict(extra="allow")

    application: ConfigApplicationData


def plugin_config_response(value: dict[str, Any]) -> dict[str, Any]:
    """Keep legacy top-level defaults without serializing open nested rows."""
    return {
        "ok": True,
        "error": None,
        "data": {
            "module": "",
            "fields": [],
            "unexpected_keys": [],
            "field_groups": [],
            "llm_ui": None,
            "hot_reload": None,
            "gateway_editor": None,
            "supports_connectivity_check": None,
            "llm_model_admin": None,
            "dev_mode_hot_reload": None,
            "command_perm_ui": None,
            "command_limits_ui": None,
            **value,
        },
    }


class PluginConfigRawData(BaseModel):
    toml: str = ""
    revision: str | None = None


class PluginConfigChange(BaseModel):
    field: str
    label: str
    hidden: bool
    before: str | None = None
    after: str | None = None
    groups: list[str] = Field(default_factory=list)


class PluginConfigBatch(BaseModel):
    id: str
    plugin: str
    actor: str
    at: float
    changes: list[PluginConfigChange]


class ShardObservabilityData(BaseModel):
    model_config = ConfigDict(extra="allow")

    sharded: bool = False
    ingress_cluster: dict[str, Any] | None = None
    ingress_process: dict[str, Any] | None = None
    repeater_ingress_cluster: dict[str, Any] | None = None
    repeater_ingress_process: dict[str, Any] | None = None
    coord_pending_live: dict[str, Any] | None = None
    workers: list[dict[str, Any]] = Field(default_factory=list)
    pg_pool: dict[str, Any] | None = None


class SystemRestartAvailabilityData(BaseModel):
    model_config = ConfigDict(extra="allow")

    restart_available: bool = False
    deployment_mode: str = ""


class RepeaterLaneActivity(BaseModel):
    attempts: int
    slow: int
    timeouts: int
    wait_ms: int
    held_ms: int
    in_use: int | None = None
    limit: int | None = None
    top_waiter: str | None = None
    top_holder: str | None = None


class RepeaterStep(BaseModel):
    stage: str
    ms: float
    end_ms: float
    reason: str


class RepeaterTriggerPreview(BaseModel):
    text: str
    remaining_ms: int
    reply_text: str | None = None


class RepeaterTimeline(BaseModel):
    group_id: int
    bot_id: int
    user_id: int | None = None
    message_id: int
    at: float
    total_ms: float
    complete_origin: bool
    steps: list[RepeaterStep]
    outcome: str
    learn: str | None
    learn_ms: float | None
    trigger_preview: RepeaterTriggerPreview | None = None


class RepeaterLatency(BaseModel):
    count: int
    p50: float
    p95: float
    p99: float


class RepeaterOfflineSample(BaseModel):
    messages: int
    hits: int
    repeats: int
    replay: list[int]
    limited: bool


class RepeaterGroupReport(BaseModel):
    messages: int
    branches: int
    answered: int
    sent: int
    answers: int
    cross: int
    repeat: int
    unclassified: int
    learned: int
    proactive: int
    archived: int
    reasons: dict[str, int]
    lookups: int
    hits: int
    sample_count: int
    selected_count: int
    replay: list[int]
    retained: list[int]
    duplicates: list[int]
    references: list[int]
    since: float | None
    offline: RepeaterOfflineSample | None = None


class RepeaterMetricsData(BaseModel):
    recent: list[RepeaterTimeline]
    latency: dict[str, RepeaterLatency]
    day_key: str
    group_messages: int
    counters: dict[str, int]
    timings: dict[str, float]
    lanes: dict[str, RepeaterLaneActivity]


class RepeaterMessagePreview(BaseModel):
    source: str | None
    delivered: list[str | None]
    more: bool
    remaining_ms: int


class RepeaterArchiveSearch(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    keyword: str = Field(default="", max_length=128)
    message_id: int | None = None
    bot_id: int | None = Field(default=None, gt=0)
    group_id: int | None = Field(default=None, gt=0)
    offset: int = Field(default=0, ge=0, le=2**63 - 1)
    limit: int = Field(default=50, ge=1, le=100)


class RepeaterArchiveSearchData(BaseModel):
    archive_enabled: bool
    recent: list[RepeaterTimeline]
    has_more: bool
    max_records: int
    max_bytes: int


class RepeaterTraceData(BaseModel):
    stages: dict[str, str]
    timeline: RepeaterTimeline | None = None
    preview_enabled: bool = False
    archived: bool = False
    message_preview: RepeaterMessagePreview | None = None


class IngressDispatchHotpath(BaseModel):
    model_config = ConfigDict(extra="allow")

    repeater_event_gate_ms_p95: float | None = None
    repeater_scrub_ms_p95: float | None = None
    repeater_prepare_ms_p95: float | None = None
    repeater_answer_ms_p95: float | None = None
    repeater_cooldown_ms_p95: float | None = None


class IngressDispatchConversationScheduler(BaseModel):
    model_config = ConfigDict(extra="allow")

    enabled: bool = False
    pending: int = 0
    pending_peak: int = 0
    active: int = 0
    active_peak: int = 0
    wait_ms_p95: float | None = None
    run_ms_p95: float | None = None
    passive_repeater_pending: int = 0
    passive_repeater_active: int = 0
    passive_repeater_run_ms_p95: float | None = None
    passive_repeater_active_oldest_ms: float | None = None
    passive_llm_pending: int = 0
    passive_llm_active: int = 0
    passive_llm_run_ms_p95: float | None = None
    passive_llm_active_oldest_ms: float | None = None


class IngressDispatchData(BaseModel):
    model_config = ConfigDict(extra="allow")

    sharded: bool = False
    workers: list[dict[str, Any]] = Field(default_factory=list)
    hotpath: IngressDispatchHotpath = Field(default_factory=IngressDispatchHotpath)
    conversation_scheduler: IngressDispatchConversationScheduler = Field(
        default_factory=IngressDispatchConversationScheduler,
    )


class IngressDispatchHistoryPoint(BaseModel):
    at: int
    ingress_p95_ms: float
    ingress_full_p95_ms: float = 0.0
    scheduler_wait_p95_ms: float
    scheduler_run_p95_ms: float = 0.0
    scheduler_pending: int
    scheduler_active: int
    scheduler_capacity: int
    scheduler_backpressure_waits: int = 0
    scheduler_per_key_backpressure_waits: int = 0
    passive_repeater_pending: int = 0
    passive_repeater_active: int = 0
    passive_llm_pending: int = 0
    passive_llm_active: int = 0
    send_queue_depth: int = 0
    send_queue_capacity: int = 0
    pg_pool_utilization: float = 0.0
    work_pending: int
    work_leased: int
    group_messages: int
    learn_enqueued: int
    learn_persisted: int
    work_completed: int


class IngressDispatchHistoryData(BaseModel):
    retention_sec: int
    bucket_sec: int
    points: list[IngressDispatchHistoryPoint] = Field(default_factory=list)


class McpProbeToolData(BaseModel):
    name: str
    enabled: bool
    read_only_hint: bool


class McpProbeResultData(BaseModel):
    server_id: str
    transport: str
    server_enabled: bool | None
    ok: bool
    error_code: str
    tools: list[McpProbeToolData]
    truncated: bool
    elapsed_ms: int

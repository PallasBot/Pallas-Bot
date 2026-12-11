# 通用配置

WebUI「通用配置」各段通过统一 REST 暴露；段定义在 `pallas/console/webui/env_sections.py`。侧栏 **AI 配置**（Provider / 媒体连接）另有专用页面与接口，不全部落在下列 `section_id` 里。

| 方法 | 路径 | 写 | 说明 |
| --- | --- | --- | --- |
| GET | `/common-config/sections` | | 兼容路由；当前后端返回空列表 |
| GET | `/common-config/{section_id}` | | 段内字段与当前值 |
| PUT | `/common-config/{section_id}` | 是 | Body `{"values": {...}}` |
| GET/PUT | `/common-config/{section_id}/raw` | PUT | 支持 Raw 的段提供 TOML 读写；保存使用相同生效状态契约 |
| POST | `/common-config/service_gateways/connectivity-check` | 是 | 服务网关草稿连通性探测 |
| GET | `/common-config/llm/runtime-overview` | | 聚合 AI health、模型、任务统计、conversation kernel |

## 常见 `section_id`

| ID | 用途 |
| --- | --- |
| `cmd_perm` | 命令权限 |
| `control_plane` | 联邦控制 |
| `corpus_federation` | 语料联邦 |
| `ingress_fanout` | 入站全员同响命令 |
| `ingress_dispatch` | 入站调度运行时 |
| `repeater_learn` | 复读后台学习 |
| `message_scrub` | 消息审查 |
| `service_gateways` | 画画 / MAA / 点歌等网关 URL |
| `pallas_webui` / `help` | 对应插件控制台子集 |

在线统计已迁至插件页 **`pb_stats`**（旧段 ID `community_stats` 在前端会重定向）。见 [在线统计与社区主站](/common/community_stats)。

## 保存结果与生效状态

上述 section JSON / Raw PUT 成功时，`data` 会附加：

```json
{
  "application": {
    "saved": true,
    "runtime_status": "unknown",
    "message": "配置已保存，但无法确认完整运行态已更新。"
  }
}
```

- `saved: true` 仅表示配置已落盘；运行态失败不会撤销已保存值。
- `runtime_status` 为 `applied`、`restart_required`、`reload_failed` 或 `unknown`。只有能直接确认该次改动的完整应用范围时才返回 `applied`；缓存失效或回调正常本身不够。
- `restart_required` 仅用于字段说明明确要求重启的配置。
- 已观察到热载步骤抛错时返回 `reload_failed`，不会把失败折叠为保存成功；未能确认完整结果时返回 `unknown`。
- 校验或落盘失败仍返回非 2xx，不包含 `application`。
- GET 响应不含 `application`。旧客户端可忽略新增字段。

### Section 保存映射与生效覆盖

各 section 的字段到环境键映射由 `env_sections.py` 中的 `field_to_env` 或专用段映射负责；表单只提交该映射所覆盖的字段。运行态状态描述的是下表所列范围，不代表外部服务健康或所有 Bot 分片都已同步。

| section_id | 映射 / 保存实现 | 保存后的已知动作与状态边界 |
| --- | --- | --- |
| `llm` | `LlmWebuiConfig` → `field_to_env` | 清 LLM 配置缓存；MCP、媒体 URL 等字段还会执行专用同步。由于未对所有下游消费者做完整读回，正常返回为 `unknown`；观察到步骤异常为 `reload_failed`。 |
| `ingress_dispatch` | `IngressDispatchRuntimeConfig` → `field_to_env` | 清调度、lane、route-index 缓存并设置 gate 告警阈值。仅当 patch **只有** `gate_queue_warn_ms`、运行时 getter 读回匹配且未启用分片时为 `applied`；分片、混合或其它 patch 为 `unknown`。 |
| `ingress_fanout` | `IngressFanoutConfig.greeting_fanout_texts` → `PALLAS_INGRESS_FANOUT_GREETING` | 清配置缓存；这不足以确认所有进程的完整运行态，故为 `unknown`。 |
| `message_scrub` | `MessageScrubConfig` → `field_to_env` | 刷新审查配置、本地词库及远程审查缓存；未完整核验所有调用路径，故为 `unknown`；刷新抛错为 `reload_failed`。 |
| `mail` | `SmtpConfig` → `PALLAS_SMTP_*` | 调用插件配置 reload hook；hook 不等于所有邮件发送者已采用新值，故为 `unknown`；抛错为 `reload_failed`。 |
| `command_start` | `CommandStartConfig.command_start` → `COMMAND_START` | 命令 Trie 在启动加载插件时注册；保存后需重启 Bot，返回 `restart_required`。 |
| `log_level` | `LogLevelConfig.log_level` → `LOG_LEVEL` | 清配置缓存并调用日志级别重应用；内部存在 best-effort 操作，未做完整运行态读回，故为 `unknown`；外层步骤抛错为 `reload_failed`。 |
| `arknights_kb` | `ArknightsKbConfig` → `field_to_env` | 普通字段无法由保存响应确认完整下游生效，返回 `unknown`；`prts_corpus_cache_max_mb`、`prts_corpus_query_max_mb` 的字段说明要求重启 Bot/MCP，返回 `restart_required`。 |
| `control_plane` | 专用 `control_plane_section.py` 映射 | 清相关缓存并刷新 bootstrap；刷新可能异步排队，成功排队不等于完成，故为 `unknown`；观察到异常为 `reload_failed`。 |
| `corpus_federation` | 专用 `corpus_federation_section.py` 映射 | 清缓存并调度查询、预取、回填等后续动作；异步结果未被本接口等待确认，故为 `unknown`；任一步骤抛错为 `reload_failed`。 |
| `service_gateways` | 专用 gateway payload；保存委托 `apply_plugin_config_patch` | 其运行态结果由独立插件配置链处理，通用段无法确认，故为 `unknown`。连通性探测是草稿 POST，不保存配置。 |

`/common-config/llm/session` 和 `/common-config/llm/memory` 是独立表单路由，但 PUT 复用 `apply_webui_env_section_patch("llm", ...)`，响应也返回同一 `data.application`。

### 不共享本状态闭环的保存入口

- 插件表单与 Raw：`PUT /plugins/{plugin_name}/config`、`/config/raw` 走 `plugin_api.apply_plugin_config_patch`，有独立的保存、reload hook 和元数据刷新逻辑；本次状态契约不覆盖该入口。`pb_core` 插件保存会委托若干 section helper，但聚合响应目前不转发 section 生效状态，也不属于上述 common-config PUT 契约。
- LLM Provider、local routing、模型管理及媒体默认值的主写入走各自专用接口与存储/运行时操作，例如 `/common-config/llm/providers`、`/local-routing`、`/model-admin`、`/media-models/*`；不共享通用 section 保存链，本契约不覆盖。
- Provider ID 重命名在主配置引用匹配时会额外调用 `apply_webui_env_section_patch("llm", ...)` 更新 Embedding Provider ID，但该 route 的响应仍是专用 rename 结果，不转发 `data.application`。
- Persona 等专用配置接口同样有各自的保存实现，不应从 common-config 状态推断其生效情况。

## `service_gateways/connectivity-check` 返回要点

该接口返回：

- `lines`: 面向文本展示的探测摘要
- `results`: 结构化探测结果数组

其中 `results[*]` 目前至少可能包含以下运行时契约字段：

- `runtime_state`
- `runtime_detail`
- `capability_id`
- `capability_group`
- `runtime_type`
- `failure_class`
- `health_state`
- `circuit_state`
- `consecutive_failures`
- `recent_failure_class`
- `queue_load_hint`

说明：

- `capability_*` / `runtime_type` 对齐 AI runtime capability 规格，用于稳定标识能力身份。
- `failure_class` / `health_state` / `circuit_state` 对齐统一运行时词汇，供 WebUI、日志与后续 AI 仓契约共用。
- 不同探测项可按能力成熟度返回字段子集；缺失字段表示当前探测源尚未提供，而非协议保留不用。

## `llm/runtime-overview` 返回要点

该接口聚合现有只读接口，供单页大盘直接消费，主要字段：

- `health`
  - `ok` / `url` / `status_code` / `error`
  - `llm_runtime_detail`
  - `llm_health`
  - `image_health`
  - `tts_health`
  - `media_tasks`
- `model_admin`
- `task_stats`
- `conversation_kernel`

注意：

- 这是**聚合视图**，不是新的状态机事实源。
- 各子字段仍沿用 AI runtime 既有健康语义，如 `health_state`、`circuit_state`、`degraded_state`。

## 媒体权重与模型管理

Bot 代理 AI Runtime（需媒体服务可达）：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/common-config/llm/media-assets/status` | 资源包就绪 / 大小 / download_allowed / delete_allowed |
| POST | `/common-config/llm/media-assets/download` | Body 可选 `{ "assets": ["tts", ...] }`；缺省下全部缺失 |
| POST | `/common-config/llm/media-assets/delete` | Body `{ "assets": [...] }`（仅源码可写） |
| GET | `/common-config/llm/media-assets/download/jobs/{job_id}` | 下载任务进度 |
| GET | `/common-config/llm/media-models/sing/speakers` | 说话人清单 |
| GET | `/common-config/llm/media-models/sing/backends` | SVC backend 清单与 preferred |
| PUT | `/common-config/llm/media-models/sing/defaults` | `{ "default_speaker" }` 和/或 `{ "preferred_backend" }`（空串=自动 fallback） |
| GET | `/common-config/llm/media-models/tts/voices` | TTS 参考音频清单 |
| GET/PUT | `/common-config/llm/media-models/tts/defaults` | `ref_audio_path` / `prompt_text` 等 |
| GET/PUT | `/common-config/llm/media-models/tts/translator` | TTS 中翻日开关、后端与密钥（secret GET 脱敏） |

WebUI「能力包」页消费上述接口。默认配置落在 AI 侧 `data/media_models.json`。

## 前端对应

- `fetchCommonConfigSections`、`fetchCommonConfigSection`、`putCommonConfigSection`
- `postServiceGatewaysConnectivityCheck`

实现：`common_config_api.py` + `llm_product_api.py`（LLM runtime overview）+ `env_sections.py`；网关探测 `pallas/product/service_gateways/`、`service_gateways_section.py`。

`GET /common-config/llm/runtime-overview` 中的 conversation kernel 反映 Bot 内 Provider 路径；媒体相关子字段依赖 AI Runtime 可达，与普通聊天是否可用无关。

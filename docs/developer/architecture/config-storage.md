# 配置存储

本页说明运行时配置的事实源、合并顺序与读取入口。写插件配置页时先读 [配置与 WebUI](/developer/plugin-development/config-and-webui)；运维排障见 [配置参考](/maintainer/reference/config)。

日常开发只需记住：启动层在 `pallas.toml`，运行态最高优先级在 `webui.json`，代码通过统一读取 API 取值，不要把 `os.environ` 当终值。

## 事实源

| 路径 | 角色 | Git |
| --- | --- | --- |
| `config/pallas.example.toml` | 示例与注释 | 跟踪 |
| `config/pallas.toml` | 启动 / 基础设施（`[bootstrap]` / `[env]`） | **忽略** |
| `.env` / `.env.{ENVIRONMENT}` | 遗留只读合并；nb/pip 插件项 | 可选保留 |
| `data/pallas_config/webui.json` | 运行态最高优先级（插件页、通用段） | 随 `data/` 部署 |
| `data/pallas_config/sharing_groups.json` | 互通组动态配置（组名、成员群号、能力开关、revision） | 随 `data/` 部署 |
| `data/pallas_config/jargon.json` | 群黑话词条、释义、证据与审核状态 | 随 `data/` 部署 |
| `config/pallas.webui.export.toml` | 保存时自动生成的只读 TOML 快照 | **忽略**（勿手改） |
| `local/plugins/` | 站点自有插件（`extra_plugin_dirs`） | 跟踪 `.gitkeep` |

遗留 `.env` 仍可只读合并，优先级低于 `webui.json`；WebUI 保存不再写入 `.env`。

## 合并顺序

```text
pallas.toml  →  .env / .env.{ENVIRONMENT}  →  webui.json
```

后者覆盖前者。代码不得假设某一单文件为终值。

读取：`merged_repo_settings_upper()` / `repo_env_raw_value()`（磁盘优先于 `os.environ`）。

黑名单状态分别保存在 `user_config` / `group_config`；拉黑、解禁及群内用户屏蔽的操作历史统一追加到
`blacklist_audit`，记录目标、动作、操作者、原因与时间，不参与配置合并。

**跨群共享组**保存在 `data/pallas_config/sharing_groups.json`，由 `pallas/product/sharing_groups.py` 读写：
组包含名称、成员 QQ 群号、启停与按能力开关（当前接话语料 `corpus`、黑话 `jargon`、群记忆 `memory`），写入使用跨进程文件锁和原子替换，读取按文件元数据缓存。
范围解析只取「本群 + 本群直接所属、已启用且开启该能力的组内成员」，不沿其他成员继续传递；读取异常时按未配置降级为仅本群。
接话语料在 repeater 配置 `corpus_share_mode=sharing_groups` 时使用该范围，默认 `global` 保持原有全局跨群语义。
群聊记忆在互通组开启 `memory` 能力后，读取当前群与直接成员群的同 Bot `group` 级记忆；关闭能力时保持单群隔离。

**群黑话词条**保存在 `data/pallas_config/jargon.json`（`pallas/product/jargon.py`），按群归属并记录状态（pending/active/rejected）、置信度与证据消息；
群洞察后台每日从近期真人消息抽取候选，`@` 对话上下文只对命中的 active 词条注入【群黑话参考】，读取范围按互通组 `jargon` 能力合并且非传递。

**图片记忆**保存在 `data/pb_webui/pallas_llm/image_memory.json`（`pallas/product/llm/image_memory.py`），按群与图片内容哈希记录同图描述；视觉模型描述生成后写入，原生视觉/文字回退路径在本群再次看到同图时注入【这张图此前的记忆】，读取异常按无记忆降级。每日图片缓存清理任务同时按 180 天保留期裁剪图片记忆记录与旧观察；模型可通过 `memory.image.search` 工具按关键词检索本群图片描述记忆。

**自动记忆写入共享状态**保存在 `data/pb_webui/pallas_llm/memory_auto_state.json`（`pallas/product/llm/memory/auto_state.py`），跨进程记录单条沉淀/摘要冷却、摘要 transcript 签名和摘要 in-flight 租约；摘要每日预算通过 `daily_budget` 的 `llm_memory_auto_episode` 桶在调用前原子预占。人物事实文件按文件元数据缓存读取，写入原子替换后自动失效。

启动：`bot.py` 在 `nonebot.init()` 前调用 `apply_repo_settings_to_environ()`，仅填充环境中尚未存在的键（保留 Docker Compose 注入）。

数据库备份 CLI 在解析参数后也调用 `apply_repo_settings_to_environ()`，读取同一合并配置；它不初始化 NoneBot，已有进程环境变量仍优先。

## 读取入口

| 场景 | API |
| --- | --- |
| 仓库合并键（平台 / 产品） | `pallas.core.foundation.config.repo_settings`（插件经 `pallas.api.config` 导出） |
| 启动灌入 environ | `repo_settings.apply_repo_settings_to_environ()` |
| 插件页 | `install_hot_reload_config` → `get_config()` |
| 业务侧禁止 | 散落 `os.environ` 当终值；私有「先 env 再文件」拼读；`pallas.core.foundation.config.dotenv`（已弃用兼容层） |

## 通用配置段字段契约

`pallas/console/webui/env_sections.py` 的 `WebuiEnvSection` 负责「通用配置」段的表单与保存映射，字段必须满足：

- `field_to_env` 的键只能来自 `model_cls.model_fields`；模型已删除的旧键要同步移除，不能只留在映射里。
- 模型字段显式二选一：映射到 `field_to_env`（可读写），或列入 `skip_fields`（有意不暴露 / 只读派生）。不要静默漏掉。
- 暴露字段需在 `field_labels.py` 有中文名，并在模型 `Field(description=field_help(...))` 有说明。
- 覆盖约束由 `tests/plugins/test_webui_env_sections.py` 守护。
- 通用配置 GET 的字段附带 `value_source`（`webui` / `legacy_env` / `pallas_toml` / `process_env` / `default`），按合并优先级取当前有效来源；模型字段 `json_schema_extra={"ui_impact": "..."}` 会作为 `impact` 返回。前端在字段帮助中展示来源与影响范围，AI 配置在修改未保存时列出待保存字段摘要。
- `control_plane` / `corpus_federation` / `service_gateways` 等专用段有独立 payload / patch 实现，不套用该约束。

LLM 的 session / memory 运维 API（`pallas/product/llm/ops_config.py`）以 `LlmWebuiConfig` 为准：DTO 字段与默认值须和模型一致，避免把完整 dump 交给通用段时出现未映射键。AI 配置「记忆与向量」分区的字段来自同一 `webui_ui` 注册表，保存走 `/common-config/llm/memory`。对应测试在 `tests/plugins/pb_webui/test_llm_ops_api.py`。

LLM 字段在控制台的分组、子面板、隐藏表面与字段依赖由 `pallas/product/llm/webui_ui.py` 统一定义：`GET /common-config/llm` 在 `llm_ui` 与 `field_groups` 中下发，字段行附带 `ui_surface` / `ui_group` / `ui_tier` / `ui_order` / `ui_depends_on`。WebUI 只按元数据渲染，不再维护手写分组/隐藏/详情键清单；字段覆盖与唯一归属由 `tests/features/test_llm_webui_ui.py` 守护。新增或迁移 LLM 配置字段时必须同步该注册表。

## 热载与运行态

- 插件在 `config.py` 末尾调用 `install_hot_reload_config`；业务通过 `get_*_config()` 读取。
- 插件配置保存：`upsert_repo_settings_items` → `reload_plugin_config`（执行已注册 reload hook，不单独证明所有下游运行态）。
- 有运行时副作用时可传 `on_reload`。
- 修改 `webui.json` 的读改写共用旁路锁文件 `webui.json.lock`，并通过唯一临时文件原子替换；避免不同进程或线程的更新互相覆盖。常规环境配置保存会在同一锁内写 JSON、导出 TOML 快照并失效缓存。
- 生命周期策略、镜像设置、部署配置及配置迁移也使用该锁；持锁时不要调用会再次获取此锁的保存入口。

| 信号 | 含义 |
| --- | --- |
| WebUI 保存成功 | 落盘成功，不等于所有进程已更新 |
| `install_hot_reload_config` | 插件已接热载通道 |
| 启动层键 | 通常需重启进程 |

通用配置 PUT 在成功响应的 `data.application` 中分别返回 `saved` 与 `runtime_status`。只有完整应用范围可直接核实时才标记 `applied`；缓存失效、reload hook 正常返回或异步任务排队都不构成完整生效证据。热载步骤抛错返回 `reload_failed`，但保留 `saved: true`；无法确认则为 `unknown`。Section 映射和各自覆盖边界见[通用配置 API](../../common/webui/api/03-common-config.md#section-保存映射与生效覆盖)。该契约不覆盖插件配置路由和 LLM 专用配置接口。

## 只读导出 TOML

每次 WebUI 保存后根据 `webui.json` 重写 `config/pallas.webui.export.toml`：

- 表名如 `[webui.plugin.repeater]`、`[webui.common.message_scrub]`
- 未识别键归入 `[webui.other]`
- **运行时仍以 `webui.json` 的 `env` 为准**

本地已有 `webui.json` 但未触发保存时：

```bash
uv run python -c "from pallas.core.foundation.config.webui_export_toml import export_webui_inspection_toml; export_webui_inspection_toml()"
```

## Docker 挂载

| 宿主机 | 容器内 |
| --- | --- |
| `pallas-bot/config/pallas.toml` | `/app/config/pallas.toml` |
| `pallas-bot/data/` | `/app/data/`（含 `pallas_config/webui.json`） |

内置 PostgreSQL 时 Compose 插值另需 `config/compose.env`（见 `config/compose.env.example`），与 `[bootstrap.postgres]` 保持一致。

## 迁移

```bash
uv run python tools/migrate_env_to_pallas.py
```

迁移后 `.env` 可保留给 nb/pip 插件；与 `webui.json` 避免同名键重复。

## 禁止

1. `os.environ[...]` 当作合并后终值
2. 插件自造私有配置文件绕开 `webui.json`
3. 平台横切项塞进单插件私有页

## 后续阅读

- [配置与 WebUI](/developer/plugin-development/config-and-webui)
- [配置参考](/maintainer/reference/config)
- [站点定制与升级](/maintainer/deploy/upgrade)

## 方舟知识库资源准备

启用知识库和自动同步后，控制台保存启用状态或语料范围变更时，`env_sections` 调度 `arknights_kb.prepare`。同一进程复用运行中的任务，依次补齐结构化资料、更新已启用的 PRTS 语料并检查检索索引。控制台可读取本地统计，写权限用户可手动准备或重试。启动和查询不触发 PRTS 下载。

## 媒体专用 Redis 生命周期与安装预检

AI 的专用本机 Redis 仅面向经确认的受管 AI 源码目录。`pallas.console.cli.media_redis_runtime` 将实例归属、配置和 AOF 数据保存在该目录的 `.pallas-media-redis/` 内（受当前安装用户权限约束），与 Bot 全局 `REDIS_URL` 和安装任务快照隔离。连接值及凭据不进入 WebUI 公共契约；安装计划只公开来源、稳定原因码及已验证包版本。显式外部 Redis 优先；不凭回环端口接管、不清库、不使用内存派发兜底。安装预检读取 AI 自己的 .env、实际继承的环境以及专用私有状态，拒绝冲突；只有 Bot 通用 Redis 值时必须显式配置 AI 连接。现有专用实例须验证进程身份、配置及持久化。未完成平台包验证及 AI 实际排空/自检、配置恢复联动前，不自动接线或启动。

### 媒体安装配置恢复

本机托管媒体凭据对齐在原有配置锁内先写独立受限恢复事务，记录文件写入前后
修订、实际目标与服务进程身份；普通安装快照不包含恢复材料。对齐后的文件
只在仍匹配本次写入内容时回滚，未结束的独立对齐复用原事务，不自动轮换凭据。
恢复材料不在项目根内的控制台文件管理范围，处理完毕后清除。安装步骤先记录
意图再执行副作用，不依据进度百分比推断已完成操作。

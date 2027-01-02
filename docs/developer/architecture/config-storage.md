# 配置存储

本页说明运行时配置的事实源、合并顺序与读取入口。写插件配置页时先读 [配置与 WebUI](/developer/plugin-development/config-and-webui)；运维排障见 [配置参考](/maintainer/reference/config)。

日常开发只需记住：启动层在 `pallas.toml`，运行态最高优先级在 `webui.json`，代码通过统一读取 API 取值，不要把 `os.environ` 当终值。

## 事实源

`merged_repo_settings_upper()` 在同一事件循环内复用合并结果，首次读取通过 `call_soon` 安排清除快照。外部直接修改文件后，清除快照后的首次读取会重新检查磁盘版本。WebUI 写入成功后显式清缓存，当前轮后续读取也能看到变更。同步读取和严格读取仍直接检查磁盘版本。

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

CLI 和控制台更新通过 `update_github_token()` 从合并配置读取 `PALLAS_PROTOCOL_GITHUB_TOKEN`，仅向 GitHub 官方 HTTPS API 发送。WebUI 发布列表按页检查，找到兼容版本或收齐指定数量的候选版本后停止；更新说明只汇总已读取的页面。

更新页先读 `check-all?mode=cached`，冷启动时从本地补齐已安装版本，按各项 `refresh_pending` 并行调用 `check` 和 `bot/check`。手动检查传 `fresh=true`。旧客户端的聚合检查最多等待 12 秒，超时的检查继续在后台刷新缓存。版本选择列表按频道、数量、安装版本及 Bot 提交等条件缓存 60 秒，手动检查会清除此缓存，安装时重新验证兼容性。

Bot 与 WebUI 各保留一份成功检查摘要，原子写入 `data/pb_webui/console_read_snapshots/`。仅恢复配置及版本标识匹配、24 小时内的结果，恢复后仍请求刷新。摘要保留版本、检查时间、发布源 ID 和耗时，排除令牌、下载地址及发布正文。网络测试单独读取 GitHub API 响应头中的额度与重置时间。

`update/webui/versions` 的 `batch_start=-1` 返回候选版本及说明，`pending` 项不可安装。前端按 `next_batch` 每次验证最多 4 项，按标签核对后合并结果。省略参数沿用完整验证，兼容旧客户端。

CLI、控制台、私聊、定时更新及首次部署通过 `data/pb_webui/update.lock` 互斥。同一异步任务可以嵌套调用安装入口；多目标任务持锁到整轮结束，最后统一决定是否重启。自动更新在检查前和 Git 写入前检查工作区，手动安全更新按 stash 提交 ID 恢复改动，冲突时停止。

`update_preflight` 检查目标卷和临时卷空间（估算写入量另留 64 MiB）、发布资产提供的 SHA-256 和 Python 直接依赖。Git 切换前保存 `refs/pallas/updates/<id>`，切换后在子进程检查入口和关键模块导入。源码更新结果附目标提交声明的 NoneBot 推荐版本和当前环境安装版本；推荐版本不作最低依赖门禁，待人工在停服且备份的目标环境同步。自动同步的候选环境、守护程序隔离与回滚尚未实现，详见运维升级文档。Docker 从目标锁文件导出依赖到独立目录 `.pallas-deps`，通过 Python site 目录的 `pallas_runtime_overlay.pth` 加载；程序、合并文件和依赖保留备份到启动检查与版本标记写入成功。异常按反序恢复，回滚失败保留备份路径。

`update_apply_progress` 把最近 32 个控制台、定时及私聊任务的摘要原子写到 `data/pb_webui/update-jobs.json`。只保留必要的结果字段，省略原始事件、下载地址等，按阶段和 5% 进度保存。新进程读取后将未完成安装标为中断，不自动重放写入。`GET /update/jobs/history` 按时间倒序返回记录，单任务查询和 SSE 可继续读取原 ID。

任务 `phase` 描述应用结果，`activation` 单独描述重启状态。`/health` 返回启动时固定的 `pallas_commit`、`pallas_bot` 和进程 `boot_id`。重启安排成功后 WebUI 等待最多 180 秒，要求服务就绪、启动标识变化、Git 提交或 Docker 版本与目标一致；仅更新插件时核对新进程就绪。调度失败、重启子进程提前退出、超时和版本不符单独显示。历史记录在健康探测或任务查询时核对。

WebUI 在静态目录同卷解压，检查入口、本地依赖和包内声明的版本。以 React 为例，切换前将旧版本信息写入 `.public-react.install.json`，旧目录改名为 `.public-react.previous`，新版就位后原子替换 `version.json`，删除事务标记后清理旧目录。切换异常、下次启动或再次安装时若标记仍在，持锁恢复旧目录及版本。目录切换分两次改名，期间可能出现短暂的资源请求失败。

在更新页首次缺少字体时或「偏好设置 → 外观 → 界面字体」同意[小米许可](https://hyperos.mi.com/font/zh/download/)后，控制台通过 `POST /preferences/misans` 启动一次后台安装，`GET` 同路径读取进度。并发请求复用当前任务，刷新页面后可继续查看；Bot 重启不自动重放。下载复用更新代理、磁盘预检和流式下载，从小米官网获取许可并使用 HTTP Range 只读取 ZIP 目录和原版可变字体（实测约 14.5 MB），不下载完整 228 MB 字体包；分段不受支持时失败而非静默下载整包。校验许可和字体的 SHA-256 后保留在 `data/pb_webui/fonts/misans/`，独立于前端更新。浏览器优先按需通过控制台基址下的 `fonts/misans/font.css` 加载带版本的字体并缓存一年，未安装时返回空样式，依次回退本机 MiSans 和系统字体。

## 合并顺序

```text
pallas.toml  →  .env / .env.{ENVIRONMENT}  →  webui.json
```

后者覆盖前者。代码不得假设某一单文件为终值。

读取：`merged_repo_settings_upper()` / `repo_env_raw_value()`（磁盘优先于 `os.environ`）。

同一事件循环轮次内，合并配置、连接池容量和派发配置复用一次磁盘版本检查。保存时主动清除快照；写入冲突检测仍直接读取磁盘。派发配置保留原有的 250 毫秒检查间隔。

黑名单状态分别保存在 `user_config` / `group_config`；拉黑、解禁及群内用户屏蔽的操作历史统一追加到
`blacklist_audit`，记录目标、动作、操作者、原因与时间，不参与配置合并。

基础配置与复读配置的 `inherit_preview` 只读展示取消覆盖后的来源及解析值。密钥不提供预览，可能包含凭据的服务地址隐藏下层值。保存时重新读取下层配置并联合校验，不采信客户端预览。`restart_required` 表示已知需要重启的字段，其他项以保存反馈为准。

插件配置表单和原始 TOML 写入时，`webui.json` 的 `plugin_changes` 在同一落盘锁内保留最近 100 批变更。记录 API Key 编号或控制台客户端地址，共享会话无法识别个人。历史值仅保留可继承的数值、开关、枚举及指定结构字段；密钥、自由文本和过大字段仅记变更。`values.__rollback__` 传历史 ID，可指定字段及群号，服务端检查后续修改并走原校验与重载流程；整批含隐藏值时只允许恢复安全单项。

插件表单和原始 TOML 读取返回 `revision`，对应各磁盘配置源的修改时间和大小。写入时可在请求顶层传回草稿初始版本，服务端在预校验前和文件锁内分别核对，冲突返回 HTTP 409。版本覆盖所有分区，其他插件写入也会使旧版本失效。旧客户端省略版本时仅保护本次服务端读改写期间的并发修改。

**跨群共享组**保存在 `data/pallas_config/sharing_groups.json`，由 `pallas/product/sharing_groups.py` 读写：
组包含名称、成员 QQ 群号、启停与按能力开关（当前接话语料 `corpus`、黑话 `jargon`、群记忆 `memory`），写入使用跨进程文件锁和原子替换，读取按文件元数据缓存。
范围解析只取「本群 + 本群直接所属、已启用且开启该能力的组内成员」，不沿其他成员继续传递；读取异常时按未配置降级为仅本群。
接话语料在 repeater 配置 `corpus_share_mode=sharing_groups` 时使用该范围，默认 `global` 保持原有全局跨群语义。
`group_only` 只查本地库并仅接受本群的候选，跳过社区查询和预取；候选缓存按范围隔离，发送前复核范围。该选项不停止社区贡献或历史同步。社区接入后，`community_contribute=auto` 允许按中心策略贡献；只读需显式选 `false`，同时阻止历史同步。关闭远程查询不撤回已预取的语料。

复读插件的 `repeater_answer_enabled`、`repeater_repeat_enabled`、`repeater_speak_enabled` 和 `repeater_learn_enabled` 默认开启，分别控制语料接话、连续跟读、定时发言和新接话配对学习。先判断连续跟读，再判断是否允许查接话缓存。关闭学习保留消息窗口和基础消息落库，不撤回已排队的学习任务，也不控制其他插件的数据处理。主动发言每轮读取最新等待系数，连说仍受接话与复读开关约束。
群聊记忆在互通组开启 `memory` 能力后，读取当前群与直接成员群的同 Bot `group` 级记忆；关闭能力时保持单群隔离。

复读的 `REPEATER_GROUP_OVERRIDES` 为群号到局部配置的映射，同一群内所有账号共用。只接受四个行为开关、复读次数、主动发言等待系数和成对的接话门槛与权重。运行时按群覆盖全局配置，不改变原有入口权限和语料范围。重载时清空候选缓存，旧查询不回写新缓存。

插件配置表单用 `values.__inherit__` 传入要取消覆盖的字段名列表，服务端只接受返回了 `can_inherit=true` 的字段，自行解析环境键。回退到遗留环境文件、TOML、原进程环境或程序默认值后，与同批编辑一起校验；在同一分区的落盘锁内删除覆盖并写入其他修改。恢复默认值则按普通编辑写入明确值。密钥、必填、隐藏和无法可靠推导默认值的字段不提供通用回退。字段显示的是配置读取结果，运行态仍以保存反馈和重启要求为准。

**群黑话词条**保存在 `data/pallas_config/jargon.json`（`pallas/product/jargon.py`），按群归属并记录状态（pending/active/rejected）、置信度与证据消息；
群洞察后台每日从近期真人消息抽取候选，`@` 对话上下文只对命中的 active 词条注入【群黑话参考】，读取范围按互通组 `jargon` 能力合并且非传递。

**图片记忆**保存在 `data/pb_webui/pallas_llm/image_memory.json`（`pallas/product/llm/image_memory.py`），按群与图片内容哈希记录同图描述；视觉模型描述生成后写入，原生视觉/文字回退路径在本群再次看到同图时注入【这张图此前的记忆】，读取异常按无记忆降级。每日图片缓存清理任务同时按 180 天保留期裁剪图片记忆记录与旧观察；模型可通过 `memory.image.search` 工具按关键词检索本群图片描述记忆。

**自动记忆写入共享状态**保存在 `data/pb_webui/pallas_llm/memory_auto_state.json`（`pallas/product/llm/memory/auto_state.py`），跨进程记录单条沉淀/摘要冷却、摘要 transcript 签名和摘要 in-flight 租约；摘要每日预算通过 `daily_budget` 的 `llm_memory_auto_episode` 桶在调用前原子预占。人物事实文件按文件元数据缓存读取，写入原子替换后自动失效。

**任务正文诊断**默认关闭。控制台「任务」中的部署级开关，仅记录开启后的绘图用户需求、群聊天触发文本与实际投递正文；
不记录候选回复、系统提示词、记忆、原始媒体或密钥。开关与短期数据置于独立的 `data/pb_webui/task_body_private/body.sqlite3`，
用同一事务保证关闭即停止写入并删除正文，避免在通用配置快照或遥测账本中复制内容。普通正文最多保留 48 小时，失败、超时或中断的画画正文自首次记录起最多保留 7 天（合计最多 20000 条，单段 4096 字符），
其中为画画预留最多 2000 条，未使用的容量仍供聊天使用。画画仅为最后一次请求附带的自动角色立绘保存最多 4 张缩略图，最多保留 48 小时，正文提前删除时同步清除。缩略图载荷独立限制为 128 MiB，超限先清理最早写入的整组预览，保留正文与阶段数据。上传的图片与 QQ 头像不进入缩略图记录。
启动及每分钟清理到期记录，每次正文读取也检查到期时间；仅已通过鉴权和任务范围校验的详情接口可查询完整正文。聊天回合列表可显式请求当前页触发文字及已送达/部分送达的实际回复限长预览，各最多 120 字符，同一到期时间。
聊天回合的新入站事件独立记录真实 Bot、群（私聊无群）、用户 ID 到同一私有 SQLite 中的短期元信息表，不记录消息内容，不随正文开关清除。该表最多保留 48 小时或 20000 个回合，使用同一周期清理；控制台鉴权后仅对当前页、通过原遥测 scope hash 核验的记录返回真实 ID。旧记录无身份元信息，不回填；匿名遥测 JSONL 与报告仍仅含 hash。
手动导出或备份目录时应排除该临时诊断目录。

**复读本地诊断归档**独立默认关闭，不会将现有实时正文开关自动升级为磁盘留存。开启后仅记录新复读诊断与通过检查的限长正文，
新复读轨迹附带触发事件的真实用户 ID（旧记录缺失；不从消息内容推导），批量后台写入本机 `data/pb_webui/repeater_archive_private/diagnostics.sqlite3`。保留最多 24 小时、5 万条或 128 MiB 内容，
以先达到的限制为准；过期条目不参与查询，定时清理；关闭清除本地归档并使旧写入失效。归档不属于语料、社区同步或业务数据库备份。实时与归档复读列表可在原正文开关开启、记录未过期时查看触发文本与已发送的实际回复摘要，回复最多 120 字符，不返回非文本内容。接话筛选可区分无有效纯文本、文本过短及插件命令，发生于已通过安全审查的正文采集之后；纯图片、表情和敏感/审查拦截不以原始消息代替正文。
手动备份数据目录时同样应排除该目录。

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

基础配置页 `/settings` 复用 `pb_core` 的插件表单，按 `field_groups` 的段 ID 归类；账号、群和命令权限仍由各自页面管理。核心和复读表单以加载时的草稿为基准，只提交发生修改的字段。切换分区前沿用草稿保护。聚合页一次修改多个分区时仍可能部分写入，以返回的保存状态为准。

字段帮助的 `value_source` 说明配置键的覆盖来源。它不能证明运行时已重载，生效状态以保存响应和实际运行结果为准。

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
- 插件运行时读取与合并配置共用同一轮事件循环的文件版本；外部编辑在下一轮读取时检查，进程内保存主动失效，保存前的并发校验仍直接检查磁盘。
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

根目录 Compose 通过 `config/compose.env` 的 `PG_*` 同时配置 PostgreSQL 容器，并注入 Bot 与 work 进程（`compose.env.example` 的 `PG_PASSWORD` 必填）。`pallas.toml` 可省略 `[bootstrap.postgres]`，直接使用注入值；如果保留了该段，应与 `compose.env` 保持一致。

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

## 媒体配置目录

媒体安装 CLI 与 WebUI 插件共用 `pallas.console.webui.data_dir` 解析 `data/pb_webui/`，读取凭据恢复状态无需启动插件。只读查询可直接读取旧目录 `data/pallas_webui/`；首次访问可写配置时，若新目录不存在，则将旧目录迁移到新位置。

## 媒体运行日志

`ai_extension.json` 的 `celery_fast_log_file` 指定 Bot 可读的快速队列日志，独立于旧 `celery_log_file`。默认探测受管或同级 AI 的 `logs/celery-fast.log` 以及共享挂载 `/ai-logs/fast/app.log`。历史和实时读取共用路径白名单与部署探测；显式合法路径优先，路径留空时按当前本机 Runtime 或官方 Docker 共享卷探测。远端部署不自动读取无关本机历史日志；本机缺少文件时通过 AI 鉴权接口按 `kind=celery-fast` 读取。旧客户端不提交快速队列日志字段时保留已保存值。

## 日志报错归档

运行日志的 ERROR/CRITICAL 行写入 `data/pb_webui/log_errors.jsonl`，媒体任务终态失败（failed/interrupted/timeout）及 AI 任务、后台工具失败写入 `data/pb_webui/task_errors.jsonl`（`pallas/core/foundation/logging/task_errors.py`，任务 ID 可在「日志报错」搜索直达）。两个文件均按上限截断并跨重启回读；「日志报错」接口合并进程内缓冲与持久化记录，`/log-errors/cleanup` 同时清理两份归档和进程内缓冲。任务失败不阻断业务本身，归档写入失败静默降级。「日志报错」已登记为数据库生命周期数据集 `log_error_archives`（默认开启，保留 30 天、上限 64 MiB），由每日 04:45 维护任务按策略按条清理，并清零控制台读缓存/内存缓冲；旧的每日 04:00 全量清理只保留 Matcher 与分片日志归档。生命周期预估与清理共用同一归档读写锁，文件追加和清理互斥。

## 媒体专用 Redis 生命周期与安装预检

AI 的专用本机 Redis 仅面向经确认的受管 AI 源码目录。`pallas.console.cli.media_redis_runtime` 将实例归属、配置和 AOF 数据保存在该目录的 `.pallas-media-redis/` 内（受当前安装用户权限约束），与 Bot 全局 `REDIS_URL` 和安装任务快照隔离。连接值及凭据不进入 WebUI 公共契约；安装计划只公开来源、稳定原因码及已验证包版本。显式外部 Redis 优先；不凭回环端口接管、不清库、不使用内存派发兜底。安装预检、托管启动和就绪复检共用媒体来源判定：读取 AI 自己的 `.env` 中的 `REDIS_URL`、显式媒体覆盖 `PALLAS_REDIS_URL` 和专用实例记录。AI 文件与媒体覆盖不同才是显式冲突；仅有 Bot 通用 `REDIS_URL` 不复用、不探测、不创建实例，AI 和 Bot 可以使用同一服务的不同数据库。现有专用实例须验证进程身份、配置及持久化。Debian 13 amd64（64 位、非 root、所需系统共享库可用）是当前唯一允许确认创建本机专用实例的组合；其它平台只连接显式外部 Redis。控制台先确认安装/凭据计划，CLI 使用 `pallas ai setup --managed-redis`；`--check-only` 不写配置、不下载、不启动。专用连接仅通过 AI 子进程环境和既有受限 AI .env 配置恢复事务传递，不修改 Bot 全局 Redis。正常启停使用同一私有协调锁；无计划不能新建实例，先停止 AI API 接单、等待账本/队列/GPU 锁排空、正常终止 Worker 后才验证无客户端并停止 Redis。未知归属、排空超时、进程或配置漂移时保留现场，不强杀、不清库。


WebUI 的「安装与运行 → 任务队列 · Redis」展示来源、脱敏端点和分别验证的连接、消费状态。仅可信本机 AI 源码目录可配置外部 Redis；环境覆盖、专用实例和远程/容器部署仍由各自的部署端维护。目录须属于当前进程用户且非符号链接；POSIX 下若目录授予同组或其他用户写权限，则须至少有一个所属父目录阻止组或其他用户穿越（例如用户主目录 `0700`），否则视为 `redis_target_untrusted` 只读；也可用 `chmod go-w <Pallas-Bot-AI>` 收紧目录权限。Windows 不检查权限位。新连接只允许 `redis://` / `rediss://`、本机回环 IP（`localhost` 的控制台探测固定使用 `127.0.0.1`），以及部署进程通过 `PALLAS_MEDIA_REDIS_ALLOWED_IPS` 明确列出的逗号分隔 IP；不接受自定义查询参数或套接字路径。生产环境使用远端 IP 时应配置访问控制与 TLS。

测试候选只验证连通性，不改配置、不提交任务。保存需写权限、确认和有效修订；与托管启停、安装及恢复串行，并检查媒体服务和旧库队列。在安全复核后只原子更新 AI `.env` 的 `REDIS_URL`；不启停、不清理旧库、不迁移任务。保存后重新读取设置，启动后用显式复检确认消费者。这个设置不改变独立启动的 AI 自身的环境优先级。

### 本机媒体服务目录

CLI 与控制台共用 `data/runtimes/ai-management.json`，记录候选路径、当前选择及托管授权。解析顺序为 `PALLAS_AI_ROOT`、显式选择、默认安装目录、同级仓库。已选择的目录尚未安装时，不回退到其它仓库。托管授权只对选中的路径生效；旧安装仍兼容默认目录及 `.pallas-managed`。目录变更使安装预览失效；切换路径前需停止服务。独立仓库通过 `git ls-remote` 只读比较当前分支上游，更新仍要求托管权限。

### Debian 平台包信任与维护

发行定稿时从 Debian 官方 trixie 主归档、trixie-security 安全归档核对 `InRelease → Packages.xz → .deb → 选定普通文件`。2026-12-18 使用 Debian 系统 archive keyring 与 `sqv --cleartext` 实际核验：
- 主归档 Release 日期 2026-11-21；签名主钥 `04B54C3CDCA79751B16BC6B5225629DF75B188BD`（自动归档）和 `41587F7DB8C774BCCF131416762F67A0B2C39DE4`（stable）。索引 SHA256 `be3d7d96a040eda0505c1808cccc67f183bbc05dff0842c50f88e6c396557412`。
- 安全归档 Release 日期 2026-12-17；签名主钥 `5E04A1E3223A19A20706E20F9904613D4CCE68C6`，有效期至 2026-12-24。索引 SHA256 `8239a8f862b79cc034eeae947d39b69c2de51f44492df5b976b98e4979cde439`。两归档的 Redis 包 SHA 一致。
- Redis 版本 `8.0.2-3+deb13u3`（Debian epoch 5），包 `redis-tools_8.0.2-3+deb13u3_amd64.deb` SHA256 `ca91969383b5e9ea7f278dde513e2bc444914961e19e7d94cda7745a95f6686a`。经认证的 redis-server 同版包 SHA256 `16b5435d05745503f29c8b4ced5bdce3e800ae5370d5f70e6519664d7515cb0f`，其 `redis-server` 链接至 redis-tools 的 `usr/bin/redis-check-rdb`，该 ELF SHA256 `b747f74364ce61350ce4d2cd0e38ca2eacbfa7fe6f3a2560483ab6403a2e8573`。仅此 ELF 以私有 Redis server 名运行，不执行包脚本。
- 私有依赖 `liblzf1_3.6-4+b3_amd64.deb` SHA256 `1f7677f1098f9f643806d64a2ed54d14bcd5954e71b63c2aa1e9bb7bcd84d783`，其中 `liblzf.so.1.5` SHA256 `d8289e285ff229271f7b402d71b4cf8021711775d98112abfdce25ae1e3a57a2`，仅在本进程私有、固定 SHA 路径加载。
- Debian redis-tools 版权许可允许 AGPLv3（另有 RSALv2/SSPLv1 选择），本方案使用 Debian 分发的 AGPLv3 选项；私有 liblzf 采用 BSD 许可。包不打入 Bot 发行物、不执行系统包安装/maintainer scripts，原始来源及许可证见 [Debian redis-tools](https://packages.debian.org/trixie/redis-tools)、[liblzf1](https://packages.debian.org/trixie/liblzf1)，对应源码 [redis](https://sources.debian.org/src/redis/) 与 [liblzf](https://sources.debian.org/src/liblzf/)。
- 固定清单 `media_redis_package.py` 来自上述已认证索引；运行时只从固定官方 HTTPS URL（禁止重定向）下载长度/SHA 匹配的包，解包后再校验选定 ELF；不信任客户端自填路径、URL、摘要或任意系统 redis-server。工具/包/校验失败就不启动。发行维护者需持续跟踪 Debian 安全更新，更新 pin 前重复验签、核对许可与实际隔离用例；不自动升级 Redis 版本，不降级、不替换既有实例的二进制。升级前必须停止 AI 接单、排空、离线备份并保留原私有 AOF/配置，另行演练恢复；回退安装器不删除实例数据目录。

### 媒体安装配置恢复

本机托管媒体凭据对齐在原有配置锁内先写独立受限恢复事务，记录文件写入前后
修订、实际目标与服务进程身份；普通安装快照不包含恢复材料。对齐后的文件
只在仍匹配本次写入内容时回滚，未结束的独立对齐复用原事务，不自动轮换凭据。
恢复材料不在项目根内的控制台文件管理范围，处理完毕后清除。安装步骤先记录
意图再执行副作用，不依据进度百分比推断已完成操作。

### 基础配置与复读表单

控制台按 `field_groups[].area` 组织分区，以 `ui_tier=common` 选择常用项。复读字段的
`ui_depends_on` 描述生效条件，`ui_widget` 描述百分比或接话预设。档位由门槛和权重推导，
不单独存储；百分比仍以 0～1 保存。表单和原始配置走同一写入校验，只检查修改涉及的
参数组合，避免升级时拒绝加载旧配置。切换视图不写入配置。基础配置跨分区提交时先预校验
所有涉及的分区，合并覆盖、移除项与历史后一次原子替换 `webui.json`，再逐段刷新。热载失败不撤销已保存的配置，其他分区继续刷新。导出快照、遗留键修复和外部服务刷新独立于主文件提交。

### 模型思考强度

服务商和注册模型的 `model_effort` 存在 `llm_providers.json`。请求选定实际模型后，依次使用本轮显式指定的档位、注册模型档位、服务商默认档位。模型留空表示继承。切换备用模型时重新查找，避免沿用主模型的设置。DeepSeek 和 Qwen 在强制工具调用轮关闭思考，其他模型沿用当前档位。
控制台按请求协议和模型名展示档位，服务商级菜单以默认模型为参考。切换协议时保留已有值，实际参数由 `provider_client/mapping.py` 和 Ollama 客户端分别生成。

### 本地 Ollama 服务商运行配置

每个本地服务商的模型分档与运行参数与服务商 ID 同存于 Bot 的 `llm_providers.json` 私有字段；控制台通过 `model-admin` / `local-routing` 的 `provider_id` 查询参数访问。历史 `llm_local_routing.json` 和 `llm_ollama_runtime.json` 在首次写入时归入原先管理的本地服务商，重命名保留其状态，删除或改变实例地址则不复用旧状态。兼容客户端省略 ID 时仍使用首个启用的本地服务商；没有发生迁移的旧部署保留原环境变量路径。多个逻辑服务商若指向同一已识别的 Ollama 地址，则不能独立拉取、重载或卸载模型。

模型路由中显式任务模型或备用模型优先于所选实例的分档和默认模型。GPU 参数按服务商独立存储，仅在用户显式选择 Ollama 原生 `ollama_chat` 协议时写入请求的 `options.num_gpu`；旧 OpenAI 兼容调用不会自动改用其他协议。状态中的当前模型名是配置选择，并不代表已实际加载至显存。

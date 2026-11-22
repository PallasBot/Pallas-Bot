# 统一消息入口架构

本页面向维护 Pallas-Bot 内核与内置插件的开发者，说明统一运行时如何在 `direct` 与 NoneBot `matcher` 之间规划消息，并统一提交可见副作用。插件作者应依赖 [`pallas.api.runtime`](/developer/plugin-development/pallas-api-cookbook#精确命令与统一运行时)，不要直接导入本页提到的内部类型。

这套入口不是对 NoneBot 的整体替换，不要求所有插件迁移，也不改变单机统一运行时的默认部署方式。分片只负责扩展部署拓扑，与消息选择 direct 还是 matcher 是两个维度。

## 主流程

```mermaid
flowchart LR
    A[OneBot 消息] --> B[统一消息入口]
    B --> C[轻量分类与命令规划]
    C -->|已接入的声明式命令| D[direct 路径]
    C -->|复杂交互或兼容插件| E[matcher 路径]
    D --> F[统一副作用提交]
    E --> I[NoneBot 执行]
    F --> G[出站与任务设施]
    I --> G
    B --> H[Telemetry]
```

入口位于现有 OneBot / NoneBot 入站门控之后。它保留协议适配、插件加载和 NoneBot 生命周期，只将适合的消息提前交给受约束的 direct handler。`ActionCommitter` 负责 direct 的结构化结果；matcher 仍按 NoneBot 语义执行，二者随后共用发送队列等既有设施。

入站门控中的主持活动判定保留同步规则与原执行顺序，但可能访问分片 Redis 的三处决策经 `asyncio.to_thread` 执行，避免 socket 等待阻塞消息事件循环。黑名单快照轮询的远端世代 GET 与变更通知 INCR 也在工作线程执行；本地快照 patch 仍先立即生效。

黑名单快照停止或重置时取消后台任务，并等待已提交的 Redis 线程操作结束；生命周期世代校验阻止旧刷新覆盖新快照。线程中的同步操作不能强制取消，线程池排队与 Redis 超时可能延长停止等待，3 秒的后台任务等待不是整个停止过程的总时限。

入站 message_scrub 在全局本地词库之外叠加**群级追加屏蔽词**与**Bot 级追加屏蔽词**：门控只读进程内快照，命中即拦，不查 DB、不发远程请求。群快照与 Bot 快照各自独立（数字 id 相同也不串），保存后当前进程立即 patch，其他进程正常约 30 秒由周期刷新同步一次（加载失败保留旧快照，故障期间不保证硬期限）；加载期间发生的本地 patch 以版本号挡住旧快照回写，清空也增版本以免旧 load 复活。全局总开关 `PALLAS_MESSAGE_SCRUB_ENABLED` 关闭时，群词与 Bot 词一并失效。群内 `添加屏蔽词` / `删除屏蔽词` / `查看屏蔽词` 命令（`packages/blacklist`，默认群管/群主）读写 `group_config.message_scrub_extra`；私聊同命令字读写 `bot_config.message_scrub_extra`，作用于该 Bot 所有群与私聊，仅**当前 Bot 号主**可管理（除可配置命令权限外另有号主硬条件，其它 Bot 号主、未绑定的超管、群管、ACL 与 everyone 覆盖都不能越过；群临时会话不能管理）。两条命令路径写后同样 patch 本进程对应快照，并受每群 / 每 Bot 锁序列化以避免并发丢词（仅同进程；多 worker / 多部署与 WebUI 整数组保存为后写覆盖）。严格合法且已授权的命令在入站即被标记，只放行准确目标 matcher（群与私聊同命令字互不串号），并在 run_preprocessor 围栏跳过其余 matcher，避免落入 LLM / 复读 / direct runtime。

## 规划与执行

direct 路径按以下顺序工作：

1. 入站层从事件构造 `MessageContext`，记录账号、群、消息文本、路由候选等本次处理所需信息。
2. 生命周期从 `pallas.api.runtime` 的精确文本或前缀命令声明构造 registry snapshot。运行中的一次规划只读取该快照，不让插件注册变化破坏当前决策。
3. `MessagePlanner` 根据消息分类、路由候选与 handler 声明生成 `HandlingPlan`。只有唯一且满足约束的 direct handler 才会进入 direct 执行；其他情况明确交回 matcher。
4. `MessageRuntime` 执行 handler，并将公共 `DirectCommandResult` 转换为内部 `HandlingOutcome`。
5. `ActionCommitter` 统一提交回复、持久任务、跨 worker 动作和完成效果；提交结果随后写入 telemetry。

planner、registry、`HandlingPlan`、`HandlingOutcome` 和 `ActionCommitter` 都是内部 ABI。插件只声明“哪些命令文本或前缀由谁处理”以及“处理结果包含哪些受支持效果”。前缀声明仍由框架执行 `startswith` 匹配，不接受插件自定义 planner predicate。

## 副作用与失败边界

| 结果 | 内部提交行为 | matcher 行为 |
| --- | --- | --- |
| 回复 | 通过 Bot 发送接口统一发送 | 默认不继续 |
| `DirectWorkJob` | 写入 durable work store，使用幂等键 | 默认不继续 |
| completion effect | 在提交阶段执行并等待完成 | 默认不继续 |
| `matcher_fallback(reason)` | 不允许携带任何副作用 | 回到 matcher |
| `continue_matcher=True` | direct 结果正常提交 | 提交后继续 matcher |

关键不变量是：**只有尚未开始 direct 副作用时才能 fallback。** handler 在产生结果前失败，且该 handler 允许错误回落时，可以交回 matcher；显式 `matcher_fallback()` 也必须是无副作用结果。

一旦 `ActionCommitter` 开始提交，下游可能已经接受任务或发送动作。此时提交失败会记录为 `SideEffectCommitError`，但运行时仍把本次消息视为已经由 direct 取得所有权，不再用 matcher 重试。这避免“发送成功但确认失败”一类情况造成重复回复或重复执行。

durable work handler 可以返回 `DirectWorkResult`，其中的 `DirectBotAction` 由 work auxiliary 按顺序交给现有 `bot_action` 设施，单机直接投递，分片时路由到持有目标 Bot 连接的 worker。handler 在返回结果前失败仍使用 work job 的重试策略；结果提交一旦开始便可能已经产生可见动作，此后失败会直接 dead-letter，不再重跑整个 job。

## 实验性 MaiBot 桥（默认关闭）

`pallas/product/agent_bridge/` 提供原创 Legacy WebSocket 文本桥，单机 unified 部署可将一个或多个 Bot 的显式允许群交给同一个 MaiBot 进程处理聊天。账号共享核心人设和模型配置，不为每只牛牛启动独立进程。默认不开连接、不接管任何群；启用但配置无效或处于分片部署时明确报错。桥本身不负责安装、启动 MaiBot，也不代替用户接受其协议；可选托管与配置同步见下文。

入口仍先执行既有预处理、权限与命令分类。旧 LLM 聊天 direct 入口已撤销，非 LLM 的 Repeater direct、语料选择和 fanout 仍保留。移交范围内的非命令消息在 stale / 过载处理后执行仅采集路径，再尝试转发；随后仍运行其他 matcher，仅排除重复采集的 Repeater matcher，不再通过懒加载恢复旧 LLM 聊天注册。命令保持原处理路径；范围外仍可按原开关采集和复读接话，但不会进入旧 LLM。降质时保留消息采集、停止图片侧工，学习队列沿用先持久化消息、再按压力跳过学习的规则，不向 MaiBot 外发；过期消息沿用入口丢弃规则。

桥转发归属固定为启动时的 `(bot_id, group_id)` 快照，直到停止桥才释放，不随连接状态变化。断线、实时配置无效、关闭开关或移除群均不会恢复旧 LLM，重启也不是切回旧 LLM 的开关。实时关闭、移除账号或移群会拒绝入站转发和回投；新增账号或群、修改连接参数需要重启。纯语料主动发言、复读、自动表情/跟图和 fanout 保留；已移交范围继续沿用桥归属抑制以避免重复回复，主动发言在候选账号选择前排除移交账号。酒后 LLM/RWKV 聊天入口退役；消息采集、数据维护和确定性游戏不受影响。

转发独立检查异步消息审核、聊天插件群开关、睡眠、群封禁和 `llm_chat.chat` 权限，不以采集成功作为安全门。回投检查实时准入、群开关、睡眠、群封禁与异步审核，按回包的明确账号获取 Bot，经 `send_group_message_with_receipt` 和既有发送队列发送，抑制旧自动跟图。单账号模式只有获得真实消息 ID 才回传 echo；多账号模式保留本地真实回执校验，但不向上游回填 ID，原因见下一段。回包没有原始用户事件，不声称重新执行了用户级 ACL。复核发生在入队前，不保证撤销已入队的发送。

同平台的所有账号复用一条 WS：Legacy 服务端按 `platform` 只保存一个连接，重复连接会踢掉旧连接。入站同时提供正式顶层 `account_id` 与兼容附加元数据，多账号消息 ID 按账号和群添加命名空间；受管账号彼此发出的消息不回送，避免循环。出站根据明确 account 声明或 Bot 发送方 `user_info.user_id` 路由，多个身份声明必须一致；多账号缺失身份或身份冲突时拒绝，不按群或首账号猜测。去重包含账号与群，不因两个账号收到相同 QQ 消息 ID 而互相吞掉。

每条入站消息携带 Pallas 重新组装的 `pallas_mention_authority`，包括版本、账号及布尔提及/@ 裁决；不采信原事件字典伪造的同名字段。独立别名由 Pallas ingress 判定，原文本不改写；别名与真实 @ 同时命中时保留原始消息中的 @ 目标。

固定 pin `062d45cf8bd4272ac57d7ec03fcf405e5a458211` 的提及兼容补丁只在宿主设置 `PALLAS_MAIBOT_MENTION_PLATFORM` 且消息平台匹配时生效：校验账号允许集、版本及精确布尔类型，以 Pallas 裁决替代全局昵称扫描，明确的未提及会清除旧标记。缺失或畸形的受管裁决失败关闭；其他平台或未启用时保留原生行为。

同一补丁集另将消息服务器的端口预检查设为 `allow_reuse_addr=True`，避免正常停止后的 `TIME_WAIT` 被误报为占用；仍拒绝已有监听者，不增加启动等待或跳过检查。应用前校验三个源文件的完整哈希；仅完整原版、完整补丁及精确匹配的旧两文件提及补丁集可处理，其余未知或混合状态拒绝。重复应用幂等，可捕获的替换失败恢复原内容。CLI 在修改已有安装前写入 `incomplete`，补丁及环境全部重验后才标记完成；安装完成不代表宿主已启用提及裁决，也不代替 WS 鉴权和完整启动验收。

当前上游临时出站 ID 仅含毫秒时间戳，Legacy echo 又按裸 ID 跨会话更新；多账号模式因此从第一条回包起完全禁用 echo，不随在线账号数量改变。纯文本发送仍可用，但引用、撤回、编辑和依赖真实 ID 的回复映射不支持。这只避免该回填风险，不代表修复了上游内部 ID 的全部歧义，也不代表不同账号的所有学习数据已完全隔离。

会话 ID 包含账号，但记忆检索还受 MaiBot 的 `[a_memorix]` 配置控制：默认 `global_memory_sharing_enabled = false`，未配置共享组时按当前会话收敛；开启全局共享或跨会话共享组会改变这一边界。同步保留这些非受管配置，不把“账号会话 ID 不同”说成无条件的记忆隔离。

人物画像以 `platform + user_id` 为键，同一平台上的同一用户在多个账号间共享画像；当前固定版本没有账号级画像隔离开关。原生旧聊天历史迁移的来源标签和部分 metadata 格式不满足按会话召回的条件，不能把导入历史等同于可检索记忆；本接入不自动导入 Pallas 旧历史，也不修改该迁移器。

桥配置从现有合并配置读取，手动写入 `config/pallas.toml` 的 `[env]`；WebUI 落盘的同名键仍具有更高优先级。

| 配置键 | 含义 |
| --- | --- |
| `MAIBOT_BRIDGE_ENABLED` | 默认 `false`，显式开启才连接 |
| `MAIBOT_BRIDGE_URL` | Legacy WebSocket 完整地址，通常以 `/ws` 结尾 |
| `MAIBOT_BRIDGE_BOT_ID` | 旧版单账号配置；与 `MAIBOT_BRIDGE_BOT_IDS` 互斥 |
| `MAIBOT_BRIDGE_BOT_IDS` | 多账号非空 JSON 列表，例如字符串 `'[100001,100002]'`；不会自动接管未登记账号 |
| `MAIBOT_BRIDGE_GROUP_IDS` | 所有登记账号共用的非空群白名单，例如字符串 `'[700001,700002]'`；各账号仍受原群开关与权限限制 |
| `MAIBOT_BRIDGE_PLATFORM` | 与服务端路由一致的平台标识 |
| `MAIBOT_BRIDGE_TOKEN` | 可选鉴权值，不写入日志或公开配置 |

生命周期在发送队列就绪后非阻塞地挂接桥，由单一后台任务建立连接；握手最多等待 10 秒，首次连接总截止为 60 秒，截止后保持归属且报告失败，需显式停止/重启重试。成功连接后的断线使用有上限的指数退避重连，旧连接关闭后才建立下一条；断线期间仅采集、不缓存补发、不回退旧聊天内核。就绪检查以当前真实 WS 连接为准，不以历史握手成功为准。静默操作先拒绝收发并关闭连接，仍保留 scope ownership；最终停止成功后才释放归属，已进入 Pallas 发送队列的数据不撤销。

私有控制接口只使用 `maibot-control-v1` 用途凭据，提供 `control/status`、`control/quiesce`，不向 MaiBot 或浏览器下发该凭据。请求先鉴权，再执行 2 KiB 字节限制。`maibot-native-control-v1` 状态以当前真实 WS、未静默状态组合 `component_ready`，不依赖 Pallas 模型、Provider 代理或插件租约。HTTP 层不核实受管 OS 进程归属，保持 `complete_ready=false`；统一启动器另行结合进程归属判断。`model_invocation_verified=false` 明确表示健康检查不调用模型，也不证明供应商可调用。

当前仅支持纯文本，去重窗口只在进程内有效；无离线补发、跨重启去重、媒体桥、旧记忆迁移或语义风格 Hook。共享核心人设可通过下述显式同步迁移；DB 中的账号行为权重、学习别名和群风格未做完整迁移。协议服务端回环与模拟 dispatch / 发送队列测试不能代替真实 MaiBot 和 QQ 联调。

### 同域 MaiBot 控制台代理

`/pallas/maibot/` 在 Pallas WebUI 的 SPA catch-all 之前注册，HTTP、静态资源与 WS 均先验证真实控制台会话 Cookie，再交由 MaiBot 原生登录鉴权。API Key、查询参数或原生 WS token 不能代替 Pallas 会话；写请求检查同源 Origin/Referer，WS 强制同源并周期重验会话与受管进程身份。

代理仅访问受管实例配置的字面量 loopback 地址，不接管外部实例。浏览器原生 Cookie 为 `pallas_maibot_session`、Path 为 `/pallas/maibot/`，上游映射为 `maibot_session`；设置、删除与安全属性一并处理，Pallas Cookie、API Key 和内部 token 不外传。仅改写该前缀内的原生重定向，拒绝外部跳转；资源缺失不伪装为 SPA HTML。HTTP 请求体上限为 101 MiB，WS 单消息上限为 4 MiB，断连关闭上游流。

代理提供传输与会话隔离，不证明模型可调用，也不限制原生模型或插件管理；本机管理员、可信插件代码及目标监听端口的 OS 归属不由该代理沙箱化。缺少可核实的受管进程或合法目标时返回 503。

### 自研 agent 入口退役

Pallas 的旧聊天提交与 kernel 调度不再接受生成请求，遗留 RWKV 聊天不再访问 AI Runtime 聊天端点。旧任务类型 `llm_chat`、`ollama`、`chat` 不再登记到本地或 Redis；历史记录仍可被 callback 原子领取，随后终止，不获取 Bot、不写入对话结果、不发送文本/语音/失败提示。媒体任务 `draw`、`sing`、`play`、`request`、`tts` 保持原回调能力。

旧聊天工具 HTTP 入口不再默认注册，不能将其直接复用为 MaiBot 工具网关；共享工具注册表和显式命令执行仍保留。非 LLM Repeater fanout RPC 与通用跨 worker 发送、命令动作保持可用，并沿用原权限和桥归属检查。`LLM_CHAT_ENABLED` 等共享出口配置继续控制 Pallas 的 Embedding、标注等能力，不作为旧 LLM agent 的复活开关，也不代替独立 MaiBot 的运行管理。

### 可选统一启动（Linux）

`pallas maibot install` 安装固定版本的独立源码环境、提及与启动兼容补丁及同域前端补丁，并构建、校验子路径前端产物；成功安装不自动同意条款或启动实例。原生模型管理不需要安装 Pallas Provider 代理插件，缺少该插件不影响安装完成。旧实例中的代理资产仍须核对身份和内容哈希；退役辅助函数只将已验证副本原子归档到实例内、插件扫描目录外，保留可恢复文件，不删除用户插件。调用方须在停机、完成模型迁移和最终配置校验后、启动前执行归档；未知目录、重复插件 ID、符号链接或外部改动拒绝处理。维护者阅读当前条款后，以 `pallas maibot accept --eula --privacy` 显式确认；托管只读核对确认记录，不代填同意或升级确认，不支持将 MaiBot wheel 实例作为受管源码实例。

托管显式启用本地 dashboard，启动前校验子路径源码及构建产物，不回退到未适配的 dashboard 包。原生自更新可能改变固定 pin 或补丁内容，导致下次托管预检拒绝；升级运行时需重新核对补丁、配置版本与条款，不能将原生自更新成功视为托管兼容已验证。

受管进程仅继承系统路径、区域设置、临时目录和证书等必要环境，并显式设置提及平台；不继承 Pallas 数据库连接、上游密钥或任意应用环境，也不注入 Provider 代理地址或 token。模型凭据通过一次性迁移后的原生配置读取。启动禁止生成字节码缓存。静态源码、补丁、旧资产身份、条款及 WS 鉴权检查先于迁移；在实例锁内完成迁移、实际原生配置预检和旧代理归档后才创建 MaiBot 进程。

除上一节桥配置外，手工设置以下 `[env]` 键：

| 配置键 | 含义 |
| --- | --- |
| `MAIBOT_MANAGED_ENABLED` | 默认 `false`；开启托管必须同时开启有效桥 |
| `MAIBOT_MANAGED_DIR` | 已准备好的 MaiBot 源码实例目录；相对路径以 Pallas 仓库根为基准 |
| `MAIBOT_MANAGED_PYTHON` | 可选独立解释器路径，默认实例的 `.venv/bin/python`，不复用 Pallas 环境 |

托管要求桥地址为本机明文 `ws://127.0.0.1:端口/ws`（也支持 `localhost`、`::1`），与实例 `[maim_message]` 的监听端口及地址族相符；远程地址、其他路径、URL 内凭证或查询参数均拒绝。前后台模式共用受控子进程协调器：先启动 Pallas 并等待已鉴权的 control API，再启动 MaiBot，最后核对当前桥 WS、同一 control runtime 和两端 OS 进程身份。启动就绪等待默认 60 秒，不以 TCP 端口可连接代替桥握手，也不证明模型可用；未知活进程或已占用端口拒绝接管。关闭托管时保留原有前台 `runpy` 路径。

等待 control API 就绪时，每轮从当前会话根密钥重新派生内部凭据，成功认证的凭据用于后续组件检查与启动回滚。首次控制台初始化仍正常轮换会话密钥并撤销旧凭据；根密钥不可读取或无效时失败关闭，不回退到启动前缓存的凭据。

继续使用 `uv run pallas run -d`、`uv run pallas stop`、`uv run pallas restart -d`、`uv run pallas status` 和 `uv run pallas logs`。Pallas 已运行时才新启用托管，必须 restart；已挂接的桥可在断线后自动重连。停止按“桥静默且保留归属 → 停止已核实的 MaiBot 进程组 → 停止 Pallas → 停止辅进程”执行，给予 MaiBot 约 55 秒优雅退出。启动失败只回滚本次新建进程；无法核实的存活 PID 不发送终止信号，停止未确认时阻止 restart。

运行文件位于 `data/pallas_maibot/run/`，日志为 `data/pallas_maibot/logs/maibot.log`。进程身份依赖 Linux `/proc` 核实，不支持的平台拒绝启用；无法核实的活 PID 不接管、不发送终止信号。这里只保证串行重复启动的幂等，不承诺并发 CLI 启动、跨平台托管、无主孤儿组自动清理或逃逸到新 session 的孙进程回收。无法安全停止的残留需人工确认处理。

### 共享人设与模型一次性迁移

受管实例首次启动默认将旧 Pallas 模型配置迁入 MaiBot，避免升级后重新填写模型和密钥；`[env]` 的 `MAIBOT_CONFIG_SYNC_ENABLED = "false"` 可显式跳过迁移、使用自行准备的原生配置。只操作已停机且身份可核实的受管实例，不替用户接受协议，不修改外部实例。迁移与启停共用锁；转换或最终预检失败不标记迁移成功、不启动实例。

- 人设读取当前共享基础提示词，包括有效的 append/replace 覆盖，写入 `personality.personality`；通称写入 `bot.nickname`、`bot.alias_names`。不调用 DB 人格编译，不把酒后状态、旧 agent 工具治理或行为指纹混入目标，也不安装风格指导 Hook。
- 导入模型名册、服务商地址及密钥，按旧协议转换为 MaiBot 原生 `openai`、`openai_responses` 客户端；不将不支持的协议伪装成 OpenAI。多密钥展开为原生候选，按旧主备顺序生成原生 `sequential` 列表；它每次从首项尝试，不等价旧轮换。真实用户配置保留；原生初始化模板中的占位服务商和默认任务不是已配置模型，应由迁入路由接替。
- `replyer`、`planner` 接旧聊天路由，`utils` 接旧低级任务路由；可迁移的远程文本 Embedding 使用原生模型配置。本地进程内后端、stub 及无等价协议不虚构可用结果。无法迁移的条目以不含凭据的警告提示；没有可用核心任务时失败，保留重试机会。
- 迁移完成后，模型、密钥、重试、预算、插件与各任务分配均由 MaiBot 原生配置/WebUI 管理；后续启动不再读取 Pallas 旧模型源，也不覆盖原生编辑。Pallas 的开关与每日额度不再约束 MaiBot 请求，差异见 [LLM 输出路径](llm-output-path.md#maibot-原生模型与预算)。只读预检检查当前原生引用和核心任务，不施加旧代理的 reasoning、ASR 或图片限制。
- 同步仅接受已核对的目标版本：`bot_config.toml` 的 `[inner].version` 为 `8.15.47`，`model_config.toml` 为 `1.17.24`；版本变化需更新适配，不伪造上游版本。

首次迁入保留非迁移字段与注释；已有 v1/v2 迁移记录须核对旧形状后升级。备份为同目录的 `*.toml.pallas-backup`，不会覆盖内容不同的既有备份；配置目录、目标和备份不接受符号链接。原配置、迁入文件及备份可能含凭据，目标、临时文件与备份均使用 `0600`，不进入日志。`.pallas-managed.json` 的 v3 记录仅表示“已迁移”，不再承担持续字段所有权或预算合同。

重复启动不重新导入；dry-run 不落盘。两文件先完成渲染与原生引用校验再替换，普通失败回滚原文件；进程在跨文件替换中被强制 KILL 的事务恢复不在保证内。静态校验不调用供应商，也不证明密钥有效、账号余额或模型在线。

### 源码与第三方许可

受管源码固定来自 https://github.com/MaiM-with-u/MaiBot/tree/062d45cf8bd4272ac57d7ec03fcf405e5a458211 ，保留上游 GPLv3、EULA、隐私文本和第三方许可文件。Pallas 的提及与启动兼容改动位于 `pallas/product/agent_bridge/native_compat.py`，前端子路径改动及逐文件哈希位于 `dashboard_compat/front-end.patch`、`manifest.json`；它们不修改原生聊天、记忆或预算内核。

MaiBot 主程序为 GPLv3，Pallas 为 AGPLv3；A_memorix 默认 AGPLv3，其面向 MaiBot 项目的额外 GPL 授权不能泛化给任意衍生分发；字体还需保留各自 OFL 等许可。独立进程不免除许可义务。若再分发修改后的源码、前端产物或镜像，须随附修改声明、适用许可及构建所需的对应源码，不能只给上游链接或只按主程序许可证概括全部第三方资产。

## 出站发送队列

发送队列的 `depth` / `depth_live` 统计所有已接纳任务，包括排队、执行与退避中的重试，`max_depth` 限制接纳总量。高优先级发送在满载时等待至 `PALLAS_SEND_QUEUE_ENQUEUE_TIMEOUT_SEC`，超时明确失败；低优先级丢弃策略不变。停止时先拒绝新任务，结束容量等待者与已接纳调用，并取消延迟重试；重启会建立新生命周期，旧重试不会进入新队列。回执超时仍按“结果不明确”处理，不盲目再次发送。

同一账号的最小发送间隔由每账号的异步锁串行保护：等待与时间戳更新在锁内完成，真正的 adapter 调用不持锁，因此不同账号之间仍可并行。`send_queue_status()` 的 `workers` 是配置目标值，`workers_running` 是当前实际运行的 worker 任务数；worker 任务只在启动时创建，调整数量需要重启。启动时关闭的发送队列不会安装发送补丁，运行期重新开启同样需要重启。发送队列配置统一读配置快照，边界为 `max_depth` 32～4096、最小间隔取整数毫秒（0～2000）、worker 1～16、入队超时 0～30 秒；前三项按边界截断，入队超时超过 30 秒会校验失败。完整停止后账号节流锁属于旧事件循环，会随停止流程一起释放，跨事件循环重启不会复用旧锁。

## 档位与配置热载

命令、闲聊、数据库、外呼各档位的 controller、占用计数与等待者属于运行期资源。WebUI 保存配置或插件元数据刷新只清空路由映射与前缀缓存，并在原 controller 上应用新的上限：已持有档位的执行不会被打断，下调上限后新请求按新上限阻塞，释放后占用归零。重新安装或替换 controller 会让旧任务的 release 落到新对象上，因此不允许在刷新时重建。

上限随配置快照热载：准入入口发现新快照（例如分片 worker 从磁盘 revision 看到配置变化）时原地同步上限，不需要广播或重启；同步只比较配置值，不覆盖聊天档的自适应扩容。

`PALLAS_DISPATCH_LANES_ENABLED` 是启动开关：进程首次初始化档位时读取一次，之后 wrapper 与准入使用同一运行态，不会因保存期间读到不同值而出现“未计数却释放”。关闭期间新请求直接放行、已持有档位照常释放；启动时关闭后需重启才能开启。storage 档位在 PostgreSQL 压力下动态减半，属实时判断；PG 连接池容量与按舰队规模计算的默认上限在配置快照生成时确定，改动这些启动期参数需要重启。

## fallback 与 continuation

fallback 表示 direct **没有处理**本次消息，由 matcher 接管；continuation 表示 direct **已经处理**，但业务明确要求 matcher 继续运行。两者互斥。

常见 fallback 原因包括权限不满足、玩法当前未激活或 handler 约束不成立。continuation 只用于同一消息确实需要 direct 与 matcher 协作的少数场景，不应作为迁移期间的默认保险开关。

## 运行指标

入口持续维护不含消息正文的聚合 ingress 指标，包括消息量、`matchers_selected`、耗时与 direct/matcher 完成结果。它们用于发现过载和选择后续迁移候选；不再写入逐消息的试验 JSONL 或保留灰度差异记录。

## 插件归属与渐进接入

每个命令声明包含稳定的 `handler_id`、插件 `module`、精确文本或前缀集合和 `command_id`。`module` 用于生命周期清理和候选归属，`command_id` 复用现有权限配置。同模块内相交的精确文本/前缀声明会在构造快照时跳过；多个 direct handler 仍声称同一条消息时，planner 不猜测胜者，而是保守交回 matcher。

迁移单位是**命令**，不是插件：一个插件可以让高频、精确、单次处理的命令走 direct，同时保留救人、补枪、状态 matcher 或多步会话等复杂路径。社区插件可以永久只使用 matcher；只有确实需要缩短高频命令路径时才接入公共 API。

## 代码位置

| 职责 | 位置 |
| --- | --- |
| 插件公共声明与结果类型 | `pallas/api/runtime/__init__.py` |
| planner、registry、模型与提交器 | `pallas/core/platform/message_runtime/` |
| durable work result 提交 | `pallas/core/platform/work_jobs/` |
| NoneBot 入站衔接与路径指标 | `pallas/core/platform/ingress/` |
| direct / matcher 历史指标展示 | `packages/pb_webui/` |
| 公共 API 契约测试 | `tests/api/runtime/` |
| 内核运行时测试 | `tests/platform/message_runtime/` |

对外接入示例见 [`pallas.api` Cookbook](/developer/plugin-development/pallas-api-cookbook#精确命令与统一运行时)；用户能感知的消息流程见[核心概念](/guide/concepts#通信路径)。

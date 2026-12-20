# 统一消息入口架构

本页面向维护 Pallas-Bot 内核与内置插件的开发者，说明统一运行时如何在 `direct` 与 NoneBot `matcher` 之间规划消息，并统一提交可见副作用。插件作者应依赖 [`pallas.api.runtime`](/developer/plugin-development/pallas-api-cookbook#精确命令与统一运行时)，不要直接导入本页提到的内部类型。

这套入口不是对 NoneBot 的整体替换，不要求所有插件迁移，不改变现行统一运行时。Bot 账号数量与消息选择 direct 还是 matcher 是两个维度。

## 复读屏蔽词

发送队列遇到明确的 `bot_not_in_group` 后清理群在线缓存，按群和账号在本进程暂停投递 45 秒，最多保留 512 对。重新收到该群消息可提前恢复。已在途请求不撤回，本地拦截计入 `removed_group_skips`，不计为协议调用失败。

普通接话按当前群和实际回复账号在候选选择与回复准备时复查近期文本。`duplicate_reply` 按回复记录中的轮次标记倒查，同一轮的多个片段共享一轮；设为 0 时不查历史。任一片段重复则跳过整份普通计划。连续复读通过 `pick_path=continuous_repeat` 识别，沿用连续复读判断。回复记录在生成片段时写入，并不代表协议端已成功送达。

复读候选的正、负缓存按目标群和账号隔离；账号的屏蔽词、性格或近期回复导致的空结果不影响另一账号。关闭某类缓存后，查询时丢弃该类旧条目。普通跨群接话按关键词统计通过筛选的不同来源群，同群多条记录只计一次。逐条检查 @、换行、图片、近期重复和屏蔽词后才进入候选池与联动池。点名、醉酒的原有阈值策略不变。

连续复读和教学共享连续性判断：忽略在线 Bot 和配置的忽略账号，它们既不计数也不打断人类消息序列。当前消息来自忽略账号或正文为空时不触发连续复读。历史从最近一条倒查，遇到不同内容或达到阈值即停。群活跃度只取最近 12 条有效消息。

消息审查开启时，复读和主动发言筛选历史语料，并在发送前按实际发送账号和目标群复查。出站只检查全局本地词库、Bot 和群追加词，不调用远程审查，也不删除历史语料。

## 投递调度与失败

普通复读和多账号联动各自在进入 `send_repeater_answers` 时按单调时钟设置 8 秒首段窗口（沿用复读冷却时长）。包含预处理、拟人等待、队列准入、排队及账号节流，不含之前的检索和联动错峰。出队、节流后和重试前复查；若风控冷却或退避将耗尽窗口，提前结束并释放容量。`expired` 统计过期或已确定无法赶上窗口的发送；已发起的调用不强行取消，首段成功后不限制剩余分段。未指定窗口的普通命令不受影响。

发送队列先按 API 优先级排序，正文优先于互动。同级按目标群或私聊用户分轮，每个目标一轮取一条，同轮按入队顺序取出。多个账号向同一群发送时共享轮次；重试重新排队。目标无积压时释放轮次记录。调度只影响已入队项，不抢占在途调用、不预留准入容量，也不保证多个 worker 的完成顺序。

复读与多账号联动共用发送处理。协议端限流时结束该账号本轮发送，媒体下载失败或无效消息跳过当前片段；这些错误不触发语料禁用。被移出群时仍清理账号缓存，其余拒绝沿用安全模式判断。

发送队列将协议端明确报告的媒体下载 HTTP 400、410 和目录缺失的系统表情归为无效消息，停止原样重试。其余下载失败沿用有界重试，包括可能延迟可见的 404。回执超时仍按投递结果未知处理。

## 申请事件

`request_handler` 将符合自动同意条件的好友申请与群邀请按账号写入 `data/request_handler/auto_<账号>.json`，保存队列、每日计数和下次执行时间。定时任务每 10 秒检查在线账号，执行前复核开关、当日额度与待处理申请的 flag，复用人工审批入口。手动处理或被替换的申请跳过。

自动审批完成后将结果写入同一账号的状态文件，追加时保留最近两天的记录。`digest` 每分钟检查最近一次日报结算时间，按接收人记录成功投递的日期，部分失败时只重试未送达者。日报不注册快捷审批上下文。

## 主流程

同一条群消息在联邦归属判断、认领和拒绝日志中复用首次命令车道判定，避免等待期间对端能力刷新导致归属变化。本地专用命令和已指定账号的消息仍跳过联邦归属。

入站快照沿用最小账号计数。`early_gate_capacity` 只统计本地主持快照与活动检查未启动，联邦认领拒绝仍归联邦统计。`early_not_at_target` 只统计未被指定的账号；自身消息、别名让位、梦境主持分别计数。复读入口独立统计自身消息。合并旧快照时缺失字段按零处理，旧数据不追溯重算。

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

入口位于现有 OneBot / NoneBot 入站门控之后。它保留协议适配、插件加载和 NoneBot 生命周期，只将适合的消息提前交给受约束的 direct handler。`ActionCommitter` 负责 direct 的结构化结果；matcher 仍按 NoneBot 语义执行，二者随后共用发送队列等既有设施。复读 direct handler 不接管正文已点名本牛通用或专属别名的消息，交回后续链路处理。

入站门控中的主持活动判定保留同步规则与原执行顺序；可能访问 Redis 的联邦决策经 `fast_path.run_gate_blocking` 在专用线程池执行，避免 socket 等待阻塞消息事件循环，也不与默认 executor 的 DB / 文件调用争抢线程。该池有 6 个 worker、最多 12 个排队任务；最多 64 个调用等待准入。250ms 初始 deadline 从调用开始计时，覆盖准入等待和 executor 排队；到期时任务尚未开始则跳过并返回未开始结果。联邦 claim 另从 Redis 操作实际开始时计运行超时；到期即保守拒绝，但同步操作仍可能在后台完成。因此池满、排队超时或运行超时都不会套用 Redis 错误的 fail-open 策略，过载时可能丢弃本条消息。gate 池归属首个使用它的 event loop，其他 loop 会保守拒绝，且不会因关闭而转移或重建。黑名单快照轮询的远端世代 GET 与变更通知 INCR 也在工作线程执行；本地快照 patch 仍先立即生效。

取消或关闭时，尚未开始的 gate 任务会跳过；已经运行的同步 Redis 操作无法强制取消，调用方停止等待后它仍可能完成并写入 claim。关闭不会等待这些在途线程，也不会重建已关闭的 gate 池。

若 `ThreadPoolExecutor.submit` 在入队后启动 worker 失败，gate 池会永久关闭并拒绝后续提交；失败任务与已排队任务均保守跳过。因提交结果不确定，失败任务保留准入槽位，直到队列实际出队后再释放，避免重复执行或突破队列上限。

黑名单快照停止或重置时取消后台任务，并等待已提交的 Redis 线程操作结束；生命周期世代校验阻止旧刷新覆盖新快照。线程中的同步操作不能强制取消，线程池排队与 Redis 超时可能延长停止等待，3 秒的后台任务等待不是整个停止过程的总时限。

入站 message_scrub 在全局本地词库之外叠加**群级追加屏蔽词**与**Bot 级追加屏蔽词**：门控只读进程内快照，命中即拦，不查 DB、不发远程请求。群快照与 Bot 快照各自独立（数字 id 相同也不串），保存后当前进程立即 patch；不同部署各自读取本地配置，不会自动同步（加载失败保留旧快照，故障期间不保证硬期限）；加载期间发生的本地 patch 以版本号挡住旧快照回写，清空也增版本以免旧 load 复活。全局总开关 `PALLAS_MESSAGE_SCRUB_ENABLED` 关闭时，群词与 Bot 词一并失效。群内 `添加屏蔽词` / `删除屏蔽词` / `查看屏蔽词` 命令（`packages/blacklist`，默认群管/群主）读写 `group_config.message_scrub_extra`；私聊同命令字读写 `bot_config.message_scrub_extra`，作用于该 Bot 所有群与私聊，仅**当前 Bot 号主**可管理（除可配置命令权限外另有号主硬条件，其它 Bot 号主、未绑定的超管、群管、ACL 与 everyone 覆盖都不能越过；群临时会话不能管理）。两条命令路径写后同样 patch 本进程对应快照，并受每群 / 每 Bot 锁序列化以避免同进程并发丢词；跨部署配置彼此独立，WebUI 整数组保存仍按后写覆盖。严格合法且已授权的命令在入站即被标记，只放行准确目标 matcher（群与私聊同命令字互不串号），并在 run_preprocessor 围栏跳过其余 matcher，避免落入 LLM / 复读 / direct runtime。

## Matcher 候选路由与前缀边界

菜单中 `trigger_scene` 为「自动」或 `command_trigger: False` 的行为说明不生成命令前缀和精确路由。例如「群内 @牛牛 发消息」不占用「群内」开头的闲聊。显式命令、matcher 命令词和原有点名判断独立生效；私聊命令仍受复读学习保护。

每个事件首次选出非空 matcher 列表时读取派发批量，群消息同时读取过载阈值。后续优先级复用这两个值，下个事件重新读取。闲聊筛选跳过命令索引未命中时的回退策略。

matcher 候选路由从插件元数据、群命令菜单与 matcher 命令词构建独立索引。普通 `command_prefixes` 保持前缀匹配；插件可用 `command_prefix_boundaries` 将已声明前缀标为边界命令，只在消息恰好等于前缀或后接空白时选中路由。此字段只修饰已有的前缀声明，不会单独注册路由；标点不算分隔符。边界前缀在插件间分别归属，避免一个插件的快捷指令宽松前缀替另一个插件选中 matcher。

## 规划与执行

direct 路径按以下顺序工作：

1. 入站层从事件构造 `MessageContext`，记录账号、群、消息文本、路由候选等本次处理所需信息。
2. 生命周期从 `pallas.api.runtime` 的精确文本或前缀命令声明构造 registry snapshot。运行中的一次规划只读取该快照，不让插件注册变化破坏当前决策。
3. `MessagePlanner` 根据消息分类、路由候选与 handler 声明生成 `HandlingPlan`。只有唯一且满足约束的 direct handler 才会进入 direct 执行；其他情况明确交回 matcher。
4. `MessageRuntime` 执行 handler，并将公共 `DirectCommandResult` 转换为内部 `HandlingOutcome`。
5. `ActionCommitter` 统一提交回复、持久任务、多 Bot 动作和完成效果；提交结果随后写入 telemetry。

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

durable work handler 可以返回 `DirectWorkResult`，其中的 `DirectBotAction` 由 work auxiliary 按顺序交给现有 `bot_action` 设施，由统一运行时中的本地 Bot adapter 投递。handler 在返回结果前失败仍使用 work job 的重试策略；结果提交一旦开始便可能已经产生可见动作，此后失败会直接 dead-letter，不再重跑整个 job。

## 出站发送队列

发送队列的 `depth` / `depth_live` 统计所有已接纳任务，包括排队、执行与退避中的重试，`max_depth` 限制接纳总量。高优先级发送在满载时等待至 `PALLAS_SEND_QUEUE_ENQUEUE_TIMEOUT_SEC`，超时明确失败；低优先级丢弃策略不变。停止时先拒绝新任务，结束容量等待者与已接纳调用，并取消延迟重试；重启会建立新生命周期，旧重试不会进入新队列。回执超时仍按“结果不明确”处理，不盲目再次发送。

同一账号的最小发送间隔由每账号的异步锁串行保护：等待与时间戳更新在锁内完成，真正的 adapter 调用不持锁，因此不同账号之间仍可并行。`send_queue_status()` 的 `workers` 是配置目标值，`workers_running` 是当前实际运行的 worker 任务数；worker 任务只在启动时创建，调整数量需要重启。启动时关闭的发送队列不会安装发送补丁，运行期重新开启同样需要重启。发送队列配置统一读配置快照，边界为 `max_depth` 32～4096、最小间隔取整数毫秒（0～2000）、worker 1～16、入队超时 0～30 秒；前三项按边界截断，入队超时超过 30 秒会校验失败。完整停止后账号节流锁属于旧事件循环，会随停止流程一起释放，跨事件循环重启不会复用旧锁。

## 档位与配置热载

命令、闲聊、数据库、外呼各档位的 controller、占用计数与等待者属于运行期资源。WebUI 保存配置或插件元数据刷新只清空路由映射与前缀缓存，并在原 controller 上应用新的上限：已持有档位的执行不会被打断，下调上限后新请求按新上限阻塞，释放后占用归零。重新安装或替换 controller 会让旧任务的 release 落到新对象上，因此不允许在刷新时重建。

上限随配置快照热载：准入入口发现新快照（例如运行时配置快照变更）时原地同步上限，不需要广播或重启；同步只比较配置值，不覆盖聊天档的自适应扩容。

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

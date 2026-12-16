# Bot 内置 Agent 生命周期

Pallas-Bot 的普通 LLM 聊天在 Bot 进程内完成。本文说明维护者修改这条路径时的职责边界和排查入口。

用户侧的配置和能力选择见 [LLM 对话、媒体与 AI Runtime](/guide/ai-runtime-choice)。

## 一次对话如何执行

![Pallas-Bot LLM Agent 生命周期：触发判定、上下文装配、本轮决策、kernel、输出护栏、投递与异步沉淀](/assets/agent-lifecycle-overview.svg)

| 环节 | 责任 | 主要位置 |
| --- | --- | --- |
| 消息入口 | 将 `@` 聊天或接话请求转换为 LLM 任务 | `packages/llm_chat/`、`packages/repeater/` |
| 任务决策 | 根据场景、开关和抽签决定是否进入生成路径 | `pallas/product/llm/kernel/` |
| 上下文装配 | 组织会话、人格、记忆和知识上下文 | `pallas/product/llm/assembler/context.py` |
| 工具装配 | 按场景选择工具，携带已激活的延迟工具 | `pallas/product/llm/assembler/tools.py`、`tools/registry.py` |
| 工具循环 | 执行 tool call，将结果回填给模型继续生成 | `pallas/product/llm/tool_loop.py` |
| 投递与追踪 | 发送结果，并记录状态、工具调用和拒绝原因 | `pallas/product/llm/delivery.py`、`kernel_runner.py`、`runtime_debug.py` |
| 回复后沉淀 | 异步写入会话、表达与记忆数据 | `pallas/product/llm/memory/`、`pallas/product/persona/` |

`Pallas-Bot-AI` 不参与这条普通聊天路径。它负责媒体任务和遗留 RWKV；不要为普通 `@` 聊天增加 AI Runtime callback。

## 只读子代理

主会话可用 `agent.delegate` 委派一个独立目标。子代理只接收目标和可选的查询步骤，不继承主会话的消息历史、消息附件或工具审批。它最多请求模型 4 轮，每轮可调用最多 4 个只读工具，最后一轮只生成文本。子代理使用独立的墙钟与 HTTP 尝试预算，执行时间上限为 30 秒，不跟随主会话剩余预算缩短。

主代理可用 `steps` 指定 2–3 个顺序查询（每步最多 200 字），每步仅允许一次工具调用。两步计划可在超时后利用富余的一轮换工具或参数，重复原请求不会再次执行。后续步骤可使用已有证据，不重跑已完成步骤。`checkpoints` 返回步骤序号、工具名与执行状态，不包含参数或原始结果。全部超时不生成产物，部分超时会标记缺失步骤。未传 `steps` 时走下述自由查询流程。

显式指定 `background=true` 时使用后台工具队列。分步调研每步结束后按当前执行标识保存状态和已脱敏的工具摘要（最多 160 字），不保存模型对话。启动恢复重新校验工具准入，从未保存的步骤继续；中断时正在查询的步骤可能重做。成功、失败或超时后清除中间摘要，沿原会话回投结果。普通无步骤委派没有分步恢复。任务列表首页 `research` 单独返回当前范围的活跃分步任务归属与状态，不含目标、步骤原文和证据，不计入提醒分页。

可用工具限于通过注册表准入的只读工具：内置 `time.now`、`web.search`、`web.fetch`、`memory.search`、`memory.image.search`、`person.profile.query`、`chat.history`、`chat.recent_summary`，以及实现了只读能力标签的插件命令工具。子代理不能继续委派、调用副作用工具或发送消息。网页搜索仍需要配置搜索后端。

单个工具返回 `tool_timeout` 时继续处理同批调用。若当前或此前批次已有成功结果，模型可以继续综合，文本产物标注部分结果和超时工具；否则返回超时错误。其他工具错误、权限拒绝、整体超时或预算耗尽仍终止任务。工具参数的嵌套对象也检查 `required`，错误路径包含数组下标。

## 工具与可见性

控制台通过 `tasks/pause` 暂停或继续待执行的提醒和会话唤醒。写入在任务锁内核对归属和当前状态。`paused` 仍属于未完成，可取消但不能领取；暂停时以 `run_at - updated_at` 保存剩余秒数，恢复时同步顺延触发和过期时间。后台结果回投和已经领取的任务不支持暂停。

后台工具领取任务时，在文件锁内核对任务编号、状态和上一次执行标识 `attempt_id`；旧记录没有该字段时按空值匹配。领取成功生成新标识，完成、失败和超时写回也核对标识。过期调度不执行，旧执行不回投。普通重复受理不接管运行中任务，只有启动恢复可接管。标识不能撤销已发出的外部请求，有副作用的工具仍需自行保证幂等。

工具注册表保存名称、参数、能力标签和可见性。选择性装配未命中能力域、软召回或已激活工具时，仅保留可选的 `tools.find`，不强制模型搜索。关闭工具、禁用发现入口或识别成插件命令时不做兜底。只有内置发现工具的成功结果可以激活匹配项，搜索与激活都检查工具准入与审批。LLM 状态分别统计兜底、搜索、无匹配、失败和激活次数，不保存搜索词作为统计标签。

| `visibility` | 控制台文案 | 行为 |
| --- | --- | --- |
| `visible`（默认） | 相关即带 / 话题相关就带上 | 意图域命中后随场景注入 |
| `deferred` | 触发才带 / 说到触发词才带上 | 仅自身 hints 命中，或经 `tools.find` 激活后注入 |

盘点口语（如「你会啥」「有哪些…」）会额外打开查询通道：注入 `tools.find`，并对命中域内的只读/清单类工具本轮忽略 deferred，避免空口编造能力。插件可在 `llm_command_tool_row` 声明 `capabilities=["read_only"]`；未声明时按工具名（list/search/…）启发式推断。

模型需要低频能力时，可以调用 `tools.find`。匹配到的延迟工具会加入同一用户轮次的下一次模型请求，并在短时间内保留给同一会话范围；每批调用仍按请求前冻结的 schema 准入，因此不能在发现工具的同一批 tool call 中立即执行新工具。缺参启发式生成追问提示；命中任务类请求但缺少时间参数时也会记录待补状态。副作用工具仍经过既有安全和确认策略；被拦截的原因会写入运行追踪。成功副作用后的自由生成文本会静默丢弃；显式 `chat.reply` 仍可发可见回复，其语义是否重复由提示词约束，系统不做自然语言语义判定。

工具调用在 handler 前按 schema 校验必填参数；缺参时不执行 handler，而是在进程内记录待补草稿（按 `bot/group/user` 隔离，10 分钟过期）。下一轮仅原用户可见该工具及待补提示，新参数合并并覆盖旧值，补齐后按实际执行参数去重，成功后清理；用户发送简短取消语（如「算了」「取消了」）时先清理草稿，其他用户或群的话不会补全、取消或覆盖原草稿。

需要人工确认的工具（`approval_required`，如 `task.create`、`task.cancel`、`person.profile.correct`、MCP 副作用工具）在完整参数首次触发时只记录待确认草稿并返回 `approval_required`，不执行 handler；下一轮当前用户明确确认（如「确认」「好的」）后，系统只在工具名与参数完全一致时授予本次执行权限，执行成功后清理草稿。参数被改写或用户取消时不会沿用旧授权；其他群友不能确认或取消。`task.wait`/`task.schedule` 的显式原始消息授权仍然直接放行，不走二次确认。

超过 4000 字符的工具结果或带图片引用的结果会在进程内保存（按会话主体隔离、1 小时过期、每主体最多 20 条，并受全局条数和字节限额约束），上下文只注入结果编号、预览和关联图片编号；原用户可调用 `tools.read_result` 按 result_id/keyword 或分段回查保留的原文，超限截断会明确标记；图片通过 `tools.send_result_image` 按结果关联的 image_id 发送，每个结果图片在成功投递后不会重复发送，无法投递时返回明确失败提示。压缩和回查不伪造未展示内容。同一批多个工具各自记录成功或失败结果，单个失败不会吞掉其他成功结果；只读工具遇到超时/限流等可恢复错误至多重试一次并记录 `tool_retry_count`，副作用工具不自动重试，仍受重复调用与查询预算约束。

长结果预览按本轮问题在本地匹配字段值和句段，优先摘取相关原文，最多 1200 字符，不额外请求模型。预览可能省略上下文，核对细节时应按结果编号回查。预览的长度限制不改变原文存储上限或图片投递状态。

显式后台工具任务在受理时只返回任务编号与状态，不宣称完成；同一会话主体携带相同 `idempotency_key` 的重复受理复用已有任务，不重复调度。联网工具可在参数中传 `background=true`（或由工具 metadata 的 `background_tool_names` 指定）转入后台，调用参数中的 `background` 标志会在校验后剥离，不进入 handler。后台任务进入终态后结果不可被迟到或重复的失败/完成回调改写，也不再次生成事件；完成时会把结果计入 `task_store` 的 `background_result` 唤醒任务并回投原会话，原会话下一次工具轮询也会收到同一事件（事件被回投确认或工具轮询消费后只交付一次）。媒体 AI callback 的非法状态在领取任务前拒绝，已领取或终态任务不会被重复回调再次投递。

WebUI 可覆盖单工具的描述、hints 与可见性（**AI 配置 → 接话 → 工具**）。联网搜索工具 `web.search` 可配置 Keenable、DeepSeek 独立 Search API，或 `WEB_SEARCH_API_URL` + `TAVILY_API_KEY`（Tavily 或其它兼容接口）；多个后端按 Keenable、DeepSeek、兼容接口的顺序回退，见 [AI 扩展 · 联网搜索](/guide/ai#联网搜索)。

新增工具优先复用注册表与能力标签，不要绕过工具循环直接在消息入口执行。

## 记忆和检索

上下文装配会按开关读取会话、群记忆、关系便签和知识源。检索模式由 `effective_vector_retrieve_mode` 决定：

- 配置 `stub` embedding，或 embedding 调用失败时，使用关键词检索。
- 配置并成功调用真实 embedding 时，才使用向量或混合检索。

这是运行时降级策略，不应把配置中的 `hybrid` 直接当成实际检索方式。排障时查看运行追踪和 [LLM 与 AI 运维](/maintainer/operate/llm-and-ai)。

群记忆条目按 `bot × group` 存储，读取范围由 `pallas/product/llm/memory/scope.py` 统一解析：本群、Bot 全局（`bot_global`）与开启 `memory` 能力的直接互通组；旧截断来源名在读取端归并到稳定来源，教导保留 `teach` 分类。图谱关系与普通记忆统一按分数阈值参与主排序，命中结果带权重/置信度与时间衰减，来源标为【相关记忆图谱】。
图谱自动抽取默认关闭，开启 `LLM_MEMORY_GRAPH_EXTRACT_ON_WRITE` 后由后台任务在自动 episode/人物事实写入后异步执行，可用 `LLM_MEMORY_GRAPH_EXTRACT_ON_WRITE_GROUP_IDS` 按群灰度；抽取只保留稳定事实并带可选关系类型、别名与置信度。实体按归一化名称/别名去重，历史重复实体合并时迁移边和分类成员并软删来源；同一主谓关系的新事实会 supersede 旧边。历史记忆可用 `/memory/graph/extract` 的 `offset`/`limit` 分页回填，默认跳过已有图谱关联的记忆。
删除或更正记忆条目会先解除图谱边上的 episode 关联（仅被该条目支撑的边失效），过期记忆支撑的边在检索时过滤并失效；人物事实更正或遗忘会同步失效当前 scope 的对应图谱边。上述操作在写接口返回影响计数；`memory/delete` 与 lifecycle `forget` 支持 `dry_run`/`preview_only` 预览影响，删除同时清理生命周期 overlay。图谱写入后抽取会把保存后的记忆条目 ID 写入边，支持后续追溯。

清醒群聊只在有关系事实或非零好感度时自动生成关系段，已完整转成称呼或沟通提示的事实不再重复展示。此选择只影响[上下文装配](llm-context-injection.md#上下文装配顺序)，不删除便签，也不改变好感度计算和发言门控。

人物事实和旧话题按本轮话题选取。简短寒暄仍保留称呼、禁称和近期会话，但不翻旧事。人物事实先按授权和话题过滤，再选最多 2 条、正文合计不超过 120 字；这不是存储数量限制，也不改变纠正和遗忘流程。

清醒群聊通常只补充一条往事：优先用本群事件，没有合适事件再考虑当前用户在本群的旧话题。明确询问往事时可保留多条。这个限制不占用教导、IP 知识或当前引用的额度，也不启用自动事件写入。

### 接话触发的上下文差异

非 `@` 接话（无 to_me）走感知判定后才进入生成路径。感知触发方式（`speak_trigger`）不同，会话与时间线注入也有差：

| speak_trigger | 触发场景 | 群聊时间线注入 |
| --- | --- | --- |
| `followup` | `@` 后限时窗口内同人补话 | 8 条 |
| `mention` | 消息含牛牛别名 | 8 条 |
| `alias` | 别名硬触发 | 8 条 |
| `ambient` | 无人提及，环境感知抽签接话 | 4 条（短时间线，防话痨偏题） |

仅靠 `followup` 触发时，若原消息的引用 ID 精确命中本群当前消息之前的候选，且发言者既不是当前用户也不是牛牛，本轮就退出，不提交生成任务，也不发低投入短句。若按引用 ID 回查到牛牛发出的原话，即使候选记录冲突，也按引用牛牛处理。明确点名、引用牛牛或自己仍按原流程判断。候选缺失或发言者不明时不猜；为强制引用补造的候选不作判断依据。

`to_me` 及上述硬触发均注入完整群聊时间线；`ambient` 感知接话只注入最近 4 条短时间线，其余上下文（会话、记忆、关系、知识）组装与 `to_me` 一致。实现见 `packages/llm_chat/chat_message.py` 的 `build_recent_group_timeline_context` 调用。

`followup` 下，等待补话与必要性评分共用 `is_topic_followup` 识别完整短追问。「然后呢」不因缺少问号被降级，「然后……」仍可等待补话。这不延长续聊窗口，也不绕过引用对象检查。`vision` 触发后，必要性跳过或当轮规则选择 `PASS` 时不从本地短句池随机发言；正常生成路径不变。

### 人物事实、关系与任务

除传统群记忆条目外，运行时还可维护：

| 能力 | 用途 | 控制台 |
| --- | --- | --- |
| 人物事实 | 群内稳定偏好；跨群复用需同意 | AI 观测 → 人物 |
| 表情包习惯 | 确定性统计群友发送的图片表情，跨阈值后沉淀为「常用表情包：caption」人物事实（`source="sticker_habit"`），随人物事实注入与展示 | AI 观测 → 人物 |
| 关系便签与好感度 | 对用户的稳定关系备注；好感度分档注入对话、低好感度提高静默概率。正文来源：人工教导、规则观察句式、以及好感度 LLM 兜底顺带归纳的稳定特征句（仅限当前消息直接表达的身份/称呼/偏好/关系事实，经确定性准入拦截推断与人格评判，与好感度强弱解耦）；写回好感度前先按上次更新时间结算历史衰减再加增量，避免旧好感回弹；支持「雷点：…」「待跟进：…」结构化前缀并生成行动提示；人物事实更正则由 `person.profile.correct` 按 `person.profile.query` 返回的 `fact_id` 执行 | AI 观测 → 人物 |
| 教学写入防线 | 记忆/关系便签写入前过下流词表 + 贬损教学审查（`vulgar_lexicon.memory_guidance_block_reason`）；裸「记住XX」教学变体拒沉淀；同用户教学式消息短窗累计触发相加热冷却（`teach.py`） | — |
| 怒气与静默 | 按 `(bot, group, user)` 短期累积攻击压力；达到阈值后在统一 ingress 静默，但仍保留时间线消息；24h 内静默 ≥2 次升级为自动群内拉黑并通知号主/超管（私聊失败转邮件兜底） | AI 观测 → 人物 |
| 任务编排 | 提醒、会话唤醒与后台结果到期后主动回投原群或私聊；支持确认创建、查询、列出与取消 | `pallas/product/llm/orchestration/` |

HTTP 契约见 [Agent Platform API](/common/webui/api/09-agent-platform)。主要代码：`pallas/product/llm/memory/`、`sticker_habit.py`、`orchestration/`、`persona/`。

**一次性提醒与到点回投**

LLM 工具、控制台人工入口与后台结果共用 `task_store` 任务存储，支持 `task.wait`、`task.schedule`、`task.create`（统一落到 `reminder`）和 `background_result` 四类可投递任务。任务必须归属 `(bot_id, group_id, user_id)`，私聊的 `group_id` 统一为 `0`；提醒文本去除首尾空白后限 1–200 字，计划时间须在未来 7 天内。`task.create`、`task.cancel`、`person.profile.correct` 等需要审批的工具首次调用会进入待确认草稿，当前用户明确确认后按精确参数执行；群里直接说「2分钟后提醒我喝水」或「定时提醒 <Unix 秒时间戳> 开会」时，消息入口仍可按当前发送者的原始消息直接授予 `task.wait`/`task.schedule` 单次权限。

到期后，调度器在文件锁内领取任务（每类任务只有一个赢家），按原 Bot、群或私聊用户读取会话并生成/整理简短提醒，经过输出检查与投递链路发送；群聊走群消息投递，私聊走 `send_private_msg`。轮询间隔为 15 秒，不保证精准到秒。仅收到投递成功回执才标记完成并写入 `Artifact(kind="reminder")`；超时、离线或投递失败记为失败；领取后进程中断的任务在 5 分钟后标记失败，不自动补发，以免重复打扰。到期后 24 小时仍未处理的提醒会标记为失败。`task.status` 可按 `task_id` 查询，`task.list` 列出当前用户未完成任务，`task.cancel` 在用户确认后取消；查询和取消均按完整三元组隔离。

`packages/llm_chat/startup.py` 与 `packages/help/startup.py` 共用的工具启动钩子每 15 秒在线程池清理旧任务类型/过期记录并调用 `run_due_wakes()`。不再支持的历史 `once`/`research` 等 pending 任务会被标记为 `task_unsupported`；不活跃的旧无主任务不能通过会话工具读取或取消。轮询在文件锁内缓存文件身份与最早待处理时间：文件未变化且未到期时跳过 JSON 解析；文件变化或到期时重新读取。缓存不持有任务正文，进程重启后重新建立；跨进程正确性要求写入方使用同一把文件锁。

`task.status`/`task.list` 通过提示词参与工具选择。查询成功后，工具结果保留提醒正文供当前会话使用；工具日志和 `agent_trace` 的 `result_preview` 只记任务状态。

表情包习惯是独立于 LLM 归纳的确定性沉淀管线：bot 进程每 30 分钟增量扫描 `message` 表（按 `(time, message_id)` 复合游标），把消息里的 CQ:image 码（与采集同源截断）join `image_cache` 取 `content_hash`，累加进 `user_sticker_stat`（按 `(group_id, user_id, content_hash)` 唯一，不带 bot 维度）；跨过 `llm_sticker_habit_min_count` 的最爱图经 `sticker_label` 的 caption 投影为人物事实，归属每群解析出的语义采集 bot，未标注的图主动借用 realtime 标注预算补标。`send_count` 是「可归因发送次数下界」（图片采集限流、下载失败、缓存周期清理均造成漏计）；QQ 商城表情（mface）暂不计入。

`person_facts.json` 是进程间安全的同步存储：读改写全程使用 `fs_lock` 跨进程锁，并以原子替换落盘；写侧只把确实不存在的文件当空库，损坏 JSON、错误结构、无效条目或读取异常均拒绝写入并保留原文件。读侧允许跳过无效条目或返回空集合，并限频告警且不记录事实内容。公开同步 API 保持兼容，异步聊天、工具与控制台调用在线程池执行文件读写。表情扫描将消息批解析与人物事实投影移出事件循环，先完成各群异步查询，再把成功群的事实操作合并为整轮一次跨群事务；事务从最新文件快照开始，不覆盖并发写入。即使本轮没有新消息，也会按已有统计候选重新投影当前候选事实；这不等于全面清理历史孤儿或旧事实。

人物事实纠正只作用于选中的 active 事实及同 `(bot, group, user, scope)` 下完全同文的 active 重复项：目标递增版本，重复项置为 forgotten；冻结或遗忘事实不会因纠正而复活。纠正预览是只读快照，列出可确认的作用域版本范围；没有事实 ID / 版本血缘的派生记录属于未知范围，不会做历史文本全局替换。自动总结与 source-keyed 批量投影写回和纠正共用文件锁及单次 JSON 快照，并以旧内容摘要阻止相同作用域的旧摘要回填；摘要不保留旧文明文。Prompt 召回先按 bot、用户、群和 consent 过滤，再应用输出上限，避免其他群事实占满查询窗口。

旧版本进程不遵守该文件锁。部署此写入协议时，必须先停止所有旧版本进程，再启动新版本；不得让新旧进程滚动共用同一份 `person_facts.json`。

怒气、好感和自动牛格是三个并行状态：怒气是可衰减的短期惩罚，好感是长期关系，自动牛格是账号级表达指纹。攻击事件可以按确定性规则降低好感，但不会修改牛格；好感也不会反向增加怒气。静默区分“收消息、记录消息、处理消息、回复消息”：静默消息仍写入会话和群时间线并标记 `suppressed_by_rage`，但不执行命令、工具、LLM、Repeater 或其它回复副作用。

## 修改后的验证

| 改动 | 优先验证 |
| --- | --- |
| 上下文、工具装配 | `tests/product/llm/test_context_assembler.py`、`test_tool_assembler.py` |
| 工具循环或发现 | `tests/product/llm/test_tool_discovery_loop.py`、相关工具测试 |
| 工具执行回放 | `tests/product/llm/test_tool_experience_eval.py`：v2 共 21 个脚本场景，S21 验证嵌套缺参路径、纠正后仅执行一次及结果回传；不衡量真实模型选择能力 |
| 检索或 embedding | `tests/features/test_embedding_client.py`、`test_vector_retrieve_backend.py` |
| 投递、会话或接话 | `tests/features/test_llm_client.py`、`test_conversation_kernel.py`、`tests/plugins/repeater/` |
| 任务存储与到期提醒 | `tests/product/llm/test_agent_platform_foundations.py`、`test_session_wake.py`、`test_tools_startup.py` |

完成局部验证后，执行仓库约定的 Ruff 检查。完整的入口与投递接线见 [LLM 输出路径](llm-output-path.md)。

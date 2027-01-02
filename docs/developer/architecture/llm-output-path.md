# LLM 输出路径

本页标出普通聊天与接话的代码入口，方便改接线。用户向说明见 [LLM 对话与复读](/guide/llm-and-repeater)。

普通 `@` 聊天走 Bot Provider，在 Bot 进程内完成；不要为这条路径增加 Pallas-Bot-AI / `:9099` / HTTP callback。媒体与遗留 RWKV 另见 [Agent 生命周期](agent-lifecycle.md) 与运维文档。

## 出口总闸

所有 LLM 出口（`complete_chat_message`、`fetch_embeddings_sync`）统一受 `pallas.product.llm.availability.llm_calls_enabled` 约束：`LLM_CHAT_ENABLED` 为关，或 `llm_chat` 插件被全实例禁用时，直接不发请求。消息入口另有 `llm_plugin_disabled_for_scope` 做按牛/按群拦截；后台循环、work/embed 辅进程在各自任务入口自查同一作用域，避免绕过插件禁用。治理细节见 [插件治理](plugin-governance.md)。

## 两条出口

普通 `llm_chat` 使用单轮预算且有多个候选服务时，若还可发起至少两次 HTTP 请求，首个候选的分阶段超时取配置值与 15 秒的较小值。备用候选沿用配置值，所有请求仍受单轮剩余时间限制。

```text
群消息
 ├─ 统一 ingress 怒气门控 → 记录时间线；静默时停止后续副作用
 │  └─ @ / to_me → packages/llm_chat/chat_message.py
 │     persona + 回复形状 + 回合策略→ client.submit_chat_task
 │
 └─ 非 @ 接话 → packages/repeater/handlers/message.py
       → 原始候选检索、人格加权、过滤与去重
       → Repeater 直接投递原语料
```

普通聊天在 Bot 进程内执行：直呼 / 点名 / 追问 / 图文消息先经 `chat_debounce.py` 与 `chat_queue.py` 的可配置轻防抖与同人连发合并（`LLM_CHAT_DEBOUNCE_SEC` 默认 2 秒、`0` 关闭，裸图等待 `LLM_CHAT_IMAGE_WAIT_SEC` 默认 4 秒；命令、停聊、群静默与不同引用目标保持隔离），再由 `submit_chat_task` 安排 `kernel_runner`。入口提交与异步 kernel 启动时检查总开关及 bot/群作用域；Provider 请求前后、工具执行前后、persona retry 前后和投递前也复核，避免排队或生成期间关闸后继续产生副作用。跳过时记录原因并清理任务；工具副作用已开始则只标记边界，不声称可回滚。通常由 kernel 调用 Provider、运行工具循环，并通过 `pallas/product/llm/delivery.py` 的 `deliver_llm_callback_success` / `deliver_llm_chat_result` 交给既有投递入口。Repeater 日常接话自身不创建 LLM 任务。

Repeater 回放入站消息时优先将 OneBot `original_message`（入站结构快照）序列化为 CQ；`get_message()` 返回的可变 `message` 可能已被预处理器修改。学习与 message outbox、扇出 payload 和全局消息记录共用这一原始结构，保留 Markdown、mface、mention 与 reply 字段。历史答案只在回复记录前跳过已确认无效的空 Markdown / 不可用 mface 整条消息；合法后续答案与未知扩展段仍保留，主动发言则在选择和去重记录前过滤同类无效句子。

工具循环会在模型提出 tool call 后执行工具、将结果追加回上下文并继续补全。默认工具集会按场景选择；延迟公开的工具可由 `tools.find` 发现，并在同一用户轮次的下一次模型请求加入可调用集合（不接受其发现同批中尚未开放的工具调用）。缺参启发式提供追问提示；工具执行前还会按 schema 校验必填参数，缺参时不调用 handler，而是按会话主体记录 10 分钟有效的待补草稿，下一轮合并新参数（新值覆盖旧值）后执行，原用户明确取消即清理。需要审批的工具在参数完整后先记录待确认草稿，当前用户明确确认后仅在工具名与参数完全一致时授予本次执行权限。长工具结果和带图片引用的结果按会话主体保存 1 小时、每主体最多 20 条，上下文使用带 result_id 的压缩预览并通过 `tools.read_result` 回查原文；关联图片通过 `tools.send_result_image` 投递，明确区分发送中、已送达、明确失败和结果未确认；不自动重发未确认的投递。同一批多工具逐个保留各自成功/失败结果；只读工具的可恢复错误最多自动重试一次，副作用工具不自动重试。联网工具可通过 `background=true` 显式转后台，后台工具任务按会话主体且以 `idempotency_key` 幂等受理，终态结果不可被迟到回调改写或重复生成事件；完成时会生成后台结果唤醒任务并回投原会话，原会话工具轮询消费事件后取消重复回投。媒体 callback 非法状态在 claim 前拒绝，重复或乱序事件不重复投递。查询工具有单轮调用预算、重复参数去重和最终回答阶段；当同一 `(tool, args)` 重复触发或逼近末轮时，工具循环收窄工具集（仅留 `chat.reply` 或关闭工具进入最终自然回答）并移除硬编码客服腔兜底。多轮工具之间通过 `group_activity` 检查本轮发起后同用户的补充或明确取消意图（高确定性取消直接收口，补充内容以有界只读附注喂给下一轮）。工具结果显式回传 `delivered=true`（已向用户投递可见内容）时才抑制本轮自由生成文本，普通副作用工具成功本身不导致静默，显式 `chat.reply` 仍可发可见文本，系统不对其自然语言语义做防重复判定。延迟完成的外部工具只派发任务；任务结果由其自身通道回传，不阻塞当前 LLM 回复。

普通 `llm_chat` 单轮生成共享一个预算对象（`pallas/product/llm/turn_budget.py`）：从 kernel 开始生成计时（deadline 锚在 job 起始，不在首次 provider 调用另起时钟），限制墙钟时长与真实 HTTP 尝试次数（`llm_chat_turn_timeout_sec`、`llm_chat_turn_max_http_attempts`）。候选准备、provider 补全、工具续轮、final、persona retry 与内联工具（如 `chat.recent_summary` 的工具内模型调用，经 `ToolInvokeContext` 运行期透传）都经同一对象计数，换密钥 / 换 provider / required→auto 不重置；provider 每个协议在真正 `client.post` 前领取一次并把 httpx 分阶段超时钳到剩余。预算耗尽时不再发起新请求：deadline 前已启动的工具允许正常收尾并保留结果，门禁或 provider 等待期间到期的工具不会被启动；只有当本 turn 动作全部成功完成且无截断时，才复用已取得的 `chat.reply`，否则诚实静默，persona firewall 不再触发重试。未开放 / 被拒 / 失败的动作，以及后台受理（queued、尚未真正执行）都不算完成，会保守地抑制既有完成话术；后台受理结果与既有 durable 续行机制保留，不被取消。该时限不是整轮硬墙钟上限，工具收尾与取消清理可以超过，不计入队列、前置上下文与投递；后台 durable 记忆等独立异步任务不继承该预算、也不被父轮停止取消。

## LLM 输出管线

![LLM 输出管线与表达数据粒度](/assets/llm-output-path.svg)

`@` 对话在 Bot 进程内完成：Provider 返回文本后，从生成到发进群依次经过：

| 步骤 | 位置 | 说明 |
| --- | --- | --- |
| 生成 + 工具循环 | `complete_with_tool_loop` | 模型提 tool call → 执行工具 → 结果回填上下文继续补全 |
| 人设输出防火墙 | `pallas/product/llm/persona_output_firewall.py` | 仅命中句末礼貌反问或独立推广尾段时，先尝试裁剪并复检正文。需要重试时保留原始对话，修正要求只写入系统提示。工具失败和收尾约束也放在系统提示中 |
| JSON 契约解析 | `structured_reply.py` `parse_structured_reply` | 默认用 `reply` 字符串传递对白，内核先拆出可见内容再检查。兼容 `reply_segments` 数组和纯文本 |
| 输出过滤 | `output_filter.py` | 语料污染词、续写残片、角色 / 形态守卫、长度硬闸（由 reply_shape 的 p50 段长推导 `reply_max_length`，`_split_reply_to_fit` 超限拆泡时复用引号与颜文字保护并在超长受保护区间回退硬切，否则回落 fallback） |
| 短气泡兜底拆分 | `reply_postprocess.py` `split_short_reply_segments` | short 取向但只有单段时，按句末标点 / 换行拆成多气泡（保护成对引号与颜文字） |
| 轻量后处理 | `apply_reply_postprocess` | 错别字、句尾句号 |
| 多气泡投递 | `delivery.py` `deliver_llm_callback_success` | 每个气泡发送前复核 live 开关；返回 `DeliveryOutcome`，`sent` / `partial` / `failed` / `silent` 由真实回执推导。部分发送保留已发事实且不写完整会话历史；气泡间按**当前待发段**长度叠加随机抖动（图片/表情描述不计入打字时长） |
| 学习回写 | 会话 / `behavior_store` / `reply_snapshot` / `auto_episode` | 投递成功后写历史、行为与表达；回复注入快照供负反馈治理与引语风格效果回查 |

工具失败、工具收尾和视觉约束通过系统消息传递。每个候选模型独立组装看图请求，用户消息保留问题与图片或转述证据。主图来自引用时，原生看图和图片转述都会区分发图者、图中主体和当前正文谈论的人。图片加载失败时，系统提示要求说明不可见。上一个候选的提示不带入下一个候选。

原生视觉和图片转述使用同一次生成中的两个内部字段。`subject` 标明图中事件涉及当前发言人、其他人、自己或未知主体，`personal_event` 表示候选对白是否把事件归为自己亲历，包括试探性反问。两者由模型判断，共鸣或假设不算亲历。若模型声明亲历却未判定主体为自己，启用的输出防火墙按 `unsupported_personal_event` 处理，沿用预算、工具副作用保护和至多一次重试。内部字段不进入对白。旧格式未声明亲历时不根据用词推断。该检查不能独立验证模型的主体判断。

群聊启用会话存储及 `llm_session_vision_describe_enabled` 时，原生看图请求可一并返回 `visual_fact`。内核分离对白和图片摘要，拒绝过长、疑似注入或包含敏感标记的摘要。只有通过检查且成功送达、写入会话的对白才能关联摘要。摘要标明来自本条配图还是引用图，保存在进程内，按 Bot、群和发言人隔离，最多 512 条，有效期 120 秒。纠正或追问时核对最近一轮对白和可用的引用消息 ID，匹配后才作为临时提示加入。新图、工具请求及禁用或替换群时间线时跳过。摘要不作为对白写入会话，也不单独请求识图。

防火墙对可见正文检查修正指令复述、句末礼貌反问和无关推广。推广检测结合末句的行动号召与促销条件，或渠道、背书与重复收益承诺，并检查当前用户是否提到相关内容。仅在异常尾段独立成行且剩余正文复检通过时裁掉该段。粘连正文时保留原有重试和兜底策略，工具已执行时不重复执行。裁剪结构化回复时保留气泡边界、记忆及表情字段。运行轨迹 `chat_reply_quality.initial` 记录首答，`final` 在裁剪或兜底时记录复检结果，静默时保留最后一次拒绝原因。

任务统计 `bot.reply_quality` 按日从计数计算比率（0 至 1，分母为零时返回 `null`）。裁剪率、重试率和静默率以有判定结果的轮次（含重试请求出错）为分母。重试失败率以有结果或请求出错的重试为分母，统计重试后仍需兜底、静默、没有可见正文或请求出错的情况。请求出错不计为防火墙静默。工具已执行或预算不足而跳过的重试不计入重试次数。预算耗尽且无正文时不参与质量比率。工具轮和异常出口的预算耗尽均记作 `turn_budget_exhausted`。这些指标衡量生成阶段，投递结果仍以适配器回执为准。

事故复现用例位于 `tests/product/llm/test_offline_quality_eval.py`，运行 `uv run pytest -p no:nonebug -q tests/product/llm/test_offline_quality_eval.py -k incident` 即可离线回放。追加案例时只保留脱敏话题与必要的异常回复，注明重建内容，并配正常对照。

发送队列的 `errors` 与 `errors_by_operation` 统计每次失败的适配器调用；重试后最终成功仍会保留先前失败次数。`message`、`interaction`、`other` 分桶用于区分正文投递、表情 / 戳一戳等互动和未分类 API，不等价于最终投递结果；`DeliveryOutcome` 仍按真实回执判断。

非点名的 `ambient`、`followup`、`vision`、`mention` 文本回复通过出口检查后，在首泡与复读共用[群聊回复权](message-runtime.md#群聊回复权与学习)。已被认领时以 `reply_already_claimed` 静默结束，不发送后续表情，不写已发送会话。已经开始的多泡回复不重新竞争。

LLM 回调的文本发送会用异步上下文标记来源，供 `BaseBot.on_called_api` 的普通表情跟随后续任务继承；结构化表情走同一来源标记。LLM 来源在取图前及缓存读取后、实际发图前复核共享出口门禁。视觉表情任务将可选 `delivery.llm_origin` 持久化，work handler 与最终 dispatcher 继续检查；关闸时以固定原因落为 `failed`，不伪报 `sent`。缺少来源标记的既有视觉任务和 Repeater 发送保持原行为。

表情语义标签在受控标签之外保存可选描述向量（`StickerSemanticLabel.embedding/embedding_model`）：标注任务在现有 Embedding 能力可用时写入 caption + 情绪/动作/语气/用途的向量；表情选择在候选标签存在同模型向量时把 query 向量余弦相似度并入排序分，stub/keyword 模式或缺少向量的旧标签自动退回原受控标签排序。实际发送前，带受控意图的候选若已有标签但无任何情绪/动作/语气/用途/语义命中则跳过，不硬发不相关图；接近分候选在 top 3 内按分数加权随机选择，避免长期总是同一张。标签缺失时仍保留懒标注与视觉精挑链路。

独立表情库（`pallas/product/llm/sticker_library.py`）复用统一仓储协议：元数据、使用次数与标签快照（含语义向量）存数据库 `sticker_library` 表/集合，图片按内容哈希落 `data/sticker_library/blobs/`；SQLite 已有库通过 schema v2 → v3 迁移自动补表，PostgreSQL 启动 `create_all` 建表，MongoDB 注册 Beanie 文档。标签任务识别为表情后自动入库（可关），启动时从已有高置信标签回填，图片缓存清理不影响库内表情。数据库生命周期新增「表情库」数据集（默认清理 180 天未使用的自动条目，手动收藏保留，同时清理缺图记录）和「表情库文件」数据集（清理数据库无引用的孤儿 blob），随 WebUI 数据库生命周期每日任务执行。模型工具 `sticker.send` 支持情绪/画面匹配、按 `sticker_id` 指定或引用当前/被引用消息里的图片，选中的表情经 `sticker_pending` 暂存，在文字回复投递后由 `deliver_llm_callback_success` 统一过出口门禁、冷却与每小时上限再发送；`sticker.search` 检索库内表情，`sticker.collect` 将消息图片手动收进表情库。文字回复末尾的 `[表情：XX]` 标记仍作为工具不可用时的回退，且优先使用库里匹配结果（无匹配继续沿用 Repeater 缓存候选）。

表情标注页的「今日表情选取」按服务端当日创建的最近 500 条 `sticker_vision.select` 任务统计。`vision.requests` 按尝试调用模型的任务计数，单个任务的内部重试不重复计数；旧记录按选中、未匹配或有模型和耗时的失败记录推断。`selected`、`no_match`、`skipped`、`failed` 表示选取结果，`send_hits` 单独统计投递成功。`labels.current_version` 是使用当前提示词版本的标签条数。

## LLM turn telemetry

任务页可显式开启短期正文诊断（默认关闭）：群聊回合仅关联 handler 收到的触发文本与发送回执确认成功的实际文本气泡，部分送达仅保存已送达部分；不读取系统提示词、历史上下文、记忆或图片协议段。正文与下述匿名遥测独立存储，最长保留 24 小时，关闭后清空；聊天回合列表仅在显式请求 `include_content=true` 且正文记录开启时，为当前已通过 Bot／群范围匹配的分页批量读取触发消息标题（最多 120 字符及到期时间）；不返回投递正文。详情接口仍在范围校验后读取独立正文。旧回合未采集或已过期的正文不补写。模型诊断与正文开关独立：Provider 事件记录请求主路由、实际尝试的服务商与模型，以及仅在服务端返回可信格式模型标识时记录的响应模型；失败后切换备用服务商时可逐次查看，不把最后一次尝试或网关别名冒充实际处理模型。端点地址与密钥不进入这一诊断字段。

LLM turn telemetry 从消息进入 `llm_chat` handler 后开始，以随机 `turn_id` 关联 `ingress`、speak perception、reply gate、necessity、submit、Provider、output 和 delivery 各阶段。Provider 保持空可用输出校验，并仅按协议结构把失败归为固定类别；拒绝、纯思考、截断、失败、无输出及未知原因不会把上游正文写入事件或作为 Bot 答复。仅 CPA 的 Chat Completions `no_output` 失败可额外记录固定 `no_output_shape`：`sse_no_usable_output`、`json_empty_choices` 或 `json_no_usable_message`，仅描述 Pallas 收到的响应结构，不归因 CPA 或其上游；非 CPA、其他失败和没有 Provider 响应时该字段缺失。事件构建与直接写入都严格校验枚举，非法值不经代码清洗后保留。首期不覆盖完全未匹配 `llm_chat` rule 的入站消息，也不改变任何门控、生成或投递决策。

非合并队列取出的旧消息不沿用触发处理的新消息 `turn_id`；`PendingChat` 未保存原 ID，因此 prepare 会创建新的处理 ID，该 ID 可能没有对应的 ingress 事件。

后台结算的反馈事件与入站事件共用单线程写入队列，避免两者争抢分片写锁。后台反馈单独限额 8 条，每条最多等待 50ms 获取队列位置，事件循环不等待。反馈结算以行为记录为准，遥测仍可能因过载、进程退出或文件写入失败而缺失。

事件写入独立的 `data/pb_webui/llm_telemetry/v2/` JSONL 文件，并由按日 report 聚合；旧事件继续留在父目录并参与 report 读取。`hmac.key` 保留在父目录原路径。事件只保留固定 allowlist、文本形态与长度分桶，以及运行时 HMAC hash；不写入用户消息、Bot 回复、prompt、异常正文或原始 Bot/群/用户/消息 ID。`turn_id` 会随异步 TaskManager metadata 贯穿到 Provider 和 callback delivery。数值延迟分别表示上下文装配、每次 Provider 请求、任务登记至首条成功发送的文本气泡、投递入口至最后一次文本气泡发送尝试，以及首条文本气泡的队列等待。队列等待从 queue-call 入场计至首次 worker 开始处理，包含容量等待，不含限速等待、网络发送与重试退避；仅在 observer 实际收到首次 worker 回调时记录。直发、未测量、队列超时 / 丢弃、首个 worker 前取消和旧事件缺少该字段时均保持未知，按已存在的 delivery event 计为 unknown 并排除出 P50/P95；report 无法推断未写入 telemetry 的 delivery event，也无法区分混合的新旧进程、直发来源及非 LLM delivery。

新事件写入 `llm_telemetry/v2/turn_events-<本地日期>-v2-*.jsonl` 分片，生成的日报写入同目录的 `turn_report-<本地日期>-v2.json`。Bot 进程启动后约 5 分钟开始每 6 小时检查一次，只扫描该 v2 子目录并自动删除超过 14 个本地日的事件分片和日报；保留当天及此前 13 个本地日（含当天共 14 日），父目录内任何旧命名文件都不会被自动清理。快照 / 事件追加以同一个 50ms 单调时钟 deadline 累计限制线程锁与进程锁等待；竞争时跳过本次旁路写入并限频记录，不阻塞聊天。该期限只约束锁等待，不保证目录或文件 I/O 的耗时；清理先在锁外枚举，删除前通过稳定锁复核文件状态，锁文件不会删除或重建。空闲的旧日期分片可回收，进程崩溃后操作系统会释放锁。旧版多进程部署共用数据卷时，仍须确认共享文件系统正确传播 `flock` / 文件锁；本地多进程测试不能证明任意网络文件系统的锁语义。

可用 `uv run python tools/report_llm_latency.py --day YYYY-MM-DD` 只读汇总父目录旧事件与 `v2/` 新事件的样本数和 P50/P95；Provider 以每次请求尝试计数（重试单独计样），其他已接线指标以事件计数。报告中的 `provider_no_output_shapes` 只聚合上述固定枚举；旧事件缺字段、非法值及非 CPA 的类别均计入固定 `unknown`，原始值不会成为报告 key 或输出。队列等待每个 LLM delivery event 至多一个样本，只对应首泡；报告按所有已记录 delivery event 计 unknown_count，因此还包括非 LLM delivery、缺字段的旧事件及直发 / 未测量 / 队列超时或丢弃事件，不表示发送失败。脚本不调用或覆写线上按日报告。

Telemetry 与 runtime trace 都是 best-effort 旁路观测：写 key、序列化、目录或文件失败时只记录限频运维日志，不阻断聊天。版本化快照、runtime trace 与 turn event 追加要求 `O_NOFOLLOW`、`O_NONBLOCK` 和普通文件校验；打开后发现目标不是普通文件，或平台缺少所需原语时，跳过该次新写入并限频记录，不触碰 legacy 文件。Telemetry writer 在打开 v2 锁前还会拒绝 symlink 的 telemetry root 与 `v2/` 目录；部署数据根及其更高层路径组件仍属于受信任的数据路径，不提供对其 symlink 替换的防护。完整请求快照默认关闭，可在 LLM 通用配置中开启 `llm_runtime_snapshot_enabled`（`LLM_RUNTIME_SNAPSHOT_ENABLED`）；每个新请求都绕过进程缓存 fresh 读取磁盘配置来源（`pallas.toml` → legacy `.env` → WebUI，WebUI 优先），只有明确读到 true 才写入。仅由启动时 WebUI 注入的 `os.environ` 不作为 fresh opt-in；磁盘缺项、格式错误或读取失败均按关闭处理。仅成功写入后才标记 replay 可用。新快照按 `request_snapshots-<本地日期>-v2-*.jsonl` 分片，自动保留当天及此前 6 个本地日（共 7 日）。

新 runtime trace 在持久化边界投影固定 allowlist：仅保留固定状态 / 阶段 / 错误类枚举、受限的计数与耗时、布尔诊断值和格式受限的快照 ID；未知错误类归为 `OtherError`。外部 callback 另以可信固定枚举 `callback_status` 记录实际 callback 状态，不允许 raw trace 覆盖；其他任意 callback 字段不会保存。若 provider trace 内容全部被投影掉，保留 `trace_state=content_redacted`，同时仍可查询 callback 状态；没有 snapshot 时 replay 仍返回 snapshot 缺失。Replay 直接读取 snapshot 与 trace，不依赖 WebUI 工具摘要。投影只用于 runtime trace 文件，不修改传递给聊天 / 行为观测的原始对象。observer 报告同时读取新 trace 的状态、阶段耗时、工具计数、预算标志、错误类，以及 legacy trace 的 `stages` / `error.class`。新 trace 写入 `llm_runtime/runtime_traces/v2/runtime_traces-<本地日期>-v2-*.jsonl`；reader 同时读取 legacy 与 v2，优先选择合法 `created_at` 最新的记录，同时间时 v2 优先，再按稳定文件名与行序取最后一条；缺少或非法时间的行仍可读取，并按稳定来源顺序兜底。历史 `runtime_traces.jsonl` 不迁移、不重写，旧内容仍可能含正文并继续可读。

Bot 进程启动后约 5 分钟开始的同一 6 小时清理任务，只扫描上述 trace v2 目录内严格命名的分片，自动保留当天及此前 13 个本地日（共 14 日）；不会自动迁移、重写或删除 legacy trace、snapshot、`hmac.key`。runtime trace 追加与清理共用稳定 `.shards.lock`，写锁最多等待 50ms，竞争或落盘失败时跳过旁路写入，不阻断聊天。清理使用安全 dirfd、no-follow 与身份复核；所需原语不可用时 fail-closed 跳过，7 / 14 日是支持环境中的回收目标，不是所有平台保证。显式 `tools/observe_runtime.py --prune` 保留原行为，可按 TTL 重写 legacy trace 和 legacy snapshots；该操作不由自动调度调用，也不负责 v2 trace 清理。

这不是“没有正文落盘”的全局保证：快照关闭只停止新的完整请求快照；runtime trace allowlist 也不覆盖其他持久化路径。AI callback 的原始 `agent_trace` 仍会传给 delivery / behavior feedback，`llm_behavior/runs.jsonl` 的 `auto_feedback_payload.agent_trace` 以及 behavior run 的用户消息 / 回复字段仍可能含正文。runtime-debug / observe 工具读取 legacy trace 时也仍可能返回历史正文；自动保留不清理这些 trace 或既有数据。完整 prompt 与消息内容属于独立的快照 / trace 调试路径，不能把它们与无正文的 turn telemetry 混为一谈。

自动保留的信任边界是 Pallas 专用数据目录：所有应用写入者必须遵守同一锁，其他进程不得绕锁修改 v2 目录或替换锁 inode。文件锁是协作式机制，不防有写权限的同 UID / root 非合作进程，不能据此宣称绝对防护。清理依赖安全 dirfd、no-follow 与文件锁原语；运行时能力缺失时 fail-closed 跳过，因此 7 / 14 日是支持环境下的回收目标，不是所有平台的保证。

## 控制台请求趋势

控制台「模型请求结果」和「平均请求耗时」读取 `task-stats` 历史记录的可选字段 `ai.provider_request_hours`。Provider 客户端按 Bot 本地时间的完成小时累计成功次数、失败次数和总耗时，沿用既有请求统计文件与每日汇总落盘；日/区间均耗使用总耗时除以相应样本数。计量以一次 Provider 客户端调用的最终结果为准，耗时包含内部重试，不等于单次 HTTP 尝试或首字延迟。数据不含请求内容，不从旧日汇总或 Token 账本推算缺失小时。

请求级 Token 账本额外记录发起请求的 `group_id`（主聊天来自 `telemetry_context`，私聊为 `0`，无法归属的后台任务可省略）：日汇总和 `task-stats` 的 `ai.tokens` 提供 `by_group` 分群总量与 `by_group_task` 分群×任务分桶，`usage-ledger/export` CSV 末尾追加「群号」列；旧记录缺少该字段时只保留原有总账与任务/模型/Provider 分桶。

注册模型的 `pricing_currency` 为可选独立计费币种，留空继承 `routing.cost_currency`；同一模型的全部时段与价格规则共用该币种，切换只修改后续价格单位，不换算金额或改写已记账请求。请求级账本保留当时的币种，日汇总及各任务、服务商、模型、小时、群等维度附带 `by_currency` 分桶，每桶有费用和实际对应 Token 数。跨币种总额标记 `cost_mixed: true`，旧数字字段置零而不是混加，未标注币种的旧账不混入已知币种；已有服务商费用封顶仍以全局币种为单位，若模型采用异币种则拒绝保存该冲突，已发生混币种的当日预算亦不再放行，次日重置。

## 表达数据粒度

| 数据 | 存储 | 粒度 | 影响 |
| --- | --- | --- | --- |
| 回复画像（气泡数 / 节奏 / 长度） | group config `style_profile`（`group_profiler.py`） | **群维度共享** | 决定 `reply_shape` 的段数、节奏与长度取向；其 p50 段长再参与推导 `reply_max_length` 硬上限 |

同群不同 bot 共享回复画像；反馈按账号和群隔离。WebUI 管理入口见 `packages/pb_webui/llm_ops_api.py`。

## Prompt 组装

at-chat 系统提示词 `pallas/product/persona/at_chat_system_prompt.txt` 承载默认性格、背景与群聊边界。聊天编译时，`chat_disposition_prompt` 优先读取账号已有的 `persona.disposition`（偏好、参与方式、分歧处理、倾向与禁忌），清理后作为风格参考。没有可用配置时，按绝对值从大到小取 `account_profile` 中最多两个倾向，低于 0.1 的省略。参与意愿只控制是否延伸话题，其他入选倾向按强度决定优先关注的细节和取舍。两者互斥，均不把群友口味、群风或模型临时选择写回账号。自定义 `persona` 段替换仍覆盖整个核心段。

同一轮的身份提示、称呼识别和输出检查共用编译时解析的托管名、登录名和学习别名。完整账号名和保留称呼后缀的简称可用于识别点名或谈论本人，去掉后缀的短词不单独触发身份提示。学习别名只作为上下文参考，反馈快照不把托管名当作学习记录。正文明确提到同伴时先筛选命中的在线账号，再限制展示数量。

明确引用本账号时，按本群、本账号的已发送消息匹配纠正对象。没有引用时，只检查同一发言人最近 120 秒内的相邻问答。纠正优先于调侃、复读和主动追问，保留工具任务与静默决策，不写入新的身份设定。

`ChatPromptAssembler` 按变化频率从低到高依次组装：persona 核心 → 近期上下文（检索块 → 群时间线）→ reply_shape（回复形状与输出契约）→ turn policy → 当前时间 → 工具上下文。

独立进展消息沿用 `progress_history`，在同账号、同群、同一发言人的近期会话内按问答保留话题。用户发言或其对应的牛牛回复均可命中；孤立回复和摘要不补入，牛牛的猜测不算用户确认。同句重回只识别相邻的用户发言和已送达回复，不在措辞提示中重复拼接原文；显式引用以引用目标为准。

`turn_policy` 将本轮目标和社交动作转为具体接话意图，静默和工具任务优先。`reply_shape` 提示只保留分段上限和输出协议；采样段数、字数和节奏仍用于内部预算与投递，不再作为写作要求。隐私和工具履约规则放在安全约束段，动作成功后默认用 `PASS` 静默。

`ambient` 抽样只提供参与机会。规则跳过时不发送短句，进入生成时由同一次生成根据群聊上下文决定是否发言。模型明确输出 `PASS` 时，解析器保留静默标记，输出过滤不补发兜底文本，遥测以 `model_pass` 区别于 `empty_after_filter`。已经执行的工具动作仍按原有回执处理。

主动接话不预设牛牛对当前消息感兴趣。独立进展仍按本人话题筛选历史；仅在主动接话时，检索完成后临时附上消息前 120 秒内最多 4 条群聊文字，让模型判断对话对象。这些文字不扩展检索条件、图片输入、引用候选或反馈快照原文。

本人最近 120 秒的已送达回复用于动作去重，先于话题筛选取样，只把去重提示交给模型。普通问句通过主动抽样后，至少含 8 个文字或数字且没有多人交错、近期发言或关系限制时，可以交给模型决定是否参与。多人交错不再给主动接话额外加分。

规则决策先保留静默和工具判断。征求意见时使用 `STANCE`；已决定回复的普通 `ANSWER` 在玩笑场景下采用 `short_tease`，不覆盖模型明确选择的回答。明确求助优先于笑声和吐槽，问号本身不覆盖已识别的玩笑。群内旧事只在相关时借用细节，不推断发言者参与过。

群消息首泡可组合原生 `reply`、`at` 和文本段。明确要求「艾特我」时使用当前发送者，「艾特被引用的人」只使用已核验的引用候选发送者。多人交错时优先引用，点名对话缺少有效消息候选时可 @ 发送者。社交工具查到同名成员时要求追问；支持单轮组合多个已获授权的未过期提及令牌（受人数上限与当前账号/群/请求严格绑定约束）。占位符在拆泡、学习和会话写入前移除，裸昵称和模型给出的账号不触发通知。

普通 @ 默认每群间隔 900 秒，引用和 @ 各自以首泡成功回执开始计时。回合投递 `signals` 记录来源、跳过原因、首泡形式和回执状态，不在信号中写账号，也不推断客户端已读。

群时间线在 2400 字符内优先保留最近的完整消息，按时间正序展示，配图和反馈快照只取保留的消息。当前引用只使用实际匹配的历史候选或牛牛的回复缓存，区分自引、引用群友与接续牛牛。指定引用未在最近消息中命中时，跳过无关时间线、配图、快照和环境摘录，仍可使用单独解析的准确引用。引用其他话题或来源不明时，不从上一轮继承邀请 FAQ；有引用时群内梗只匹配当前消息与可信引用。工具、需查证或不宜调侃的回合跳过群风格样本。

直接称呼或 @ 牛牛提出明确的独立问题时，群时间线先在原有窗口内按当前话题筛选其他发言，保留当前发言人和明确要求停梗的消息。筛选后为空时不回填旧摘录。备用群环境摘录在直接闲聊中也使用同一话题判断。指代、引用、看图、群聊回顾和主动接话沿用原有上下文选择逻辑。

普通群聊注入自动群摘要（`auto_episode_summary`）前，先检查摘要正文与本轮话题是否有去噪后的共同词。短追问沿用已解析的引用或本人近期话题。跳过无关摘要后继续检查后续候选，显式回忆和已通过资格检查的个人跟进保留原有选择规则。筛选仅影响本轮注入及其快照，不删除记忆。

控制台的群内人设按 Bot 与群独立覆盖核心 `persona` 段。恢复继承只删除该范围的覆写，下一次组装重新采用默认核心人设；不同于停用本段，也不修改身份、回复形状或其他群的设置。

群聊续聊窗口在硬触发（@ / 别名）登记轮次，只有该轮首个可见气泡成功送达后才确认，多气泡、重试和软续聊不延长窗口，且只以已送达的首泡内容判断后续承接；新硬触发或叫停会使旧回执失效。未点名的消息先识别引用他人、@ 他人和开头 @ 昵称，明确指向别人或要求停止时跳过续聊与环境接话；续聊还要求当前文本承接已送达的上一句（选项、短答或追问线索），否则按普通环境接话评估。

普通文字群聊中，`casual` 场景的 `ANSWER`、`ACK`、`JOKE` 在无需查证、没有图片时使用简短的群聊提示。仅在最后一条用户消息内标明回复目标，历史保留原角色与来源，用户文本仍经过脱敏和注入检查。目标提示不写回会话。工具循环不重复追加末尾已有的相同工具说明，新的工具状态仍会注入。

普通环境接话沿用冷却、预算、随机抽样和人格偏置。连续消息窗口内，若首句分数不足、尚未抽样，同一人随后补充的开放提问或成果分享可再评估一次。抽样未命中则不重试。通过抽样的开放提问不会仅因问号被判定为未说完；开放提问和成果分享在没有近期发言和低好感限制时沿用准入结果。预算按准入尝试计数，多账号共用同群冷却。

`group_activity` 根据进程内看到的群消息与成功投递判断是否适合接话。牛牛刚说过且无人接时跳过；最近 90 秒内真人交叉发言（甲→乙→甲）时只考虑开放提问和成果分享。生成后、首个气泡前复核，若期间出现叫停、明确转向他人或已有其他回复则放弃普通接话；明确点名 / `mention` / `alias` 也接入克制的高确定性同用户取消复查（排除问句、否定、第三人称等误判，覆盖文本与待发表情发前窗口），点名叫停同时记入群活动并取消在途普通接话，工具副作用不声称可撤销。

关系块只注入「互动分寸」而不暴露好感度分值和档案结构；对方认真、低落或叫停时优先认真回应，调侃需最近几轮确有互相玩笑。个人经历类记忆在非明确回忆时只允许本人本群、近 7 天、公开、未解决且当前话题有实质重合的至多一条。自由文本「待跟进」不直接提示模型。逐个检查送达的文字气泡，疑问表达与经历有主题词重合时，按账号、群、用户、事件持久记录已问。此检查是启发式判断，省略主题的反问可能漏记。

`llm_memory_entry.subject_user_id` 可空。自动经历只在无引用、明确自述个人计划时绑定当事人，跳过群图谱提取。写入按当事人隔离，召回先校验账号、群和当事人，再排序去重；正文被人工改写时清除归属。SQLite v2/v3 升至 v4，PostgreSQL 启动补列，MongoDB 使用可选字段。旧数据不推断当事人，群级共同事件仍按原有范围与引用规则准入。

明确自述的短计划可以直接作为事件信号，仍受原有候选审查、冷却和存储开关限制。无法确认当事人、含敏感内容或不确定的计划不降级为群事件。非明确回忆时，个人经历优先按本人续述、话题开头或成果分享中的共同主题词匹配；换措辞时要求有进展表达、与旧事重合的实义字和至少 55 分的原始向量相似度。该分数来自本轮检索，关键词模式和占位向量不启用此路径。此判断只影响已获准回复的经历选择，不在主动发言抽样前调用向量服务。

个人计划从提交时写入移到文本完整送达后。仅对明确对牛牛说、没有多人交错的赠送约定放宽第二人称限制。实际回复中的短选择或期待带角色标记附在同一条 `auto_episode`，匹配进展只取发言人原话作为话题依据。非个人群事件仍在提交后写入，不采集额外旁听消息。

开启记忆检索和自动经历且允许读取持久记忆时，本人明确表达的打算或带日期的安排可复用 `topic_interest` 参与主动抽样。优先匹配已有兴趣和计划进展，不叠加分数。新安排沿用个人经历的文本准入规则，抽样本身不写库。生成阶段仍可根据群聊上下文输出 `PASS`。

当前发言人否认归属、转述他人或要求别再问时，跳过本轮个人经历跟进。无引用的明确取消、纠正或叫停在召回候选中唯一匹配本人计划时，提交后复用已问保护；报告完成则先承接进展，回复送达后停止自然跟进。保留历史和显式回忆，不据此推断成败原因。

行为结算每 300 秒从原记忆库读取近 7 天最新 2000 条绑定本人的自动经历，按账号、群和群友索引。未唤醒消息只在内存中匹配，明确叫停或取消能关闭唯一对应的跟进，不保存旁听原文。进展和短期兴趣共用 `topic_interest` 分值与原抽样、冷却、预算。主动发言复核仅统计近 120 秒的回复，措辞去重仍看最近六条。抽样通过后须有本轮对应的记忆召回，或最近本人问答与仍有效的原计划一致。“过了”仅允许两天内、唯一且涉及考试、面试或答辩的计划，并强制核对最近本人问答。

普通群聊由本轮策略区分分享与求助。未承接上一轮语气时，表达去重优先检查上轮索图、连续两轮提问或夸奖，命中后替代措辞去重提示。已移除问候、示好和附和的自动语气提示，保留区分事情结束与结果揭晓的提醒。

普通群聊的 `recent_exchange_tone` 只看同账号、同群、同一发言人最近一组相邻问答。按当前事件时间回看 120 秒，上一轮有倾诉或成果分享、回复已送达且当前短句仍接着聊时，用一个场景提示延续语气，替代普通场景提示。换人、多人交错、引用、叫停、求助、独立进展筛选和已有个人经历跟进等场景不触发。仅影响本轮措辞，不修改发言仲裁、关系或人设，不持久化心情。

群聊决策从当前消息往前检查 90 秒内的真人交替发言，忽略排队期间的新消息。群时间线和环境摘录按账号为其他群友分配本轮编号。独立进展只选本人最近六条会话中的相关问答；显式引用、续聊、待补工具参数与明确回忆保留各自上下文。协议引用命中群时间线时只取原消息及其上一级引用；投递时引用必须同时属于候选和本轮允许的目标（当前消息、协议引用或队列指定目标）。确认续聊时允许「蓝牙的」等选项短答；时间短答须匹配上一句询问的时间或明确选项。

## 任务路由与模型选择

控制台打开已启用的提供方时，按已保存的连接读取模型目录。`provider_client.models` 仅提取响应中声明的输入能力，供界面展示，不发起推理、不自动改写路由。

所有 LLM 任务经 `resolve_endpoint_candidates_for_task(task)`（`pallas/product/llm/providers_store.py`）取提供方候选：

```text
routing.tasks[task]                       → 主提供方（WebUI 任务编排写入）
routing.task_backups[task]                → 全任务备用（可含 backup model）
routing.tier_backups[high|low]            → 档位备用（逐任务模式仅为摘要，不参与路由）
routing.chain_fallback                    → 未指定主提供方的任务或旧配置兜底
provider.task_models[task] / default_model → 该提供方下的具体模型
```

WebUI 已指定主提供方的任务仅使用当前编排的主备，清空备用不会从其他任务的档位摘要或自动生成的全局链补回；未标记编排来源的旧配置保留原有兜底顺序。

任务分两类：

| 类别 | 任务 | 说明 |
| --- | --- | --- |
| high | `llm_chat`、`drunk` | WebUI「高级任务」主备 |
| low | `affect_refine`、`turn_decision`、`memory_episode`、`memory_person_facts`、`memory_ip_knowledge`、`memory_graph_extract`、`memory_graph_hiergraph`、`memory_session_summary`、`memory_tool_summary`、`llm.relationship.affinity` | WebUI「低级任务」主备 |
| 独立 | `sticker_vision` | 「全任务」视图单独指定；无配置时回落到提供方 `default_model` |

后台与记忆任务调用频次远高于对话且无需强模型，因此并入低档：在 WebUI 改一次低档主备即可全部生效；没有独立配置时仍回落到提供方 `default_model`。

## 关键锚点

| 步骤 | 位置 |
| --- | --- |
| Repeater 候选与投递 | `packages/repeater/responder.py`、`packages/repeater/handlers/message.py` |
| 进程内投递 | `pallas/product/llm/delivery.py`（`deliver_llm_chat_result`）；`kernel_runner.py` 调用 delivery |
| 媒体 / HTTP callback 壳 | `pallas/core/platform/ai_callback/runner.py`（薄壳，复用 delivery） |
| 配置键 | `pallas/product/llm/config.py`；WebUI 段见 `env_sections.py`（侧栏 **AI 配置**） |

群画像、黑话扫描和协议观察见[群洞察与回复习惯](group-insight-semantic-style.md)。

## AI 回调与内部 IPC 鉴权边界

- **服务身份**：AI→Bot 的 `/callback/*` 与受信工具入口 `/pallas/api/internal/llm/tools/execute` 复用同一 AI Bearer（`ai_extension.json` 的 token，或 `PALLAS_AI_API_TOKEN` / `TTS_API_TOKEN`）；空配置拒绝、常量时间比较。工具入口也接受维护者 `X-Pallas-Api-Key`。见 `pallas/core/platform/ai_callback/ai_bearer.py`。
- **任务身份绑定**：工具执行只允许在已登记的 LLM 任务上下文内进行；`request_id` 必填且有界，上下文主体（bot/group/user/source_segments）一律由任务登记构造，body 身份仅作兼容断言，不一致拒绝；不接受 body 自授 `approved_tools`；工具名先经 registry 规范化再禁 `social.*`。
- **内部 IPC**：work aux→Bot 的任务登记/删除（`/pallas/api/internal/ai/tasks*`）强制 `X-Pallas-Internal-Token`，由共享根密钥 `data/pallas_console/session_secret.bin` 按固定用途标签 HMAC-SHA256 派生（`internal_auth.py`），根密钥不下发 AI/浏览器；loopback 仅纵深防御。
- **解析前有界**：`boundary_guard.py` 对上述入口先 header 鉴权、再按实际 ASGI receive 字节累计，超限 413（Content-Length 仅快速拒绝，chunked 同样有界）；JSON 2MiB、回调单文件 64MiB、字段/文本/trace/history 另有限额，初值可用 repo 设置覆盖。鉴权相关 header（`Authorization` / `X-Pallas-Internal-Token` / `X-Pallas-Api-Key`）重复出现视为歧义直接 400；畸形或超长 Content-Length 记 400/413，不做无界 `int()`。
- **原子领取与终态**：有 Redis 协调时，登记、领取、取消各自用单个短 Lua 脚本原子完成——登记在同一次调用内检查终态、比较不可变绑定与受保护内容（`song_id`/来源消息段）后创建；领取一次完成取记录、删键与写终态（无独立门，空记录不触碰键）；取消写终态并删键。同一 ID 至多领取一次、终态在 TTL 内不得复活；协调已启用但不可用（client 缺失/读写异常）统一抛 `AiTaskRedisError` 映射 503，不静默降级。无协调 unified 仍在本地锁内领取并即落终态。
- **协调意图与健康分离**：任务路径以配置意图判定是否必须走 Redis（`coord_redis_configured`：mode 非 `false` 且有 URL），ping 健康（`coord_redis_enabled`）只决定该次调用能否成功，不用它决定本地权威；要求协调而不可用时登记/领取/取消一律失败关闭，本地已有记录也不获胜。其他 coord 消费者仍按「配置 + ping」做可用性降级。
- **pending 查询纯读**：待处理任务查询（song 绑定 peek、Bot callback、tools 上下文）缺失或过期返回「未找到」，不写终态、不取消该 ID；读取故障抛 `AiTaskRedisError`，在 song peek / Bot callback / tools 边界映射 503（不降级为 404/500），且不产生写。取消只有在共享终态提交成功后才确认成功（DELETE 失败映射 503），失败后本地不落终态。
- **旧版 hub→worker 转发兼容**：仅用于识别历史分片部署的 AI callback 路径；统一运行时不依赖该跨进程转发。旧路径会先认证/校验/限字节，只构造必需 auth header、不转 Cookie/Forwarded，`trust_env=False` 且不跟随重定向。

## 约束

- 怒气门控发生在 direct runtime 与 matcher 之前。静默不是丢弃入站消息：消息仍持久化并带 `suppressed_by_rage=true`，但不会被视为 Bot 已回复，也不会进入 LLM、工具或 Repeater 处理。
- 攻击增量由攻击词数量、短窗口连续攻击次数和当前怒气共同决定；75 分进入静默，低于 75 才恢复。静默期间不重复累积怒气、不重复扣好感、不延长截止时间。

- 日常接话只使用 Repeater 语料，不调用 LLM 生成、选句、润色或拼接。
- `@`、follow-up 与工具回合独立走 `llm_chat`。
- 在线链路不再存在 Repeater 的 select、polish 或 fallback LLM 任务。

## 历史与反馈

历史会话摘要按各会话最新消息的 `(created_at, id)` 倒序截取。反馈归因跳过同秒触发原文，独立检查之后的消息；仅有同秒歧义时，观察窗结束后按证据不足结算，不计分。

## 后续阅读

- [LLM 输出护栏与离线评测](llm-output-guardrails.md)
- [Bot 内置 Agent 生命周期](agent-lifecycle.md)
- [架构总览](overview.md)
- [LLM 与 AI 运维](/maintainer/operate/llm-and-ai)

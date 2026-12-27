# 群洞察与语义风格指导器

本文说明群表达画像如何从入站消息产生，如何经过低频增量处理进入 `profiles.json`，以及它如何在 LLM 对话中生效。这里的“语义风格”不是 Repeater 的实时选句器，也不是一次性生成整篇群聊总结，而是按 `bot × group × scene` 持续积累的表达参考。

## 一句话链路

```text
群消息
  -> message 表
  -> 主进程低频 sweep
  -> group.insight work job
  -> 消息去重与真人序列取对
  -> 本地确定性分类 + LLM 批量受控标注
  -> examples.jsonl / profiles.json (schema v3)
  -> llm_chat 注入群表达指导 / 受控行为模式 / 续句习惯

低风险游戏协议
  -> 同一消息窗口收集「Bot 提示 → 真人短命令」
  -> protocol_examples.jsonl / protocol_patterns.json
  -> 定向判定 + 10 分钟冷却
  -> 协议命令直投
```

回复形状是旁边的一条确定性链路：

```text
message 表
  -> group_profiler
  -> group_config.style_profile
  -> reply_shape / reply_max_length
```

两条链路都消费 `message` 表，但输出不同：语义风格需要 LLM 判断“这是不是可迁移的接话”，回复形状只统计消息长度、段数和节奏。

## 1. 消息入库

群消息在统一 matcher 入口尽早旁路记录。`message_recorder` 使用有界队列异步批量写入 PostgreSQL `message` 表，不参与当前消息是否回复的决策。

每条消息至少包含：

- `group_id`、`user_id`、`bot_id`
- `plain_text`、`raw_message`、`sender_name`
- `message_id`、`reply_to_message_id`
- `time` 以及必要的消息状态字段

多 Bot 同时处理同一个群时，同一条消息可能因为不同 `bot_id` 在表中出现多行。PostgreSQL 使用 `(group_id, bot_id, message_id)` 作为幂等锚点；语义处理还会按 `message_id` 再去重，避免多 Bot 记录把取数窗口占满。

Repeater 仍保留 `repeater.message` 的兼容写入路径。`repeater.learn` 是否因压力保护跳过，不会改变群洞察的事实来源：群洞察读的是已经入库的消息。

## 2. 六小时 sweep

群洞察的调度运行在主进程，当前默认值如下：

| 参数 | 当前值 | 含义 |
| --- | ---: | --- |
| `_SWEEP_INTERVAL_SEC` | 6 小时 | 两轮群扫描之间的间隔 |
| `_SWEEP_BATCH_SIZE` | 1024 | 一轮最多入队的群数 |
| `_SEMANTIC_LOOKBACK_DAYS` | 7 天 | 发现近期活跃群的范围 |
| `_SWEEP_STARTUP_POLL_SEC` | 30 秒 | 启动早期等待 Bot 连接的轮询间隔 |

语义扫描枚举本地 Bot 在最近 7 天处理过的群并集。黑话扫描按消费端相同的 24 小时消息窗口选群，两类扫描各自轮转候选群。黑话任务在读取历史前复查当日预算，实际调用前仍须预占额度。采集 Bot 的解析规则如下：

1. 如果群配置了 `repeater.semantic_style_bot_id`，使用配置值。
2. 未配置时，从该群近期有处理记录的本地 Bot 中选 ID 最小者。
3. 没有可用本地 Bot 时，本轮跳过该群。

语义采集 Bot 只是 profile 的归属账号，不要求它在每次历史消息发生时在线。profile 仍然按 `bot_id × group_id × scene` 隔离。

每个任务的幂等 key 包含 6 小时 slot：

```text
group.insight:semantic:{bot_id}:{group_id}:{sweep_slot}
```

语义和黑话扫描并行推进。逐群解析采集账号、检查配置和权限时，每 16 群暂停 0.5 秒。两类任务各自每批最多提交 16 项，批次间隔至少 120 秒。提交前若 work 队列待处理数达到 64，或 `repeater.learn`、`repeater.message` 任一队列最早的待处理任务已等待 5 秒，每 30 秒复查。这是退让阈值，两类扫描可能同时通过检查。任务按实际投递时间排序。进入下一轮时停止旧轮后续批次，重新按活跃群和预算选取。

批量失败时沿用原键逐条补交。每批结束后，主进程用 `repeater_semantic_style/sweep-{task}.keys` 记录本轮已成功提交的键，重启时只补缺项。下轮提交时替换旧记录。文件不可用或提交后写入前进程退出时，仍可能重复提交已完成任务。该记录只用于调度，不代表标注成功，不推进消息游标。

### 为什么不是每 20 分钟

群表达不是实时热路径。消息先持续进入 `message` 表，语义处理在后台按周期增量消费。六小时调度减少空任务、磁盘画像检查和 work job 调度噪声，同时仍能让画像在一天内得到多次更新。

## 3. 候选对重建

work aux 消费 `group.insight` 后，按该 `(bot_id, group_id)` 的持久化语义游标读取新区域。当前取数规则为：

协议观察和接话配对共用本次任务的游标、已知账号和消息窗口。同一任务中，前句、接话、关联类型全部相同的输入只标注一次，按原消息分别校验和保存；短返回和未判项仍阻止游标推进。

- 最多回溯 `_PAIR_PAGE_LIMIT=96` 页
- 每页最多 32 条消息
- 按 `message_id` 去重
- 排除当前 Bot 和协作 Bot，建立真人消息序列
- 已落库样本的接话 `message_id` 在排名后、24 上限截断前剔除（只按 reply 端过滤，不按 trigger），避免已标注的头部占满窗口后整批空转
- 每个 job 最多产生 `_MAX_PAIRS_PER_JOB=24` 个候选对

候选对有两种关系：

### `quoted`

回复消息的 `reply_to_message_id` 指向一条已知真人消息，形成明确的引用关系。

### `adjacent`

取回复之前最近的一条真人消息作为前句。中间夹着 Bot 状态消息、其它机器人消息或系统消息时，仍然可以在真人序列中连接起来。

回复端不再强制要求是真人：

- 真人接真人：`conversation_pair`，可进入 `direct_pairs` 与受控行为聚合。
- 真人接 Bot：`self_reflection` 候选，只沉淀行为策略；本期不注入群级指导。
- 同一真人的相邻前后句：`continuation_pair`，只聚合表达结构，不作两人对话。
- Bot 提示 → 真人短命令（quoted）：进入独立协议采集，不混入群表达画像。

消息正文在送入标注前会折叠空白并截断；CQ 图片、表情和其它媒体码分别替换为 `[图片]`、`[表情]`、`[媒体]`。语义风格只需要知道存在媒体，不需要在这一环节理解图片细节。

## 4. 为什么每批是 8 个

`8` 是 LLM 请求批大小，不是消息窗口，也不是画像更新周期。

当前层级是：

```text
1 个 group.insight job
  最多 24 个候选对
    每 8 个候选对 1 次 LLM 请求
```

正常情况下，一个 job 最多需要 3 次批量提交。选择 8 的考虑是：

- JSON 数组长度有限，模型更容易保持输入顺序和输出项数一致
- 每个候选前后句最多送入 72 字，8 对的 prompt 仍然较紧凑
- 单次输出上限为 `max(2048, 512 × batch_size)` token，不会随群消息量无限增长
- 批量请求失败时，最多只影响这一组 8 对的 fallback 范围
- 批次太大时，单次格式错误会放大重试成本；批次太小时，HTTP 请求次数增加

因此 8 是当前“请求稳定性与提交次数”的保守折中，不具有业务上的特殊含义。以后可以通过实际 JSON 失败率、fallback 比例和 token 统计调整，但不能把它误解为“每 8 条消息总结一次”。

## 5. 标注、预算与游标

批量标注输出固定长度 JSON 数组，包含：

- `is_reply_pair`：是否确实在回应前句
- `transferable`：脱离临时人名、局部梗和临时事实后是否仍可复用
- 接话动作、语义关系、强度、表达形式

单条与批量两个标注 prompt 都会直接枚举解析器使用的三组受控词表（`interaction_actions`、`semantic_relations`、`forms`），枚举串由同一份词表定义排序生成，不手抄第二套；prompt 要求只取表内词、没有匹配就填 `[]`。解析仍按原词表过滤表外值，词表本身未扩充。

语义标注走共享 Chat Completions 路径：Provider 注册模型可启用 `reasoning_effort_none_on_disable`（默认关闭）。仅当该模型实际关闭思考时，Bot 侧会同时携带 `reasoning_effort: none`；未启用、显式 `enable`/档位以及 Responses、Anthropic 路径均不追加。该选项用于兼容需要显式 `none` 才关闭思考的网关，`none` 仍需上游模型声明支持（例如 CPA 侧模型档位包含 `none`），Bot 不保证网关一定遵守。关闭思考与 `none` 的兼容性应按网关与模型实测后再启用。

Qwen 的 Chat Completions 请求关闭思考时，同时发送原生 `enable_thinking: false`，不只依赖通用 `thinking` 字段；该字段不追加到 DeepSeek、Responses 或 Anthropic 请求。上游是否真正停用思考仍应按响应与用量验证。

只有 `is_reply_pair=true` 且 `transferable=true` 的结果才写入语义样本；非法 JSON、缺必需布尔字段或类型错误解析为未判（None），不算负标签、也不写样本。显式 `false/false` 是有效负判断，可正常推进。仅当本轮所有候选都已判定（长度一致且无未判项）才推进该群的持久化游标。

送标注前先做确定性清洗：纯媒体 trigger、机器人菜单/欢迎话术、CQ 原码、URL、长数字与内部 token 元数据在本地直接跳过，不消耗预算，也不进入样本。

实时与后台语义标注共享同一分时额度，黑话提取单独计数，均按北京时间自然日累计。02、08、14、20 点四轮分别可使用当日上限的 25%、50%、75%、100%（向上取整），未用额度自动留到后面。午夜至 02 点重启共用首轮份额。能一次覆盖全部群时，每轮从不同的四分位开始，次日向前移动一个群；超出单轮上限时继续沿用分批游标。

任务的所有候选端点和密钥都处于额度冷却时，后台扫描与消费跳过模型调用，不占用本地额度。存在可用备用路由时继续处理。

语义标注预算配置为 `llm_semantic_style_realtime_daily_limit`，默认每天 600 次。预算计数文件位于：

```text
data/pb_webui/repeater_semantic_style/semantic_style_label_budget.json
```

预算按「语义层标注调用」预占，非 provider 内部 POST 硬限：一次批量请求算 1 次，逐条回退的每一次单条调用各占 1 次（provider 内部 key / endpoint failover 的多次 POST 不计入）。请求发起前在进程锁和跨进程文件锁内原子预占，避免多个 work worker 同时通过检查。

达到预算时，任务软跳过：不报失败、不推进游标，下一轮继续处理。请求失败按类型回退：最终 401/403/429 终止本批剩余请求、不逐条救援；`incomplete_token_limit` 允许拆单补救，每条最多尝试 1 次，但任一单条补救再次遇到截断即停止当前任务剩余单条与后续 chunk，避免连续消耗预算；unknown / transient 保留有限单条重试（最多 3 次）。已发请求的预占额度不退还。本轮存在未判项（解析 None 或短返回）时，先落盘已成功且符合接受条件的子集，但不推进游标，未判候选下轮重标——明确负标签不落盘，游标停滞时可能重复消费预算。

游标文件位于：

```text
data/pb_webui/repeater_semantic_style/semantic_style_group_cursors.json
```

key 是 `{bot_id}:{group_id}`，保存的是已处理到的 `(time, message_id)` 复合游标。它能防止正常重启后重复扫描整个历史窗口，同秒内消息也不会被秒级时间跳过；旧版仅存秒级时间戳的游标读作整秒已处理，兼容无需迁移。

## 6. 画像落盘与消费

语义样本和聚合画像分别保存在：

```text
data/pb_webui/repeater_semantic_style/examples.jsonl
data/pb_webui/repeater_semantic_style/profiles.json
```

语义样本写入、画像重建、游标更新和黑话词条保存在线程中执行，避免占用 work 事件循环。语义样本仍在进程锁和跨进程文件锁内按 `example_id` 去重，逐行写入临时文件，替换成功后用同批样本更新接话 ID 索引。查询时按路径、inode、修改时间和大小识别其他进程的替换，版本变化后重读样本。样本和画像保存成功后才能推进对应游标。画像缓存启动时加载，之后按周期刷新。

每个 example 按 `pair_kind` 区分两类来源：

- `conversation`：两个不同真人的前句→接话，可进入具体措辞参考和受控行为聚合。
- `continuation`：同一说话者的连续发言，只聚合表达结构（补充/转折/追问），不作两人对话，也永不直投。

旧样本读取时自动按「同作者连续发言」推导 `pair_kind`，无需重新标注。

画像使用 schema_version 3，样本聚合到三种模式：

- `direct_pairs`：保留真人前句→接话对供画像审计，v3 不将原句送入生成提示。
- `behavior_patterns`：受控 `action + relation + form + intensity` 聚合，含代表 trigger；达到 3 次且至少 2 名回复者才允许注入，渲染成 `【真人接话模式】` 中文指导。
- `continuation_patterns`：同人续句的结构模式，达到 3 次且至少 2 名说话者才注入，渲染成 `【本群续句习惯】`。

`llm_chat` 通过发言准入和当前回合决策后读取同群画像。工具、需要事实依据或禁止调侃的回合跳过群表达。v3 按以下顺序只选一种参考：

1. 按代表句相似度、出现次数选一个受控动作，只渲染受控动作和句式。分享成果时可回退到同类分享的支持、逗趣、追问或呼应。命中认真回应信号时只允许认同、安抚或支持，且关系须为赞同或呼应，跳过直投和后续回退。
2. 未命中动作时可用一种合格续句习惯。
3. 仍未命中且普通真人样本和段长记录各至少 20 条、段长中位数不超过 8 字时，普通文字闲聊用短句习惯替换通用口语提示。段长统计沿用已有混合画像。

行为反馈按账号、群和动作组合标识记录，不带真人原句；组合或其保留的历史来源负反馈分数达到 -4 时排除该模式。旧示例与自由文本策略只在 v2 回滚路径读取。

普通直投只对少数低风险受控 action（`agree`/`support`）发送代码内固定安全短句；需要同类 action 至少 2 次、来自至少 2 名回复者并命中代表 trigger。其它 action 只进 Provider prompt，不绕过模型复刻真人原句。

不向模型提供具体统计数字；分段上限与长度预算仍由 `reply_shape` 控制。

语义样本不是强制回复模板。人设、关系和当前回合决策优先，群级样本只提供局部表达差异。

## 6a. 迁移与回滚

`profiles.json` 首次以 v3 写入前会自动备份旧版到：

```text
data/pb_webui/repeater_semantic_style/backups/profiles-v2-<时间戳>.json
```

settings 记录 `active_pipeline`（默认 `v3`）。回滚只切换读取与注入到最近一份 v2 备份，不停止 v3 采集，也不改写主文件；WebUI 语义风格页提供「回滚 v2 读管线」维护操作。v2 备份保留 14 天，确认稳定后删除。

## 6b. 实验治理与熔断

注入位按 `bot × group × 北京自然日` 稳定分桶建立 10% 对照组：同一群当天体验一致，次日可换桶。

投递成功后记录 exposure（request、bucket、注入类型、source id、delivery source），后台约每 60 秒结算一次：

exposure 会记录所有符合条件的 LLM 文本投递，不代表该轮命中过语义指导。`injection_types` 区分 `direct_example`、`behavior_pattern`、旧版 `behavior_strategy`、`continuation_pattern` 和 `v2_style`；仅有直投候选不计为 prompt 注入。旧记录不回填新增类型，因此不能把不同版本的非空比例直接视为覆盖率变化。实验组也包含未注入回合，不能直接将两组的继续发言率差值归因于语义指导。

- 投递后 90 秒内、后续最多 3 条真人消息中出现目标用户再次发言：`target_followup=true`。不要求回复、引用或 @ Bot，因此只作为继续发言的代理指标，不能直接视为与 Bot 互动或语义注入收益。
- 高置信纠正/拒绝短语（如“别回”“答非所问”）：`negative=true`；现有“不可以”、撤回等显式 outcome 也计入。

实验至少累计 200 回合、对照至少 20 回合后，若实验负反馈率比对照高至少 3 个百分点且达到 1.5 倍，自动停用语义注入但继续采集；`experiment_governance` 状态暴露熔断原因与两组计数，WebUI 可人工确认恢复。

## 6c. 低风险游戏协议

协议独立于群表达画像，从语义游标窗口收集「Bot 提示 → 真人短命令」的 quoted 对。仅当：

- real 回复与 trigger 中显式候选（`发送「X」`/`回复「X」`）完全一致；
- 命令 2–16 字，不含管理、权限、付费、转账、登录、验证码、删除、退群、禁言等风险词；
- 同模板+命令累计 3 次且来自至少 2 名真人；

才允许自动回复。运行时定向满足明确 @、引用当前 Bot、账号标识之一，或「文本含别名且当前 Bot 是最近 3 分钟该群最后发言的本地 Bot」；无最近 Bot 不兜底。协议使用独立 `bot × group` 10 分钟冷却，不占普通直投配额。

数据文件：

```text
data/pb_webui/repeater_semantic_style/protocol_examples.jsonl
data/pb_webui/repeater_semantic_style/protocol_patterns.json
data/pb_webui/repeater_semantic_style/protocol_cooldowns.json
```

日常 Repeater 接话仍直接投递 Repeater 语料，不调用语义标注 LLM，也不经过 LLM 选句或润色。

## 6d. 群表达学习视图与样本维护

控制台 **AI 治理 → 群风格与语义** 提供独立的「群表达学习」卡片，不依赖顶部 Bot/群选择，可跨群浏览已学到的表达学习记录：

- `GET /pallas/api/common-config/llm/persona/semantic-style-groups` 按 `(bot_id, group_id, scene)` 返回画像摘要、接话策略、受控行为模式与续句模式；`query` 可匹配群号、Bot、前句/接话或策略文本，`limit` 上限 100。
- 选中某个群后，页面复用既有 `semantic-style-examples` 与 `persona/group-style` 接口查看该群的实际语义样本与回复习惯画像。
- `PUT /pallas/api/common-config/llm/persona/semantic-style-examples/{example_id}` 可修改样本的前句与接话；`DELETE` 可删除单条样本。写操作需写 token，并校验 `bot_id`、`group_id`、`scene` 归属。
- 编辑或删除后会原子重写 `examples.jsonl`、重建全部语义 profile 并刷新进程内画像缓存；删除清理已落库接话 ID 索引，不会改动原始群聊天记录，也不会创建新的手工表达库。

## 7. 回复形状不是语义风格

群回复画像由 `group_profiler` 从 `message` 表计算并写入 `group_config.style_profile`。它统计：

- 真人消息长度的平均值、p50、p90
- 单泡/多泡比例
- 每条消息的段数和段长分布
- 群活跃时间以及回答相关统计

该画像由独立的 dirty 刷新 worker 维护，默认约 20 分钟一轮。它决定 `reply_shape` 和 `reply_max_length` 的长度、段数及节奏取向，不负责判断一句话是否属于可迁移的接话风格。

## 8. 当前是否还会饿死

此前的确定性饿死来自两个问题：低样本群达到阈值后永久停止，以及每轮固定从排序头部取少量群。当前实现已经移除这两个条件，并采用：

- 6 小时周期
- 1024 群批量上限
- 轮转游标
- 每群持久化语义游标
- 预算或 LLM 失败不推进游标

当前活跃群规模低于 1024 时，一轮正常可以覆盖全部群，因此不会再因为群号排在后面而永久得不到任务。

仍然存在三个明确边界：

1. sweep 轮转游标目前只在进程内；活跃群超过 1024 且频繁重启时，尾部群可能延迟。
2. 每个本地 Bot 的群发现查询有 128 个上限；单 Bot 管理大量群时，发现层需要进一步分页或改为直接按群查询。
3. 单 job 回溯窗口上限为 96 页 × 32 条（约 3072 条）；消息极密集的群一轮可能取不完，剩余部分由下一轮游标继续，不会丢失但会延迟。

这些属于可观测的延迟或极端漏采边界，不是旧实现那种由固定排序造成的永久饿死。

## 9. 与记忆层的关系

当前多个记忆任务都可能使用 `memory_extract` 这个 task 名，但这只表示路由和计量分类，不表示它们已经共用一次 LLM 请求。当前仍是独立提交、独立结果和独立落库。

最适合尝试复用一次请求的是同一个群事件快照中的：

```text
auto_episode 事件摘要
graph extract 实体与关系
```

未来可以让一次请求返回独立结果头：

```json
{
  "summary": "事件摘要",
  "entities": [],
  "edges": []
}
```

代码仍需分别校验和落库：摘要失败不能抹掉图谱结果，图谱失败也不能让摘要丢失；预算、统计和失败状态按结果头记录。

以下任务暂不与群洞察混批：

- 人物事实：归属到具体 `(bot, group, user)`
- 好感度：单用户即时触发，有独立冷却和预算
- session summary：会压缩或删除旧会话历史，副作用不同
- 群表达语义标注：输入是前句→接话对，输出是迁移性与受控标签（动作/关系/形式/强度）

禁止跨 Bot、跨群、私聊与群聊混批。共同使用 Provider、预算工具或 work aux，不等于可以共同使用同一次模型提交。

## 10. 排障入口

| 现象 | 优先检查 |
| --- | --- |
| 群没有被调度 | 主进程日志中的“群洞察扫描”、Bot 是否已连接、近 7 天群发现上限 |
| 任务执行但没有新样本 | `message` 表是否有真人候选、游标文件、LLM 标注失败和 `transferable` 过滤 |
| 样例摘要为空 | WebUI scope 是否选择了实际有 profile 的 Bot，检查 `profiles.json` |
| 回复形态全为 0 | `group_config.style_profile` 更新时间、`group_style_refresh` dirty 刷新及 message 去重取数 |
| 预算快速耗尽 | `semantic_style_label_budget.json`、批量请求失败比例、fallback/retry 日志 |
| 实验注入未生效 | `active_pipeline` 是否 v2 回滚、`experiment_governance` 是否已熔断、群日是否命中对照桶 |
| 协议未响应 | 命令是否在显式候选、模板次数/真人门槛、冷却时间、最近发言 Bot 判定 |

代码入口：

- `pallas/core/platform/ingress/message_recorder.py`
- `pallas/product/llm/group_insight_processor.py`
- `pallas/product/llm/repeater_semantic_style.py`
- `pallas/product/llm/semantic_protocol.py`
- `pallas/product/llm/semantic_style_experiment.py`
- `pallas/product/persona/group_profiler.py`
- `pallas/product/persona/group_style_refresh.py`
- `packages/llm_chat/chat_message.py`
- `pallas/product/llm/assembler/chat_prompt.py`

相关页面：[LLM 上下文注入](llm-context-injection.md)、[LLM 输出路径](llm-output-path.md)、[LLM 与 Repeater](/guide/llm-and-repeater)。

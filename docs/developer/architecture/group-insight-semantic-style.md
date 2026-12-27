# 群洞察与回复习惯

群画像按群统计回复长度与节奏，行为反馈记录实际投递结果。群洞察不再提交 `repeater.semantic_style` 请求，也不从历史接话生成提示词或直接回复。

## 消息入库

群消息在统一 matcher 入口尽早旁路记录。`message_recorder` 使用有界队列异步批量写入 PostgreSQL `message` 表，不参与当前消息是否回复的决策。

每条消息至少包含：

- `group_id`、`user_id`、`bot_id`
- `plain_text`、`raw_message`、`sender_name`
- `message_id`、`reply_to_message_id`
- `time` 以及必要的消息状态字段

同群多账号的消息用 `(group_id, bot_id, message_id)` 去重。

Repeater 仍保留 `repeater.message` 的兼容写入路径。`repeater.learn` 是否因压力保护跳过，不会改变群洞察的事实来源：群洞察读的是已经入库的消息。

## 群洞察调度

主进程每 6 小时从过去 24 小时的活跃群中轮转选群，按群洞察账号检查插件作用域及黑话预算。`group.insight` 只处理 `jargon` 和 `style_profile`，升级前排队的 `semantic` 任务按未知任务跳过。

黑话扫描每 16 群暂停 0.5 秒，每批最多提交 16 项，分批间隔至少 120 秒。若 work 待处理数达到 64，或 `repeater.learn`、`repeater.message` 任一队列最早的待处理任务已等待 5 秒，暂停提交并每 30 秒复查。进入下一时段后停止旧批次。黑话词条保存在线程中执行。

`sweep-jargon.keys` 保存当前时段已提交的任务键。账号选择与表情习惯共用 `resolve_insight_bot`，保留原存储键 `semantic_style_bot_id`。

历史 `examples.jsonl`、`profiles.json`、标注预算和游标原地保留。请勿删除整个 `repeater_semantic_style` 目录，协议证据、冷却和黑话检查点仍在使用。

## 低风险游戏协议

`semantic_protocol` 复用黑话任务已过滤的消息窗口（最多 240 条），从引用或最近匹配的 Bot 提示中记录真人短命令，不另发模型请求。黑话扫描暂停、群采集关闭或旧采集设置禁用时，不新增观察。仅当：

- real 回复与 trigger 中显式候选（`发送「X」`/`回复「X」`）完全一致；
- 命令 2–16 字，不含管理、权限、付费、转账、登录、验证码、删除、退群、禁言等风险词；
- 同模板+命令累计 3 次且来自至少 2 名真人；

才允许自动回复。运行时定向满足明确 @、引用当前 Bot、账号标识之一，或「文本含别名且当前 Bot 是最近 3 分钟该群最后发言的本地 Bot」；无最近 Bot 不兜底。协议使用独立 `bot × group` 10 分钟冷却。

数据文件：

```text
data/pb_webui/repeater_semantic_style/protocol_examples.jsonl
data/pb_webui/repeater_semantic_style/protocol_patterns.json
data/pb_webui/repeater_semantic_style/protocol_cooldowns.json
```

日常 Repeater 接话仍直接投递 Repeater 语料，不调用语义标注 LLM，也不经过 LLM 选句或润色。

## 群回复画像

群回复画像由 `group_profiler` 从 `message` 表计算并写入 `group_config.style_profile`。它统计：

- 真人消息长度的平均值、p50、p90
- 单泡/多泡比例
- 每条消息的段数和段长分布
- 群活跃时间以及回答相关统计

`group_style_refresh` 默认约 20 分钟刷新一次有变更的群。`reply_shape` 和 `reply_max_length` 使用画像约束长度、段数及节奏。控制台「学习」可查看回复习惯、切换采集和使用范围；清空画像影响全群。

## 与记忆层的关系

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

禁止跨 Bot、跨群、私聊与群聊混批。共同使用 Provider、预算工具或 work aux，不等于可以共同使用同一次模型提交。

## 排障入口

| 现象 | 优先检查 |
| --- | --- |
| 群没有被调度 | 主进程日志中的“群洞察扫描”、Bot 是否已连接、过去 24 小时活跃群及黑话预算 |
| 回复形态全为 0 | `group_config.style_profile` 更新时间、`group_style_refresh` dirty 刷新及 message 去重取数 |
| 协议未响应 | 命令是否在显式候选、模板次数/真人门槛、冷却时间、最近发言 Bot 判定 |

代码入口：

- `pallas/core/platform/ingress/message_recorder.py`
- `pallas/product/llm/group_insight_processor.py`
- `pallas/product/llm/semantic_protocol.py`
- `pallas/product/persona/group_profiler.py`
- `pallas/product/persona/group_style_refresh.py`
- `packages/llm_chat/chat_message.py`
- `pallas/product/llm/assembler/chat_prompt.py`

相关页面：[LLM 上下文注入](llm-context-injection.md)、[LLM 输出路径](llm-output-path.md)、[LLM 与 Repeater](/guide/llm-and-repeater)。

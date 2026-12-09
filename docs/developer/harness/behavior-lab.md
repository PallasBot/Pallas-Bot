# 行为实验室（Behavior Lab）

面向「提示即验收」的反馈回路：用脱敏 fixture 驱动 OneBot 入站，在进程内复现消息运行时行为，捕获出站动作与结构化事件，并输出稳定 JSON 结果与修复提示。当前实现复用并扩展了 `tools/llm_event_harness.py`，不修改 `pallas/` / `packages/` 生产语义。

**Owner**: llm（`tools/llm_event_harness.py` 与 `tests/tools/test_llm_event_harness*.py`）
**验证状态**: unit（`uv run pytest tests/tools/test_llm_event_harness.py tests/tools/test_llm_event_harness_contract.py -q`）；本页对应能力为逐步新增，未接入 CI 全量门禁前以专项测试覆盖。

## 稳定结果契约

运行每个 fixture 输出一条稳定 JSON。字段：

| 字段 | 说明 |
| --- | --- |
| `case` / `variant` | fixture 名与变体标签 |
| `status` | `delivered` / `gate_skipped` / `direct_handled` / `timeout` / `failed` |
| `journey` | `command` / `matcher` / `llm` |
| `route` | 实际处理路由（`direct` / `matcher` / `llm_chat`） |
| `request_id` | 关联 ID（若生产链路提供） |
| `stages` | 事件阶段（脱敏后） |
| `prompt_hits` | provider 调用路径上记录的 system prompt 命中；脱敏后保留条数 |
| `outbound_actions` / `api_calls` | 出站动作（脱敏后） |
| `assertions` | 由 fixture `expect` 求值的结果：`expected` / `checks` / `passed` |
| `error` / `error_class` | 失败信息与错误类 |
| `repair_hint` | 一条面向排障的修复方向提示 |
| `redaction_summary` | 记录脱敏范围与掩码 |

**脱敏边界**：默认输出掩码 `[REDACTED]` 覆盖回复正文、出站 `message`、stage 中的消息/提示词正文，以及 `prompt_hits` 中每条记录的正文。`prompt_hits` 保留记录条数，因此可以判断是否进入 provider 调用路径，但不能由脱敏结果确认请求成功；`redaction_summary.redacted_stage_keys` 列出被掩码的 stage 键。工具内部 `EventResult.as_dict()` 的 `redact=False` 会保留原文，仅限明确受控的本地调试。实验性 A/B 事件工具仍使用这个原始接口并可能将原文写入输出；其接口未改为脱敏，输出不得当作可分享的脱敏结果。

## 运行前安全边界

- CLI 会先应用当前仓库配置到环境并初始化当前配置选定的数据库连接，然后才读取 fixture；它不是离线或无副作用的 dry-run。未经授权不要把它当作安全的离线真实回放运行。
- `FakeBot` 只记录 `send_group_msg`，并拒绝其他 Bot API；它不替换生产事件运行时、数据库、插件工具、HTTP 调用或模型 provider。LLM 旅程可能继续使用当前环境配置的 provider，并触发 FakeBot 未隔离的外部副作用。
- CLI 的 `--provider`、`--model`、`--temperature` 仅作为 `config` stage 的观测值写入结果，不会由 harness 用来替换生产链路实际解析的 provider、endpoint、模型或推理参数。`--prompt` 才会作为 prompt override 注入；这些观测值不代表模型已被替身或隔离。

## 隔离群聊回放验收

`tests/tools/test_llm_group_replay_acceptance.py` 通过 `run_event_case(runtime=...)` 使用真实 OneBot V11 Adapter 做事件转换，但将 dispatch 替换为测试回调。所有时间线都由合成 `Message` 和 mock repository 提供；provider 固定返回测试 JSON，工具与最终发送均为本地替身，不访问数据库、网络或真实模型。它验证组件/事件 seam，不运行 `initialize_event_runtime()` 或完整 `handle_llm_chat()`，因此**不是完整生产链路或真实模型验收**。

| case | 真实代码 | 替身与边界 |
| --- | --- | --- |
| 多人交叉、shadow 开/关 | OneBot Adapter、`run_event_case`/`FakeBot`、近期时间线构建与 sender bucket、当前轮模型响应校验、事件 stage 记录 | dispatch、repository、provider JSON、工具回调和发送；开关只控制测试 seam 是否计算/记录 shadow，不代表生产 feature flag |
| 低价值沉默 | OneBot Adapter、`decide_current_turn_with_model(enabled=False)` 及其规则决策、`FakeBot` 观测 | dispatch；provider 被设为一旦调用即失败，未运行完整 reply gate |
| 明确提及不能误沉默 | OneBot Adapter、`event_targets_self`、当前轮决策规则、`FakeBot` | dispatch、固定 provider JSON 和发送 |
| 引用负 ID 目标 | OneBot Adapter、reply ID 解析、候选登记/读取、规则决策、`resolve_llm_reply_delivery`、`FakeBot` | 合成候选、确定性 quote 冷却替身、dispatch 与 CQ 出站消息组装 |
| 时序排除 | OneBot Adapter、mock repository 上运行的近期时间线构建、sender bucket、当前轮决策、stage 记录 | dispatch、repository、固定 provider JSON 和发送；验证早于 120 秒、同秒与未来来源的排除，不声称理解语义话题切换 |

运行隔离验收：

```bash
uv run pytest tests/tools/test_llm_group_replay_acceptance.py -q
```

redact 断言覆盖样本文本、时间线正文与提示词；现有 JSON 契约会保留合成的收件群 ID（如出站 `group_id`），因此测试不声称所有 ID 均被隐藏，也不扩张产品脱敏语义。固定 provider 响应只验证决策代码对给定响应的处理，不验证模型质量、真实工具执行、完整路由或部署配置。

## Fixture 形态

`tools/fixtures/*.jsonl`，每行一个 JSON 对象：

```json
{
  "journey": "command",
  "name": "command.success",
  "event": { "self_id": "10001", "post_type": "message", "message_type": "group", "user_id": 30003, "group_id": 20002, "message_id": 1, "message": [{"type": "text", "data": {"text": "#pallas"}}], "sender": {"role": "member"} },
  "expect": { "route": "direct", "status": "delivered", "outbound": 1 }
}
```

- `journey` 决定如何解释结果：`command` → 直连命令路由，`matcher` → 兼容 matcher 路径，`llm` → LLM 对话路由。
- `expect` 是提示即验收的断言源，支持 `route` / `status` / `outbound`（最小出站条数）。缺失时为中性。

## 运行命令

```bash
# 全量跑命令旅程，结果脱敏 JSON 输出并可选落盘
uv run python tools/llm_event_harness.py \
  --fixtures tools/fixtures/harness_command.jsonl \
  --journey command --out /tmp/out.jsonl
```

## 首批旅程与覆盖

| 旅程 | fixtures | 覆盖成功 / 拒绝降级 / 失败重试 |
| --- | --- | --- |
| command | `tools/fixtures/harness_command.jsonl` | 是 |
| matcher | `tools/fixtures/harness_matcher.jsonl` | 是 |
| llm | `tools/fixtures/harness_llm.jsonl` | 是（复用既有 LLM 事件链） |

每类旅程用脱敏正文占位（成功/拒绝/重试），断言与修复提示即反馈回路的最小闭环。后续阶段可平滑扩展异步/分片旅程，不改变既有 LLM 旅程契约。

## 边界

- 只新增工具/测试/fixtures/文档与入口映射；生产代码字节级中性。
- 移除 fixture/调用即可回滚；不引入新的持久状态。
- 高风险生产动作与真实发送边界保留人工审批，不在工具内绕过。

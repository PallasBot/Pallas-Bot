# LLM 输出护栏与离线评测

本页补全 [LLM 输出路径](llm-output-path.md) 的「输出护栏」细节：从模型生成到进群的每一道过滤、命中后的退化语义，以及离线质量评测的用法。面向改动护栏链路、接线新过滤器、或要跑评测的开发者。

一句话模型：**护栏分两层——安全意识护栏（拦）与表现护栏（不拦安全、只调形态）**；命中后按 `allow / retry / fallback / silent` 四态收敛，最终由 `deliver_llm_callback_success` 返回 `DeliveryOutcome` 并逐气泡投递，写路径全部有回归点可观测。

## 判定顺序（从生成到进群）

```text
Provider 输出 / direct_candidate 直投
  └─ ① persona_output_firewall（kernel_runner.run_kernel_chat_job）
  │      硬规则命中 → retry（修正指令重生成，max_retries=1）→ 仍命中 → fallback → silent
  │      配置：llm_persona_output_firewall（运行时默认开启）
  └─ ② decision.action == "silent" → 空输出直接静默，不再回落兜底文案
  ▼ delivery.deliver_llm_callback_success（投递出口）
  │  ③ should_suppress_llm_duplicate_reply（与近期回复去重）
  │  ④ extract_sticker_marker（贴纸指令）
  │  ⑤ parse_structured_reply（JSON 契约 → 气泡数组，fail-closed）
  │  ⑥ resolve_output_filtered_chat_reply（段级清洗 + 硬/软拦词表 + fallback/静默）
  │      配置：llm_output_filter_enabled（默认 on）
  │  ⑦ split_short_reply_segments（short 取向单段 → 按句末标点拆 3 段）
  │  ⑧ strip_leading_self_at_mentions（开头 @ 自己 → 去）
   │  ⑨ 空回复无兜底：无正文（含查询工具命中但模型未成答）直接静默
  │  ⑩ apply_reply_postprocess（错别字/句尾句号，llm_reply_postprocess_enabled 默认 off）
  │  ⑪ replace_mention_tokens（未授权提及 token → 静默）
   ▼ 多气泡逐条投递（气泡间 0.5~3.5s 随机抖动；空回复静默不投递）
  落群成功后：会话回写 / auto_episode / reply_snapshot / reply_effect 评分
```

> 两层护栏里只有 ① 有重生成回路。输出过滤（⑥）命中后**只降级不重试**——换兜底文案，实在没有就静默。

## 护栏分层

两层护栏性质不同，先分清再查模块：

- **安全意识护栏（拦）**：内容本身有问题——泄提示词、自曝身份、人格崩坏、语料污染。命中后走退化逻辑（见[下一节](#决策与退化语义)）。
- **表现护栏（调形态）**：内容没问题，只是形态不合适——结构、长度、气泡拆分、@ 位置。只修形态，不拦安全。

### 安全意识护栏

由三个模块组成，各自独立判定：

**人设输出防火墙 · `persona_output_firewall.py`**

- 拦：提示词泄露、舞台指示、模型身份自曝、人格漂移、模板腔收尾等。
- 当前句相关性：`meta_style_leak` 识别用户未要求的「以后说短点」等风格确认；`current_turn_topic_mismatch` 检查短陈述后无端引入的拉丁字母专名。后者限实体介绍语境，跳过明显问句和翻译请求，仅记录规则 ID。
- 图片与查证依据由 `reply_grounding.py` 检查。按生成该回复时的输入区分原图、文字转述和加载失败。当前图加载失败时，引用图不能替代它。重写时保留原始提问，并根据新请求重新判断。
- 查询区分未执行、完成但为空、有结果。工具发现和同批尚未执行的调用不提供依据。允许如实报告空结果。收到纠正时检查无依据的强辩。规则只识别明显的声明，无法验证来源是否真的支持结论。
- 命中：按策略最多带修正指令重生成一次；已经调用工具或预算用尽时直接检查兜底，兜底不可用则静默。
- 配置：`llm_persona_output_firewall`（dict，运行时未指定 `enabled` 时开启）。

**输出过滤 · `output_filter.py`**

- 拦：语料污染片段、CQ 码、续写残片、垫词整句、客服设定腔（硬拦）；尬聊垫话（软拦）；内置严格下流词表（`resource/message_scrub/vulgar.txt`，与入站 message_scrub 同源）兜底拦 Bot 自己的下流输出。
- 命中：只降级不重试——换兜底文案，实在没有就静默。
- 配置：`llm_output_filter_enabled`（默认 `true`）+ `llm_output_filter_chat_hard_phrases` / `llm_output_filter_chat_soft_phrases` 词表；只作用于 chat profile（`LEGACY_LLM_CHAT_TASK_TYPES + CHAT_DRUNK`）。

**字符契约 · `structured_reply.py` 的 `validate_reply_chars`**

- 拦：坏 token、单条超 500 字、无正文。
- 内建校验，无独立开关。

**密钥泄露防护 · `secret_guard.py`**

- 入站：LLM 用户文本、会话存储内容、群消息旁路记录与记忆写入前，对当前配置/环境/Provider 中的密钥值和常见 `sk-`/`key-`/`ghp_` 格式打码为 `[已屏蔽]`。
- 出站：LLM 群聊/私聊投递、Repeater 群回复与跨进程 bot action 发送前检查疑似密钥；命中则取消该次发送，并把脱敏后的原因与截断上下文写入 `data/llm/security/secret_leak.log`，日志不包含密钥原文。

### 表现护栏

由 `reply_postprocess.py`、`structured_reply.py` 的拆分逻辑与 `delivery.py` 的去重 / 节奏控制组成：

- JSON 契约校验：坏结构整条不回（fail-closed）
- 超长找干净断点压短，短回复按句末标点拆多气泡
- 去掉开头多余的 @；空回复直接静默
- 错别字 / 句尾句号修正：`llm_reply_postprocess_enabled`（默认 `false`）
- 与近期回复去重、气泡间随机抖动

两个边界：

- 每条气泡没有独立权限；`@某人` / 引用装饰只作用于第一条气泡。
- `apply_reply_postprocess` 不影响反馈回写：`learned_reply_text` 用的是 postprocess 前的文本。

## 决策与退化语义

护栏最终把回复收敛到四态：

| 状态 | 何时 | 落到哪 |
| --- | --- | --- |
| `allow` | 全部通过 | 走 ⑤→⑪ 正常逐气泡投递 |
| `retry` | 防火墙命中且策略 `retry_then_fallback` | 带修正指令重生成一次，仍命中则下行 |
| `fallback` | 防火墙 / 过滤给出兜底文案 | 优先任务 `fallback_text`，无则内建；兜底文案也要过自检，不过则升 `silent` |
| `silent` | 副作用工具明确成功后无可见对白，或非显式闲聊无正文 | 不投递，不再回落兜底文案 |
| `failed` | 查询任务无可见结果、投递目标缺失或发送失败 | 不伪装为 `delivered=True`；查询任务优先发送确定性失败说明 |

查询任务空回复同样直接静默：模型返回 `PASS`、结构化解析失败或输出过滤清空时，不再发「查到了 / 没找到 / 查询失败」等可见兜底（原兜底文案已撤销）。

三条补充：

- 防火墙 `severity=soft` 且仅命中 `roleplay_stage_direction` 时会放行。
- 空回复不再有可见兜底：查询工具命中但模型无正文时同样静默。
- 防火墙命中后 agent trace 会脱敏再落盘（`redact_agent_trace_for_firewall`）。

## 可观测契约

护栏命中已接进任务指标，与使用量共用同一条日汇总管道：

| 项 | 现状 |
| --- | --- |
| 拦截计数 | `task_metrics` 事件 `persona_firewall_hit` / `persona_firewall_retry` / `output_filter_block` / `reply_silenced`，埋点在 `kernel_runner.py` 防火墙判定与 `delivery.py` 过滤出口；随日汇总落 `llm_task_stats.json`，控制台 `GET /common-config/llm/task-stats` 可查 |
| 拦截日志 | 防火墙：`log_rate_limited("llm.persona_output_firewall")` + trace 字段 `persona_output_firewall`；输出过滤：`llm.output_filter.*`（orphan_particle / stage_direction / truncated / char_guard） |
| 使用量聚合 | `task_metrics.py` `record_bot_llm_task/route`（内存自增 → 日回落盘）、`token_metrics` / `provider_request_metrics` / `rag_metrics`（`llm_daily_stats.json`）→ `model_admin.fetch_llm_task_stats` → 控制台 |
| 逐任务 trace | `runtime_debug` 单条可看，无聚合 |

## 离线质量评测

用固定用例离线跑模型、量化回复质量，改提示词或换模型前后对比用。**匿名、不投递、不写记忆**。

::: warning 入口须知
独立脚本 `tools/run_llm_quality_eval.py`：不属于 `pallas` 命令族，也没有 WebUI / API 入口；结果 JSON 直接打到 stdout。
:::

### 跑法

```bash
uv run python tools/run_llm_quality_eval.py [--matrix default|anonymous] [--judge] [--write-baseline] [--system-prompt <file>]
```

| 参数 | 作用 |
| --- | --- |
| `--matrix anonymous` | 跑 87 例匿名矩阵（缺省 `default` 是 6 例速测） |
| `--judge` | 对每条回复追加一次 LLM 评审 |
| `--write-baseline` | 把本次结果追加进本地基线 JSONL，供后续对比 |
| `--system-prompt <file>` | 换用别的静态 system prompt 文件 |

### 用例

| 矩阵 | 规模 | 覆盖 |
| --- | --- | --- |
| `default` | 6 例 | 在线确认、短事实、情绪、接梗、叫早、直接回答 |
| `anonymous` | 3 persona × 29 场景 = 87 例 | 图片加载与真伪 / 用户纠正 / 工具调用 / 记忆 / 隐私 / 边界 / 沉默判断等 |

### 评分

- **LLM 评审维度**（`--judge` 时输出，1–5 分）：grounded / naturalness / overexplained / persona_drift / memory_factuality / tool_faithfulness / silence_correctness
- **启发式回复效果分**（每次运行都给，不依赖 LLM）：`heuristic_reply_effect_scores` 给出 social_presence / warmth / competence / appropriateness / uncanny_risk。
- 两者还评估当前句相关性 `relevance`、事实依据 `factual_grounding`、上下文连续性 `context_continuity` 和风格泄漏 `style_meta_leak`。前三项越高越好，风格泄漏与其他风险项越高越差。启发式只反映规则信号，3 分表示中性，不能证明事实属实。
- 启发式 v4 对明确关心和敌意分别给出温度分 4 和 2，单纯转述保持中性。能力分在答偏或无依据的查证等规则命中时下调，其余非空回复默认 3 分。客服腔的社交分不会因句子短而回升。离线评测和投递后评分共用这些规则。
- 开启 `llm_reply_effect_eval_enabled` 后，投递成功时用当前用户句和投递文本做启发式评估。记录包含 `heuristic_version` 和 `quality_rule_ids`，不额外保存用户句。重试前的命中计入 `persona_firewall_hit`，与投递后的评分分开统计。

::: info 运行约束
- 走 `complete_chat_message` 的默认 provider：temperature=0、预算 96 token（`task_token_budget("offline_quality_eval")`）、不挂工具。
- system prompt 静态读 `pallas/product/persona/at_chat_system_prompt.txt`，不读牛格与运行时数据。
- 未按 provider / model 分档，暂不支持 A/B 对比。
:::

### 基线与对比

基线由 `offline_quality_history.py` 落在 `pb_webui` plugin_data_dir 下的 `pallas_llm/quality_baselines.jsonl`：

| 函数 | 用途 |
| --- | --- |
| `record_quality_baseline` | 追加一次运行 |
| `summarize_quality_baseline` | 按 persona / scene / rule_id 聚合 |
| `compare_quality_baselines` | 标出分数回退与新增 rule_id |

## 后续阅读

- [LLM 输出路径](llm-output-path.md) · [Agent 生命周期](agent-lifecycle.md)
- [LLM 与 AI 运维](/maintainer/operate/llm-and-ai)
- [平台横切能力全景](cross-cutting-concerns.md) · [多牛协同面](multi-bot-collaboration.md)

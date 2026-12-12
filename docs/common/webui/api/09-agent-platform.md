# Agent Platform API

社交型 Agent 平台控制台接口：人物事实、同意、观察队列、任务、口癖与工具目录。实现：`packages/pb_webui/agent_platform_api.py`。

前端：人物 / 任务等在 **AI 观测**；工具清单与覆盖在 **AI 配置 → 接话 → 工具**。使用说明见 [AI 扩展 · 观测与策略](/guide/ai#聊得起来之后ai-观测与对话策略)。

基址与鉴权同 [WebUI API 契约](/common/webui/api/)。写操作需写 token（`X-Pallas-Token` 或会话写权限）。

下表路径相对 `/pallas/api`。

## 总览与工具目录

| 方法 | 路径 | 写 | 说明 |
| --- | --- | --- | --- |
| GET | `/llm/agent-platform/overview` | | Query：`bot_id`、`group_id`（可选）。返回工具数、范围内任务数和未完成数 |
| GET | `/llm/agent-platform/tools` | | 与对话配置页工具目录同源的可调用清单与策略摘要 |

## 人物事实与同意

| 方法 | 路径 | 写 | 说明 |
| --- | --- | --- | --- |
| GET | `/llm/agent-platform/person-facts` | | Query：`bot_id`（必填）、`group_id`、`user_id`、`limit` |
| POST | `/llm/agent-platform/person-facts` | 是 | Body：`bot_id`、`user_id`、`content`；可选 `group_id`、`scope`、`source`、`confidence` |
| POST | `/llm/agent-platform/person-facts/correct` | 是 | Body：`fact_id`、`content`；可选 `preview_only`、`expected_version` 与完整作用域 `bot_id`、`group_id`、`user_id`、`scope` |
| GET | `/llm/agent-platform/consent` | | Query：`user_id`；可选 `platform`（默认 `qq`） |
| POST | `/llm/agent-platform/consent` | 是 | Body：`user_id`、`granted`；可选 `platform`、`scopes` |

客户端必须先读取人物事实 GET 响应中的 `data.supports_correction_preview`，且仅在其为 `true` 时发送 `preview_only: true`；旧版服务会忽略该字段并执行真实写入。预览仍需写入密钥，不会修改人物事实或 consent。预览返回直接命中的同作用域事实及版本变化；无来源血缘的派生记录列为未知范围，不会被全局文本替换。确认写入时可提交预览所得 `current_version` 作为 `expected_version`，并携带完整作用域四元组；版本冲突返回 `409`，作用域不匹配按未找到处理。旧客户端省略这些保护字段时仍兼容。

## 观察队列

| 方法 | 路径 | 写 | 说明 |
| --- | --- | --- | --- |
| GET | `/llm/agent-platform/observations` | | Query：`bot_id`、`group_id`、`status`（空或 `all` 表示全部）、`limit`。`data.queue_size` 为当前队列大小 |

## 任务

| 方法 | 路径 | 写 | 说明 |
| --- | --- | --- | --- |
| GET | `/llm/agent-platform/tasks` | | Query：`bot_id`、`group_id`、`state`（`all` / `open` / `closed`）、`offset`（默认 0）、`limit`（默认 50，最大 200） |
| POST | `/llm/agent-platform/tasks/reminder` | 是 | Body：整数 `bot_id`、`group_id`、`user_id`，`text`（1–200 字）和 `run_at`（未来 7 天内的 Unix 秒）。仅创建一次性提醒，到期结果可查，不主动发送消息 |
| POST | `/llm/agent-platform/tasks/cancel` | 是 | Body：`task_id` 及该行的整数 `bot_id`、`group_id`、`user_id`。只允许取消与归属完全匹配的未完成任务 |

未传范围时包含归属不完整的历史记录；指定 Bot 或群时仅返回归属明确且匹配的任务，`group_id=0` 指私聊。任务按写入顺序从新到旧排列。`task_count`、`open_tasks` 在状态筛选前统计，未完成仅指 `pending` 和 `running`。`total` 为状态筛选后的总数，`count` 为本页条数。存储不可读时返回 503，不按空列表处理。旧版控制台只传 `task_id` 时无法取消，请同步升级。

创建提醒后保留返回的 `task_id`。在原 Bot、群（或私聊）和用户的会话中，可通过 `task.status` 查询；维护者也可在控制台查看已结束任务。成功时 `artifacts` 仅有一条 `kind=reminder` 的结果。若到期后 24 小时仍未处理，下次检查会标为失败。取消与到期处理以先写入者为准，已结束或归属不符时取消返回 404。

## 口癖

| 方法 | 路径 | 写 | 说明 |
| --- | --- | --- | --- |
| GET | `/llm/agent-platform/catchphrases` | | Query：`bot_id`、`status`（可选） |
| POST | `/llm/agent-platform/catchphrases/resolve` | 是 | Body：`entry_id`；`action` 为 `approve` 或 `reject` |

## 前端对应

WebUI：`src/api/agentPlatformApi.ts`；页面 `AiPeoplePage` / `AiToolsPage` / `AiTasksPage`。

离线 Schema：`openspec/pallas-console-v1.json`（`uv run python tools/sync_console_openapi.py`）。

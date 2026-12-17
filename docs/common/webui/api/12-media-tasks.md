# 媒体任务 API

媒体服务（唱歌、牛牛说、点歌、播放、画画）的异步任务观测接口。实现：`packages/pb_webui/media_tasks_api.py`、`pallas/core/platform/ai_callback/media_task_ledger.py`。

前端：**AI 观测 → 任务 → 媒体任务**（`AiTasksPage` + `AiMediaTasksPanel`）；媒体页顶部提供「媒体任务」跳转。

基址与鉴权同 [WebUI API 契约](/common/webui/api/)。下表路径相对 `/pallas/api`。

| 方法 | 路径 | 写 | 说明 |
| --- | --- | --- | --- |
| GET | `/llm/media-tasks` | | Query：`bot_id`、`group_id`（`0` 为私聊）、`capability`（`sing` / `tts` / `play` / `request` / `draw`）、`state`（`all` / `active` / `succeeded` / `failed` / `cancelled` / `timeout`）、`submitted_from` / `submitted_to`（Unix 秒，开始含、结束不含）、`q`（任务 ID、QQ、歌曲、音色或消息 ID）、`offset`（默认 0）、`limit`（默认 50，最大 200） |
| GET | `/llm/media-tasks/{request_id}` | | 可选 Query：`bot_id`、`group_id`；指定范围与任务归属不符时返回 404 |

列表按提交时间、请求 ID 从新到旧排列。时间和关键词先于状态统计筛选；响应返回实际使用的筛选值。`counts` 在 `state` 筛选前按当前范围与能力统计：`all`、`active`、`succeeded`、`failed`、`cancelled`、`timeout`；`active` 表示已提交、尚未收到终态回调。`total` 为状态筛选后的总数，`count` 为本页条数。任务记录包含归属、能力、状态、提交 / 回调 / 完成时间、派生耗时（`queue_wait_ms` 从提交到首次执行阶段、`task_runtime_ms` 从首次执行阶段到回调收到；无真实阶段时二者为空；`callback_wait_ms` 提交至回调、`delivery_ms` 回调至结束、`duration_ms` 总耗时）、失败分类、白名单参数与结果以及阶段事件（`submitted`、`callback_received`、`succeeded` / `failed` / `cancelled` / `timeout`）。存储不可读时返回 503，不按空列表处理。

任务由 Bot 在任务登记、回调领取、结果投递、取消与超时时写入 `data/pb_webui/pallas_llm/media_tasks.json`（受跨进程文件锁保护，只保留 7 天内的终态记录与最近 500 条；可用 `PALLAS_MEDIA_TASK_RETENTION_SEC`、`PALLAS_MEDIA_TASK_MAX_RECORDS`、`PALLAS_MEDIA_TASK_TIMEOUT_SEC` 覆盖）。不保存 TTS 正文、Prompt 原文、鉴权信息或音频二进制。

阶段事件来自两侧：Bot 侧生命周期记录 `submitted`、`callback_received`、`succeeded` / `failed` / `cancelled` / `timeout`；媒体服务侧通过 `POST /pallas/api/internal/media-tasks/{request_id}/progress`（AI Bearer 鉴权）推送 `event=stage`，`detail` 为阶段 ID（如 `queued`、`download`、`slice`、`separate`、`svc`、`mix`、`splice`、`synthesize`、`select_song`、`load_song`、`cache_hit`），`status` 为 `started` / `completed` / `failed`。内部进度接口只接受受控阶段与状态，任务不存在、已终态、收到回调或阶段不受支持时返回 `ignored`；只有实际领取的回调可纠正观测超时；任务管理器已确认的本地硬超时不可恢复。忽略或重复的进度不重写账本。

离线 Schema：`openspec/pallas-console-v1.json`（`bash tools/run_console_openapi.sh sync`）。

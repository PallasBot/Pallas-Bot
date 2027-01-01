# 媒体任务 API

媒体服务（唱歌、牛牛说、点歌、播放、画画）的异步任务观测接口。实现：`packages/pb_webui/media_tasks_api.py`、`pallas/core/platform/ai_callback/media_task_ledger.py`。

前端：**AI 观测 → 任务 → 媒体任务**（`AiTasksPage` + `AiMediaTasksPanel`）；媒体页顶部提供「媒体任务」跳转。

基址与鉴权同 [WebUI API 契约](/common/webui/api/)。下表路径相对 `/pallas/api`。

| 方法 | 路径 | 写 | 说明 |
| --- | --- | --- | --- |
| GET | `/llm/media-tasks` | | Query：`bot_id`、`group_id`（`0` 为私聊）、`capability`（`sing` / `tts` / `play` / `request` / `draw`）、`state`（`all` / `active` / `succeeded` / `failed` / `cancelled` / `timeout` / `interrupted`）、`submitted_from` / `submitted_to`（Unix 秒，开始含、结束不含）、`q`（任务 ID、QQ、歌名、歌曲 ID、音色或消息 ID）、`offset`（默认 0）、`limit`（默认 50，最大 200） |
| GET | `/llm/media-tasks/{request_id}` | | 可选 Query：`bot_id`、`group_id`；指定范围与任务归属不符时返回 404 |

列表按提交时间、请求 ID 从新到旧排列。时间和关键词先于状态统计筛选；响应返回实际使用的筛选值。`counts` 在 `state` 筛选前按当前范围与能力统计：`all`、`active`、`succeeded`、`failed`、`cancelled`、`timeout`、`interrupted`；`active` 包含已提交、排队、执行与投递中的任务。`total` 为状态筛选后的总数，`count` 为本页条数。任务记录包含归属、能力、状态、提交 / 回调 / 完成时间、派生耗时（见下表）、失败分类、白名单参数与结果以及阶段事件（`submitted`、`callback_received`、`delivery_started`、`succeeded` / `failed` / `cancelled` / `timeout` / `interrupted`）。存储不可读时返回 503，不按空列表处理。

点歌与翻唱的 `details` 可包含登记时选中歌曲的 `song_id`、`song_name` 与可选 `song_artist`（原曲艺人，多位用 ` / ` 分隔）；翻唱音色仍是独立的 `speaker`。歌手只接受非空字符串，经现有长度限制清洗。后续回调结果不覆盖歌名、歌手；历史缺字段不迁移，搜索仍支持歌名子串、歌曲 ID 或任务 ID。

| 耗时字段 | 起点、终点及来源 |
| --- | --- |
| `queue_wait_ms` / `task_runtime_ms` | AI 执行摘要，缺少可信摘要为空 |
| `callback_wait_ms` | Bot 提交至回调实际领取 |
| `delivery_ms` | 实际媒体发送接口起点（`delivery_started_at`）至明确发送结果（`delivery_finished_at`），不含排队或读取文件。无明确结果为空。旧版的「回调至结束」不是本指标，旧记录两个时间戳均为空，不补造数值。 |
| `duration_ms` | Bot 提交至本地结束（含观测截止）。并非 AI 端执行耗时。 |

时间缺失、倒序或不可信时返回空值，零毫秒是有效观测值。AI 生成失败、读取失败、无账号或无目标不产生投递耗时；明确发送失败为 `failed/delivery_failed`，未知送达（包括网络回执丢失、处理中断或截止未有结果）为 `interrupted/delivery_unknown`。提交端可标记 `connect_failed`（连接未建立）、`submit_rejected`（明确提交拒绝）、`auth_failed`、`queue_failed`；旧 `submit_failed` 表意通用。禁止把错误原文或文本兜底发送当成媒体送达证据。

任务由 Bot 在任务登记、回调领取、结果投递、取消与超时时写入 `data/pb_webui/pallas_llm/media_tasks.json`（受跨进程文件锁保护，只保留 7 天内的终态记录与最近 500 条；可用 `PALLAS_MEDIA_TASK_RETENTION_SEC`、`PALLAS_MEDIA_TASK_MAX_RECORDS`、`PALLAS_MEDIA_TASK_TIMEOUT_SEC` 覆盖）。账本不保存 TTS 正文、Prompt 原文、鉴权信息或媒体二进制。画画用户实际文字需求和已确认图片投递结果可由「记录任务正文」开关按需记录在独立短期存储中（默认关闭，最长 24 小时，关闭即清除）；仅授权的任务详情返回可选 `body`，列表与日志均不含正文。旧画画插件或旧记录未采集时为空。 新版直连画画插件的结束记录还可在 `details` 中返回首次请求（`requested_model/provider/gateway`）、末次尝试（`last_model/provider/gateway`）、已解析有效图片的线路（`processed_model/provider/gateway`）、实际发送确认线路（`delivered_model/provider/gateway`）与线路切换标志 `route_fallback`；`response_model` 只取有效图片响应明示的顶层模型。处理线路请求模型不是实际处理模型；上游未回传时无法确认实际模型。路由元数据不受正文开关影响，不含网关 URL/密钥；旧插件和远端无可靠证据时不推算。

阶段事件来自两侧：Bot 侧生命周期记录 `submitted`、`callback_received`、`delivery_started`、`succeeded` / `failed` / `cancelled` / `timeout` / `interrupted`；媒体服务侧通过 `POST /pallas/api/internal/media-tasks/{request_id}/progress`（AI Bearer 鉴权）推送 `event=stage`，`detail` 为阶段 ID（如 `queued`、`download`、`slice`、`separate`、`svc`、`mix`、`splice`、`synthesize`、`select_song`、`load_song`、`cache_hit`），`status` 为 `started` / `completed` / `failed`。内部进度接口只接受受控阶段与状态，任务不存在、已终态、收到回调或阶段不受支持时返回 `ignored`；只有实际领取的回调可纠正观测超时；任务管理器已确认的本地硬超时不可恢复。忽略或重复的进度不重写账本。

失败阶段可包含 `failure_class` 和 `failure_detail`，最终失败详情可见于 `details.failure_detail`。例如，`slice_failed` 搭配 `chunk_out_of_range` 表示请求索引超出切片范围，搭配 `no_slices` 表示没有生成片段。详情仅保留已知原因码或异常类型，不包含上游异常正文。缺失或旧版未上报时允许为空。对于 `delivery_unknown`，网络异常或取消仅表示未能确认送达，不应自动重发。

回调领取后独立使用 `PALLAS_MEDIA_TASK_DELIVERY_TIMEOUT_SEC`（默认 300 秒，且至少 OneBot 配置的 API 超时加 120 秒、最少 60 秒）处置缺失投递结果，与等待回调的 3600 秒静默期限和默认 86400 秒登记硬 TTL 区别。扫描只落观测中断；同一个已领取实例的明确结果可纠正，保留两次事件。远端可信 timeout 仅更新观测，不撤销 Bot 绑定。可选 `callback_binding_expired=true` 表示已知本地登记硬过期、不可再次投递；false 或缺失不代表具有发送资格。回调重复领取仍由原 TaskManager 拒绝。关闭远端核对时，定时扫描仍结束本地超时和中断记录。

开启 `PALLAS_MEDIA_TASK_RECONCILE=true` 后，按上次核对时间或首次提交时间轮询最多 16 条，每轮最多 20 秒；单次请求 3 秒、响应上限 64 KiB。只接受与登记时提交服务指纹匹配的当前配置来源、Redis 数据源、request_id 和能力，不跟随重定向；旧记录无指纹时跳过远端核对。已软超时只在 300 秒内补查、不得恢复发送权限，硬期限优先。

离线 Schema：`openspec/pallas-console-v1.json`（`bash tools/run_console_openapi.sh sync`）。

# 黑话词条 API

管理群内黑话/缩写/特定说法的词条与释义。运行时会从群聊消息中自动学习候选，并在 `@牛牛` 对话上下文中命中时以【群黑话参考】块提供释义；读取范围按群与互通组的 `jargon` 能力合并（非传递）。

实现：`packages/pb_webui/jargon_api.py`、`pallas/product/jargon.py`。数据保存在 `data/pallas_config/jargon.json`。学习由群洞察后台任务触发，受每日抽取预算限制。

基址与鉴权同 [WebUI API 契约](/common/webui/api/)。写操作需写 token（`X-Pallas-Token` 或会话写权限）。下表路径相对 `/pallas/api`。

| 方法 | 路径 | 写 | 说明 |
| --- | --- | --- | --- |
| GET | `/jargon` | | Query：`group_id`、`status`（`pending` / `active` / `rejected`）、`query`（匹配词条或释义） |
| GET | `/jargon/{entry_id}` | | 单个词条详情 |
| POST | `/jargon` | 是 | Body：`group_id`、`term`、`meaning`；可选 `status`（默认 `active`）、`confidence`、`allow_update` |
| PUT | `/jargon/{entry_id}` | 是 | Body：当前 `revision`，及可选 `meaning`、`status`、`confidence`、`allow_update`；版本冲突返回 `409` |
| DELETE | `/jargon/{entry_id}` | 是 | 可选 Query：`revision`；版本冲突返回 `409` |

约定：

- 同一群内词条按归一化文本唯一，重复创建返回 `409`。
- `status=active` 的词条才会进入提示词参考；`pending` 等待更多证据或人工确认；`rejected` 不再自动更新。
- `allow_update=false` 时暂停自动学习覆盖该词条。
- 自动学习默认要求群内近期至少有 3 条真人消息；每日最多 100 次抽取调用（按进程共享的 daily budget 计数）。学习到的词条在置信度 ≥0.7 或累计 2 条证据时自动生效，否则保持 `pending`。
- 删除、驳回不删除原群聊天记录；注入只提供词语释义参考，不会要求模型照搬或复述原词。

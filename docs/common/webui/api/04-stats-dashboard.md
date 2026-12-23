# 仪表盘与统计

## 系统观测与入站调度

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/shard-registry` | 旧版部署兼容接口；不代表当前支持分片运行 |
| GET | `/shard-observability` | 旧版观测兼容接口；不作为当前运行态依据 |
| GET | `/ingress-dispatch` | 中央入站调度指标（lane、matcher 预激活等） |

前两项仅为旧版 API / 控制台客户端兼容保留；新部署使用统一运行时，不应依赖其推断进程拓扑。

## 消息与控制台统计

| 方法 | 路径 | Query | 说明 |
| --- | --- | --- | --- |
| GET | `/message-stats` | `self_id?` | 收/发消息、API 调用历史等 |
| GET | `/console-daily-stats` | `self_id?`, `start?`, `end?` | 控制台日统计（插件运行、matcher 等） |
| GET | `/plugin-run-stats` | | Matcher 错误与运行统计（日志错误页） |
| GET | `/log-errors` | `log_source?, q?, tb_limit?, limit?` | 查询保留的报错归档；关键词及来源在截取最近记录之前筛选 |
| POST | `/log-errors/cleanup` | | 删除全部报错归档（非当前筛选结果） |

不传 `self_id` 时，新版 `/console-daily-stats` 额外返回 `active_groups_by_day`（每项含 `date` 和 `active_groups`）。每个自然日按群号跨 Bot 去重，今天合并已落盘与实时记录；没有已知记录的日期不填零。不返回群号，也不改变原有按 Bot 分行的 `rows`。

## 社区与语料

| 方法 | 路径 | Query | 说明 |
| --- | --- | --- | --- |
| GET | `/community-stats` | | 社区中心公开统计快照 |
| GET | `/community-corpus-hot` | `period`, `tab`, `mode` | 社区语料热度 |
| GET | `/local-corpus-hot` | 同上 | 本机语料热度 |
| GET | `/corpus-status` | | 语料联邦状态 |
| GET | `/federation-onboarding` | | 联邦接入引导信息 |
| GET | `/community-gallery` | `limit`, `mine` | 社区投稿列表（默认代理中心 `/v1/gallery/posts`；offline 时回退本部署本地留底，`mine=true` 无远端时返回本地投稿） |
| POST | `/community-gallery` | multipart | 提交投稿（正文 / 图片 / 可选 Bot；先写本地留底，再 best-effort 同步社区中心，offline 也保留本地副本） |
| DELETE | `/community-gallery/{post_id}` | | 撤下本部署投稿（本地删除 + best-effort 远端删除） |

## 前端对应

- 首页：`fetchSystem`、`fetchMessageStats`、`fetchConsoleDailyStats`、`fetchShardObservability`（旧版兼容）、`fetchIngressDispatch`
- 社区页：`fetchCommunityStats`、`fetchCommunityCorpusHot`、`fetchLocalCorpusHot`、`fetchCommunityGallery`
- 日志错误：`fetchPluginRunStats`、`postLogErrorsCleanup`

实现：`stats_dashboard_api.py`、`console_metrics_runtime.py`；社区 `pallas/product/community_stats/`、语料 `pallas/product/corpus/`。旧版兼容接口不属于当前运行时架构。

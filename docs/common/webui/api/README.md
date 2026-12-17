# Pallas WebUI API 契约

控制台 JSON API 由主仓 `pb_webui` 插件提供；前端 [Pallas-Bot-WebUI](https://github.com/PallasBot/Pallas-Bot-WebUI)（React）通过 `consoleApi.ts` 调用。默认静态产物目录为 **`data/pb_webui/public-react/`**。

本目录按控制台能力分域列出路径与写操作约定，保持参考手册风格。普通 LLM 聊天配置在侧栏 **AI 配置**（Bot Provider）；`/ai-extension/*` 仅覆盖媒体 Runtime / 遗留 RWKV，不是普通聊天前提。

实现源码：

- 编排入口：`packages/pb_webui/extended_api.py`（`register_extended_api`，挂载各域 `register_*_router`）
- 域路由模块：`auth_security_api`、`system_home_api`、`plugins_console_api`、`common_config_api`、`llm_product_api`、`stats_dashboard_api`、`social_api`、`db_api`、`instances_configs_api`、`update_api`、`ai_extension_api`、`logs_api`，以及 `acl_api`、`llm_ops_api`、`memory_graph_api`、`agent_platform_api`、`media_tasks_api`、`sharing_groups_api`、`jargon_api`、`console_metrics_runtime`、`extended_common`
- 轻量健康检查：`packages/pb_webui/api.py`
- 登录与静态页：`packages/pb_webui/public.py`
- 配置段 / 插件页：`pallas/console/webui/`

## 基址与格式

| 项 | 值 |
| --- | --- |
| 默认控制台基址 | `/pallas/` |
| API 前缀 | `/pallas/api`（与 `pallas.toml` / WebUI 配置中的 `base` 一致时为 `{base}/api`） |
| 响应信封 | `{"ok": true, "data": ...}` 或 HTTP 4xx/5xx + `detail` |
| 在线 Schema | Bot 运行时可访问 `/pallas/api/openapi.json`（仅控制台前缀下接口） |
| 离线导出 | `bash tools/run_console_openapi.sh sync` → `openspec/pallas-console-v1.json`（同级有 WebUI 仓时一并 gen 类型） |

前端类型：WebUI 仓 `src/api/generated/pallasConsoleOpenapi.ts`（由 openspec 生成）与 `src/api/pallasTypes.ts`；请求封装见 `src/api/consoleApi.ts`。更完整的双仓流程见 [WebUI 前端开发 · OpenAPI 契约](../../../developer/webui.md#openapi-契约)。

## 鉴权

| 方式 | 说明 |
| --- | --- |
| 浏览器会话 | 登录后 Cookie `pallas_console_session`（`POST /pallas/api/auth/login`） |
| Header | `X-Pallas-Token: <token>`（与配置中的控制台 token 一致） |
| Query | `?token=<token>`（部分写操作兼容） |

- **读接口**：`router` 全局依赖 `_pallas_token_dep`（有效 token 或会话）
- **写接口**（PUT/POST 改配置、备份、申请处理等）：额外 `_check_pallas_write_token`（写 token 可与读 token 相同，由 `pb_webui` 配置决定）

登录页：`GET /pallas/login` 出 SPA；会话由 `POST /pallas/api/auth/login` 写入 Cookie。

## 文档分域

| 文档 | 对应 WebUI 页面 / 能力 |
| --- | --- |
| [认证与健康检查](01-auth-health.md) | 登录、health、system、bots |
| [插件与插件配置](02-plugins.md) | 插件列表、单插件 config、帮助可见性、全局禁用、舰队白名单 |
| [通用配置](03-common-config.md) | CommonConfig、cmd_perm、语料、网关探测、LLM runtime overview |
| [仪表盘与统计](04-stats-dashboard.md) | 消息统计、社区、语料热度、入站调度与旧版兼容观测 |
| [好友群与申请](05-social.md) | 好友/群列表、入群/好友申请 |
| [数据库](06-database.md) | 概览、备份、表行编辑 |
| [实例与账号配置](07-instances-configs.md) | instances、bot/group/user config |
| [更新与 AI 扩展](08-update-ai.md) | WebUI/Bot 更新、媒体 / RWKV AI 扩展、NCM |
| [Agent Platform](09-agent-platform.md) | 人物事实、同意、任务、工具目录 |
| [互通组](10-sharing-groups.md) | 按能力划分的跨群共享组管理与范围解析 |
| [黑话词条](11-jargon.md) | 群内黑话词条学习结果、释义与审核管理 |
| [媒体任务](12-media-tasks.md) | 唱歌、牛牛说、点歌、播放与画画异步任务观测 |

## 写操作与热重载

| API 域 | 落盘 | 运行时生效 |
| --- | --- | --- |
| `PUT /plugins/{name}/config` | `webui.json` `env` | `install_hot_reload_config` 插件立即 reload |
| `PUT /common-config/{section_id}` | `webui.json` | 段内字段按段逻辑 reload（cmd_perm、scrub 等） |
| `PUT /bot-configs/{account}` 等 | 数据库 | 按各 repository 约定 |
| 备份/更新 | 磁盘 / git | 可能需重启或异步任务 |

插件作者接入新配置项：见 [WebUI 插件配置](../README.md) 与 [插件 Skill · WebUI 配置](../../../skills/pallas-plugin-development/references/04-webui-config.md)。

## 扩展新 API

1. 在对应域模块新增 `register_*_router`（或在 `extended_api.register_extended_api` 中挂载），`include_in_schema=True` 便于 OpenAPI
2. 写操作使用 `_check_pallas_write_token`
3. 在本目录补充对应域文档或新增分域文件
4. 更新 OpenAPI 与 WebUI 类型（见下），再在 `consoleApi.ts` 增加请求函数

```bash
# Bot：导出 openspec（同级 WebUI 可一并 gen）
bash tools/run_console_openapi.sh sync

# 或仅 WebUI（同级需有 Pallas-Bot）
cd ../Pallas-Bot-WebUI
npm run sync:console-openapi-types
```

改 `packages/pb_webui/` 时 Bot pre-commit 会跑同步；合并建议先合 Bot（含 openspec）再合 WebUI。细则见 [webui.md](../../../developer/webui.md#openapi-契约)。

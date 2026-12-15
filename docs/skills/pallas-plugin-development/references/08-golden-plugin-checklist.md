# 八、完整插件 checklist（提交前）

新建或较大改动插件时，逐项勾选。骨架细则：[Golden Plugin](../../../developer/plugin-development/golden-plugin.md)。

## Core 插件（`CORE_PLUGIN_NAMES`）

- [ ] `__init__.py` 薄（目标 ≤120 行）；`startup.py` 承载启动/HTTP 注册
- [ ] 命令型：`plugin_sdk` / `pallas.api.commands` + `handlers.py`；`command_permissions` / `command_limits` / `menu_data` 齐全
- [ ] 维护者向：`help_audience: maintainer`；无群命令时用 `menu_data` 指向 WebUI 路径
- [ ] 配置：插件页 `install_hot_reload_config`；或 **通用配置**段（`env_sections.py`）+ `pallas/product/`（维护者向横切项；`pb_stats` 用插件页，勿再塞回通用配置）
- [ ] 改名保留别名：`plugin_package_aliases.py`、`plugin_legacy_names.py`
- [ ] 启动钩子与 HTTP 路由只注册一次；不要依赖已退役的 hub / worker 角色守卫

参照：`pb_core`（命令）、`pb_stats`（维护者向 + 通用段）。

## Bundled play（`BUNDLED_PLAY_PLUGIN_NAMES`）

- [ ] 仍放 `packages/<name>/`，默认加载；identity/catalog kind 为 **`bundled`**，**不要**加入 `CORE_PLUGIN_NAMES`
- [ ] 结构与命令型 checklist 同 core 插件；导入优先 `pallas.api.*`
- [ ] 示例：`drink`、`greeting`、`roulette`、`take_name`

## 结构与代码

- [ ] `extra.help_tag` 已声明（帮助图分组：`core|chat|ai|fun|tool|admin|other`；见 `packages/help/help_tags.py`）；运维覆盖走 help 插件配置 `help_tag_overrides`
- [ ] `__init__.py` 轻量；业务已拆到语义化模块
- [ ] `config.py` 存在；WebUI 可调项已接 `install_hot_reload_config`（或通用配置段 + `pallas/product/`）
- [ ] 改 help/ingress 声明且不想重启：已设 `reload_policy: metadata`
- [ ] 结构化状态：`extra["plugin_storage"]` + `GroupPluginStorage`（或 deploy 级声明）；大文件才用 `plugin_data_dir` / `resource_dir`
- [ ] 导入来自 `pallas.api.*`（社区插件）或 `pallas.api.*` + `pallas.product.*`（内置插件）
- [ ] `uv run ruff check pallas/ packages/`（或 `local/plugins/`）与 `format --check` 通过

## Matcher 与权限

- [ ] 命令型用 `on_command`；被动型 `on_message` 有合理 priority/block/rule
- [ ] 每个鉴权命令有 `command_permissions` + matcher permission
- [ ] `menu_data` 与命令 ID 一致
- [ ] `usage` / `trigger_condition` 无写死权限文案

## 横切能力

- [ ] 权限/冷却/存储/热载声明已按 [横切能力全景](../../../developer/architecture/cross-cutting-concerns.md) 对齐
- [ ] 读用户原文学习/生成类已评估 message_scrub
- [ ] 高频路径无同步阻塞；日志用 `{}` / f-string
- [ ] 普通 LLM 聊天相关：走 Bot Provider（`bot_kernel`）；**勿**假设依赖 Pallas-Bot-AI / `ai_service` / `features/llm`

## 测试与文档

- [ ] `tests/plugins/<name>/` 有最小测试
- [ ] `docs/plugins/<name>/README.md` + 索引更新

## 站点插件（local）

- [ ] 放在 `local/plugins/<name>/`
- [ ] `pallas.toml` 已配 `extra_plugin_dirs`
- [ ] 与主仓同名时确认覆盖意图

## 可选增强

- [ ] 需 CD 时已用 `pallas.api.limits`（或 `GroupConfig` / `BotConfig`），key 与 `command_id` 一致
- [ ] 多 Bot / 跨部署协作已读[多 Bot 协同面](../../../developer/architecture/multi-bot-collaboration.md)与 [Platform API](../../../developer/reference/platform-api.md)

# Platform API

`pallas.api.platform`：官方插件与内置插件的平台协作钩子。稳定面高于随意 `pallas.core.*` import，次于面向社区的 `pallas.api.*` 其它子包。

模块文档串：`pallas/api/platform/__init__.py`。

## 依赖分层

| 层 | 对象 | 社区插件 |
| --- | --- | --- |
| L1 | `pallas.api.commands` / `config` / `perm` / … | MUST |
| L2 | `pallas.api.platform` | 默认禁止；仅当确需多 Bot 舰队 / 联邦 / callback |
| L3 | `pallas.core.*` / `console.*` / 深层 `product.*` | 禁止 |

社区插件若大量依赖 L2，通常边界过深，应提缺口升级为 L1 或改设计。

## 导出分组（现行 `__all__`）

| 分组 | 代表符号 |
| --- | --- |
| AI callback | `register_media_task_hooks`、`DRAW_IMAGE_TASK_TYPE` |
| 旧进程角色兼容 API | `bot_role`、`is_sharded_hub`、`is_sharded_worker`、`is_sharding_active` |
| 发送不可用 | `is_bot_send_unavailable`、`log_bot_send_unavailable` |
| Ingress | `text_matches_plugin_fanout`、`dream_session_ingress_passes` |
| 多 Bot / claim | `try_claim_group_message_once`、`begin_group_exclusive_activity`、`claim_group_handler` |
| 舰队 | `get_fleet_bot_ids`、`connected_bot_ids`、`list_local_fleet_bots_in_group` |
| 在线态兼容 / 多 Bot 代发 | `get_cluster_online_bot_ids`、`send_group_message_as_bot`、`send_group_forward_message_as_bot`、`invoke_bot_action` |
| LLM（平台协作） | `get_llm_config`、`llm_server_base_url`、`llm_command_tool_row`、`register_llm_tool` |

完整列表以模块 `__all__` 为准；新增导出需同步本表。

旧进程角色与集群在线态符号仅为兼容 API：统一运行时始终报告 `unified`，`get_cluster_online_bot_ids()` 不提供旧 worker 集群名册。新代码应按当前 Bot 连接与多机联邦名册判断，不要据此实现 hub / worker 分支。

## 准入（进入本页的平台边界）

- 被多个模块长期依赖
- 预期跨小版本保留
- 可用语义描述，不暴露当前文件布局
- 调用方无需理解大量内部实现

## 禁止场景

- 普通命令型插件仅为少写包装而跳过 L1
- 把 Platform 当随意内部捷径

`register_llm_tool` 仅用于社区插件提供本地、只读、参数化查询工具；工具定义会在 LLM
工具注册刷新时重新装载。需要发送群命令的能力仍使用 `llm_command_tool_row`。

## 相关链接

- [Internal API](internal-api.md)
- [pallas.api Cookbook](/developer/plugin-development/pallas-api-cookbook)
- [多 Bot 协同面](/developer/architecture/multi-bot-collaboration)
- [包布局](/developer/reference/repo-layout)

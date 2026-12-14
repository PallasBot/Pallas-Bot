# Author

按作者身份选择 Developer 文档阅读顺序。总入口见 [Developer](/developer/index)。

## 路径

| 身份 | 顺序 |
| --- | --- |
| 主仓 / 平台 | [架构总览](/developer/architecture/overview) → [Bot 内置 Agent 生命周期](/developer/architecture/agent-lifecycle) → [多 Bot 协同](/developer/architecture/multi-bot-collaboration) → [治理](/developer/architecture/plugin-governance) → [仓库布局](/developer/reference/repo-layout) |
| 官方插件 | [Core vs 扩展](/developer/architecture/core-vs-extensions) → [Golden](/developer/plugin-development/golden-plugin) → [元数据](/developer/plugin-development/metadata) → [发布](/developer/plugin-development/publishing) |
| 社区插件 | [首插件](/developer/plugin-development/first-plugin) → [配置](/developer/plugin-development/config-and-webui) → [Cookbook](/developer/plugin-development/pallas-api-cookbook) → [Internal 边界](/developer/reference/internal-api) |

## 边界速查

| 主题 | 约定 |
| --- | --- |
| 能力分层 | core / official / community |
| 公开 API | 社区仅 `pallas.api.*` |
| WebUI | 源码在 `Pallas-Bot-WebUI`；默认运行产物为 `data/pb_webui/public-react/` |
| AI | 普通聊天用 Bot Provider；`Pallas-Bot-AI` 仅媒体 / RWKV |
| 多 Bot | presence 与本地账号协同见[多 Bot 协同](/developer/architecture/multi-bot-collaboration) |

## 后续阅读

- [Developer](/developer/index)
- [运维入口](/maintainer/quickstart)

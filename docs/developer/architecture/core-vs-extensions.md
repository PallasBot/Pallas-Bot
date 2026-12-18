# Core 与扩展

本页帮助判断新能力应放进 core、官方插件还是社区插件。不以「写起来方便」决定归属。

若目标是站点私有或社区插件，可先跳过判定表，直接从 [写第一个插件](/developer/plugin-development/first-plugin) 开始；只有要改主仓边界或发官方包时，再按本页执行。

## 四层（含 bundled play）

| 层 | MUST 放入 | MUST NOT |
| --- | --- | --- |
| Core | 全部署形态依赖的运行时；cmd_perm / help / 热载；产品底盘（语料、ingress、多 Bot 协同等） | 独立玩法、可按需安装的媒体能力、强垂直外部集成 |
| Bundled play | 主仓 `packages/` 默认随发行版加载的轻量玩法（`BUNDLED_PLAY_PLUGIN_NAMES`：drink、greeting、roulette、take_name）；identity/catalog kind 为 **`bundled`**，**不是** core | 平台共性（应回 core）；与 official extra 混称 |
| Official Extension | 官方公开目录中的可独立安装扩展（`OFFICIAL_EXTENSION_REPOS`） | 平台共性（应回 core） |
| Community Extension | 第三方、站点定制、实验功能 | 伪装成平台默认能力 |

## Core 准入（满足任一条 → 优先 core）

1. 无此能力，平台无法正常启动或治理
2. 所有站点默认应具备
3. 被大量插件复用，且不适合作为可选依赖
4. 直接定义产品底盘语义

示例：插件加载与治理、WebUI 后端、命令权限与 cooldown、多 Bot 协同 / ingress、核心 help、`pb_core` / `pb_webui` / `pb_stats` / `llm_chat` 类能力（见 `CORE_PLUGIN_NAMES`）。

**Bundled play** 示例：`drink`、`greeting`、`roulette`、`take_name`——仍默认加载，但不计入 core 矩阵。

## Official Extension 准入

满足多数条目 → 官方插件，不进 core：

- 独立玩法或外部服务集成
- 可按需安装 / 升级
- 需要独立 semver、README、PyPI

示例包：`duel`、`who_is_spy`、`maa`、`draw`、`dream`、`ai_media`。

`EXTRA_PLUGIN_PACKAGES` 是运行时模块到发行包的映射，不等同于公开分发目录；官方商店与安装白名单以 `OFFICIAL_EXTENSION_REPOS` 为准。`pallas-plugin-protocol` 仍保留运行时映射，以兼容已安装本地模块，但不再进入公开目录；保留映射不代表获得上游额外授权。

官方插件在 `pyproject.toml` 的 `[project]` 中用 `keywords = ["min_pallas_version=4.5.0"]` 声明该发行版本支持的最低本体版本。WebUI 和 `pallas ext` 安装、更新前读取 PyPI `info.keywords`，按 PEP 440 比较版本，只安装已检查的 `包名==版本`。历史版本缺少声明时提示并继续；本体过旧、版本无效或无法获取元数据时停止。手动安装不经过此检查。

控制台版本管理以 `pallas/console/webui/plugin_version_control.py` 汇聚版本目录：官方插件读取 PyPI 发行版本与逐版本最低本体声明，社区插件读取 GitHub Release 标签及对应 `pyproject.toml`；默认安装、更新、批量更新与自动更新选择当前 Bot 的最新兼容版本，兼容性未知的历史版本保留提示，明确不兼容的版本需手动确认。用户可通过 `/plugins/versions`、`/plugins/versions/changelog` 和 `/plugins/versions/lock` 查看版本、日志与锁定状态，版本锁定落盘到 `data/pb_webui/plugin_version_preferences.json`。社区插件切换或更新由 `plugin_version_backup.py` 在 `data/pb_webui/plugin_backups/` 创建目录备份，成功后保留最近 5 份，失败时自动恢复，并可通过备份接口手动恢复；官方插件不备份插件数据。自动更新策略由 `pallas_plugins_auto_update_policy`（`compatible` / `patch` / `notify`）、`pallas_plugins_auto_update_skip_locked` 与 `pallas_plugins_auto_update_backup` 控制：`patch` 在已安装版本的同一 `major.minor` 内选择最高兼容补丁版本，出现更高主次版本后仍可接收同线补丁。Bot 与 WebUI 仍分别通过 Git 历史与兼容发布清单选择历史正式版本，WebUI 拒绝不兼容的 Release。

## Community 准入

- 维护者不在主仓核心团队
- 与特定站点 / 群体 / 外部系统强耦合
- 尚未决定是否进入官方生态

## 判定表

| 问题 | Yes → | No → |
| --- | --- | --- |
| 没有它平台能否成立？ | Core | 继续 |
| 是否所有站点默认拥有？ | Core | Extension |
| 是否显著增加 core 发布 / 测试负担？ | Extension | 继续 |
| 是否适合独立安装与文档？ | Extension | 再评估 |

## 禁止回退

| 回退 | 后果 |
| --- | --- |
| 大一统 core | 破坏分层边界，发布与测试不可控 |
| 插件自造权限 / 冷却 / 配置页 / 热载 / 帮助 | 治理与 WebUI 分叉 |

平台共性统一走 core 提供的入口；玩法走扩展仓。

## 与治理的关系

| 层 | 结构约束 | 分发 |
| --- | --- | --- |
| Core | Golden Plugin + 强元数据 | 随主仓 |
| Bundled play | 与 core 同目录约定；catalog kind `bundled` | 随主仓 `packages/` |
| Official | 公开目录内的元数据 + `activation_policy` + PyPI | 独立仓 |
| Community | 公开 `pallas.api.*` + README / 索引 | Git / 本地 / 商店 |

顺序：归属层 → 目录与发布路径 → 代码。

## 后续阅读

- [架构总览](overview.md)
- [Golden Plugin](/developer/plugin-development/golden-plugin)
- [发布](/developer/plugin-development/publishing)
- [插件治理](plugin-governance.md)（声明与生效面）

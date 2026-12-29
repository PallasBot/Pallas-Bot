# 插件治理

本页总览插件在声明、配置、生效与可见性上的稳定约定。写第一个插件时不必先读全文；需要声明 `reload_policy`、装包生效或帮助可见性时再回来。

入口分散在 metadata、WebUI API 与 CLI；细节分别见文末链接。

## 治理面

| 面 | 载体 | 作用 |
| --- | --- | --- |
| `reload_policy` | `PluginMetadata.extra` | 配置 / 元数据变更的热载粒度 |
| `activation_policy` | 扩展矩阵 / 社区注册 | 安装·升级·卸载后的生效动作 |
| `command_permissions` | `extra` + WebUI 覆盖 | 命令默认等级与运行时覆盖 |
| `command_limits` | `extra` | 冷却声明 |
| 帮助可见性 | `usage` / `menu_data` / `help_audience` | 帮助图与控制台展示 |
| 安装 / 禁用 / 更新 | console / CLI | 包生命周期 |

社区插件索引若声明 `min_pallas_version`，共享 Git 安装与更新入口（含自动更新）会在 clone / fetch 前拦截不满足版本的请求；显式仓库地址或 ref 不绕过该门槛。当前版本或非空下限无法解析时拒绝；索引未声明、未找到插件或加载失败时继续操作，但结果会标注兼容性未验证。

社区商店的 `index_version` 默认来自索引条目；仅使用默认官方索引、来源标记匹配且版本快照通过 schema v2 校验时，Bot 才按插件 ID 与规范化 GitHub 仓库身份匹配，且快照版本不低于有效索引版本时，用快照 `version` 覆盖展示值。索引工作流动态发现符合条件的 annotated `vX.Y.Z` tag（允许未签名），并静态核对对应 commit 的版本声明与 CHANGELOG。v2 不含签名状态，Bot 不据此推断 tag 是否签名，也不独立验证安装目录或安装 tag。私有索引、无来源标记的旧缓存或无匹配记录不会融合该版本；刷新失败时沿用此前同来源的有效快照，无有效缓存时回退索引条目版本。快照版本仅用于展示，不改变安装仓库或 `ref`，也不保证已安装代码就是该 tag。`installed_version` 仍只从本地插件根目录读取，优先 `[project].version`，再回退到 `PluginMetadata.extra['version']` 字面量；更新快照中的 `installed_ref` / `latest_ref` 仍表示 Git commit。

Git 安装器和[社区作者工具](/guide/community-plugin-author)共享插件包定位逻辑，识别仓库根、单层子包和 `src/<包名>/`。安装时子包提升到插件目录，更新时重新定位。作者工具按显式清单生成权限、帮助和路由元数据，不注册 matcher、不代替运行时鉴权；本地追加索引前执行 L1 和索引校验。常规收录由作者提交索引仓 Issue 申请，维护者审核后生成候选索引 PR 并复核合并，不要求作者自行修改 `index.json`。

已收录插件更新版本由官方版本快照负责展示，不再需要通过自动工作流创建索引 PR；旧的自动索引 PR 流程已停用。快照不可用时仍可手工向索引仓提 PR 更新回退版本，索引 `ref` 仍为 `main`，不会固定到发布 tag。

## 发现、依赖与帮助

启动器优先扫描站点的 `local/plugins` 和自定义目录，再加载内置包、`[tool.nonebot].plugin_dirs`、显式模块、官方扩展与自动发现的 `nonebot_plugin_*`。目录扫描跳过以点或下划线开头的包，加载前按规范插件 ID 检查禁用名单。同名插件首次成功加载后占用该 ID。目录插件导入失败时也检查其 `[project].dependencies`，缺失或版本不符会给出诊断，不自动安装。

控制台保留未加载及全局禁用的已发现插件，禁用项不计为应加载。来源和用途分别判定，`PluginMetadata.type="library"` 标为依赖并从普通帮助总览排除，`application` 按应用处理。未声明类型时仅对已知基础依赖按名称兜底。超管仍可查看未被隐藏的依赖。未加载的顶层模块通过静态解析读取元数据。

## LLM 出口总闸

`llm_chat` 是 LLM 能力的载体插件。除消息入口的 matcher 门禁外，LLM 底层出口还有一层统一闸，避免后台循环、work/embed 辅进程绕过插件禁用：

| 层 | 位置 | 作用 |
| --- | --- | --- |
| 配置总闸 | `LLM_CHAT_ENABLED` → `LlmConfig.llm_chat_enabled` | 用户可关的「智能对话」总开关 |
| 插件全局禁用 | `packages/help/global_disable`（`llm_chat` / `ollama` 别名） | 全实例禁用；启动时跳过插件加载 |
| 出口兜底 | `pallas.product.llm.availability.llm_calls_enabled` | `complete_chat_message` / `fetch_embeddings_sync` 在无消息上下文处统一拦截 |
| 运行时按牛/按群 | `llm_plugin_disabled_for_scope` | 供 work aux / 后台任务按作用域自查 |

规则：任一为「关」即不发请求。运行中热改全局禁用名单或按群/按牛禁用后，已注册的后台循环也会在下一轮自查时停，无需重启。

## 稳定约定

| 约定 | 说明 |
| --- | --- |
| `command_permissions` + `command_limits` | 命令治理基础；命令 ID 必须稳定 |
| `reload_policy` ≠ `activation_policy` | 见 [Reload 与 Activation](/developer/plugin-development/reload-and-activation) |
| 无完整 metadata | 难以进入帮助与治理页 |

## 分层差异

| 层 | 默认假设 |
| --- | --- |
| Core | 强 Golden 结构；随主仓版本 |
| Official | 声明 `activation_policy`；PyPI 发版 |
| Community | 公开 API；索引 / Git / 本地接入 |

## 平台入口

| 能力 | 位置 |
| --- | --- |
| reload 执行 | `pallas.core.plugin_reload` |
| 官方插件 activation 表 | `pallas.core.platform.bot_runtime.plugin_matrix.OFFICIAL_EXTENSION_ACTIVATION_POLICY` |
| WebUI 插件治理 API | `packages/pb_webui` / `pallas.console.webui` |
| 元数据声明写法 | [元数据](/developer/plugin-development/metadata) |

## 演进中

- 单插件治理页展示细节
- 社区插件画像分层
- 更细的装包后自动生效策略

## 热重载与装包

配置 / 元数据 / 代码三级，以及 `reload_policy` 与 `activation_policy` 对照，见 [Reload 与 Activation](/developer/plugin-development/reload-and-activation)。

运维检查清单：[热重载前检查](/maintainer/operate/hot-reload-pre-reload-checklist)。

## 后续阅读

- [Core 与扩展](core-vs-extensions.md)
- [元数据](/developer/plugin-development/metadata)
- [Reload 与 Activation](/developer/plugin-development/reload-and-activation)
- [Golden Plugin](/developer/plugin-development/golden-plugin)
- [cmd_perm](/common/cmd_perm)

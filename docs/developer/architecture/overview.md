# 架构总览

这页帮助刚接触 Pallas-Bot 的开发者判断代码和能力应放在哪里，并找到下一步该读的架构文档。先理解主仓、WebUI、AI 与扩展的边界；只有要改对应领域时，再深入多 Bot 协同、配置或 LLM Agent。

Pallas-Bot 的可执行边界是：主仓承载运行时与产品语义；WebUI、AI、官方插件为独立协作仓；玩法能力不默认回流进 core。

## 先从这里开始

如果你的目标是：

- 写一个站点私有或社区插件，先读 [写第一个插件](/developer/plugin-development/first-plugin)，并只使用 `pallas.api.*`。
- 判断新能力是否应进入主仓，先看下面的「归属判定」，再读 [Core 与扩展](core-vs-extensions.md)。
- 修改控制台界面，到 `Pallas-Bot-WebUI` 修改前端源码；`data/pb_webui/public-react/` 是构建后的运行目录。
- 首页请求 `/pallas/api/home/overview?compact=true`，只取账号展示字段、插件加载状态和运行计数；社区统计和选中账号的异常明细独立读取。摘要与完整响应分开缓存，摘要不可填充实例、插件目录或运行明细缓存。`fresh=true` 跳过首页过期快照，仍复用有效的子项缓存。默认请求保持完整响应。
- 控制台读缓存按数据源限频记录耗时超过 300 ms 的加载。消息调度配置在 250 ms 内复用磁盘版本检查结果，显式清空缓存后下次读取立即重建。
- 接入普通 LLM 聊天，使用 Bot Provider；Pallas-Bot-AI 只在媒体 runtime、队列、健康、callback 或遗留 RWKV `/api/chat` 等场景需要。

统一消息入口、多 Bot 协同、配置存储、后台 work aux、插件治理、Agent 生命周期与输出路径都属于后续专题：当当前工作涉及这些能力时，从文末「按需深入」进入即可。

## 拓扑

Linux 上使用 glibc 时，Bot 主进程在加载插件前通过 `mallopt` 将内存分配区上限设为 4，
减少多线程任务结束后滞留的空闲内存。前台和后台共用该入口，不调整 embed、work 辅进程。
如需覆盖，请在启动 Python 前设置 `MALLOC_ARENA_MAX` 或 `GLIBC_TUNABLES` 中的 `glibc.malloc.arena_max`；
设为 `0` 可沿用 glibc 的自动选择。已创建的分配区不会被回收。

![Pallas-Bot 系统拓扑：协议端、Core、WebUI、LLM Provider、扩展与可选 AI Runtime 的协作边界](/assets/architecture-system-topology.svg)

## 层职责

| 层 | 职责 | 代码锚点 |
| --- | --- | --- |
| Core | 运行时、ingress、插件加载、cmd_perm / cooldown / help、WebUI 后端、多 Bot 协同、语料与产品记忆边界；含 LLM Agent、Provider 调用与工具循环 | `pallas/`、`packages/` |
| WebUI | 前端页面与交互；构建后同步到主仓运行目录 | 仓 `Pallas-Bot-WebUI` → `data/pb_webui/public-react/`（默认 React） |
| AI | 可选媒体 runtime、队列、健康、callback，以及遗留 RWKV `/api/chat` | 仓 `Pallas-Bot-AI` |
| Official Extensions | 官方维护、可独立安装的玩法与外部能力 | 兄弟仓 / PyPI |
| Community Extensions | 第三方与站点私有能力 | Git / 本地 / 索引 |

## 归属判定

| 条件 | 归属 |
| --- | --- |
| 全站点共用的平台基础设施或产品底盘 | Core |
| 可独立发版、按需安装的玩法 / 外部集成 | Official Extension |
| 第三方、实验、站点私有 | Community / `local/plugins/` |

细则：[Core 与扩展](core-vs-extensions.md)。

## 主仓路径

方舟结构化查询、PRTS 资料检索与对外只读服务的共用边界，见 [方舟查询与 HTTP MCP](arknights-mcp.md)。

| 路径 | 作用 |
| --- | --- |
| `pallas/` | 内核、平台、产品、console |
| `packages/` | 内置插件：core（`CORE_PLUGIN_NAMES`）、bundled play（`BUNDLED_PLAY_PLUGIN_NAMES`）、以及 `EXTRA_PLUGIN_PACKAGES` 对应的 extra 运行时映射；公开分发范围见 `OFFICIAL_EXTENSION_REPOS` |
| `tests/` | 内核 / 平台 / 插件回归 |
| `docs/` | maintainer + developer 主线 |
| `local/plugins/` | 站点私有插件（不入库） |
| `data/` | 运行时数据（不入库） |

## 版本与发布

Bot 和 AI 构建时从 Git 标签推导 Python 包版本，容器构建由工作流传入同一版本。WebUI 将标签和提交写入 `console-version.json`。发布命令在本地签名，Actions 校验签名、目标提交和开发主干 CI；发布页从标签注释读取公告，提交明细取自相邻正式标签。联合发布先让 Bot `main` 包含最低兼容提交，待 WebUI 产物就绪后再发布绑定该控制台版本的 Bot。

## 数据库备份

`pallas/core/foundation/db/backup.py` 与 `backup_jobs.py` 提供 MongoDB、PostgreSQL 逻辑备份和 SQLite 文件快照。任务先写入备份父目录内的隐藏暂存目录，通过产物检查与 SHA-256 清单后再原子发布；旧备份仍按可识别产物兼容读取。SQLite 可在线生成 WAL 一致快照，但恢复必须停机并发布到空目标；控制台在线恢复不支持 SQLite。下载 ZIP 使用父目录内独立临时目录并在响应结束或中断时清理。PostgreSQL custom/directory 的 `archive_read_check`（不带 `-d` 的 `pg_restore --file` 输出到 `os.devnull`）仅为离线归档读取/解压 smoke check，不保证可复原。

SQLite 可通过 `DB_BACKEND=sqlite` 启用为单机后端，Bot 与 work 进程各持有独立生命周期锁并共用同一文件；WebUI 可保存切换（重启后生效），不支持热切换。数据库生命周期清理（图片缓存、消息历史等）与周期语料清理支持 SQLite。备份使用 `sqlite3.Connection.backup` 生成含 WAL 已提交事务的一致快照；恢复仅支持停机后离线执行、恢复到空目标，必须同时取得两把锁，并在同目录临时文件完成 schema 校验后以不覆盖的硬链接原子发布。目标文件系统不支持硬链接时恢复失败且不改目标；初始化身份标记前中断留下的未标记库仍须人工检查处置。

## LLM Agent

通用 LLM 聊天完整运行在 `pallas/product/llm`。`packages/llm_chat`、接话等入口调用
`client.submit_chat_task`，由 `kernel_runner` 在 Bot 进程内执行 Provider 请求、工具循环与结果投递；
不经 Pallas-Bot-AI、`:9099` 或 HTTP callback。

工具循环会把模型返回的 tool call 逐轮执行，再把结果带回模型生成可见回复。涉及外部异步任务的工具只负责派发：
结果在完成后由对应任务通道补发，因此不会阻塞本轮聊天投递。

进程内投递实现在 `pallas/product/llm/delivery.py`；`pallas/core/platform/ai_callback/runner.py` 仅保留 HTTP callback 薄壳。控制台 LLM 运维与聊天路径分别经 `ops_api` / `runtime_api` 门面导入（见 `tools/check_llm_import_boundaries.py`）。

## 禁止假设

| 禁止 | 正确做法 |
| --- | --- |
| 把 `data/pb_webui/public-react/` 当前端源码 | 改 `Pallas-Bot-WebUI` 后同步产物 |
| 把 AI runtime 当产品语义层 | 牛格 / 语料 / 人格边界留在主仓 |
| 把 Pallas-Bot-AI 当普通聊天前提 | `@` 聊天配置 Bot Provider；AI 仅媒体 / RWKV |
| 新玩法默认进 core | 按 [Core vs 扩展](core-vs-extensions.md) 判定 |
| 社区插件 import `pallas.core.*` | 只用 `pallas.api.*`；core 插件优先 `pallas.api`（perm/commands/limits/storage/config） |

## 按需深入

| 主题 | 文档 |
| --- | --- |
| 统一消息入口与 direct / matcher | [message-runtime.md](message-runtime.md) |
| Core 与扩展判定 | [core-vs-extensions.md](core-vs-extensions.md) |
| 多 Bot 协同 | [多牛协同](multi-bot-collaboration.md) |
| 后台任务与 work aux | [单进程部署](../../maintainer/deploy/single-process.md) |
| 配置存储 | [config-storage.md](config-storage.md) |
| 插件治理 | [plugin-governance.md](plugin-governance.md) |
| 插件业务事件日志 | [plugin-event-logging.md](plugin-event-logging.md) |
| Bot 内置 Agent 生命周期 | [agent-lifecycle.md](agent-lifecycle.md) |
| 记忆系统：从群聊到回复 | [memory-system.md](memory-system.md) |
| LLM 上下文注入全景 | [llm-context-injection.md](llm-context-injection.md) |
| LLM 输出路径（@ / 接话 / 群回复画像） | [llm-output-path.md](llm-output-path.md) |
| 群洞察与回复习惯 | [group-insight-semantic-style.md](group-insight-semantic-style.md) |
| 插件骨架 | [Golden Plugin](/developer/plugin-development/golden-plugin) |

入门参考：

- [仓库布局](/developer/reference/repo-layout)
- [Platform API](/developer/reference/platform-api)
- [Reload 与 Activation](/developer/plugin-development/reload-and-activation)

### 受管源码部署更新

可选 Linux supervisor 运行于独立 Python，由持久化脚本管理 Bot 及辅助进程。
WebUI/CLI 使用同一 Git 目标选择；受管事务先在独立 worktree、永久候选 venv 准备依赖，
通过版本、发行包保留和启动检查后写入持久化 journal。supervisor 在 Bot/aux 停止且确认
没有外部变更后切换 Git、候选环境；确认健康端点的启动 commit 和实际 NoneBot 版本才
完成事务。未确认切换在下次 supervisor 启动时恢复原代码与环境；孤儿进程、Git 冲突或
未知部署方式拒绝自动操作。数据库及用户数据不在回退范围。旧源码部署和 Docker 路径不变。

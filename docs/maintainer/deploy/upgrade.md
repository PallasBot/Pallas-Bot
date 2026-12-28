# 升级

升级须对齐本体、官方插件、WebUI / AI Runtime / 协议端各层；任一层滞后可能导致服务可启动但行为异常。

## 升级前确认

- [ ] 升级范围：仅主仓，或含官方插件与前端资源
- [ ] 部署形态：统一运行时 / Docker
- [ ] 外部依赖：协议端、AI Runtime 是否接入
- [ ] 备份：按[更新前的业务库检查](../../guide/update.md#更新前确认备份覆盖业务库)核对应用、业务库及协议端，验证隔离恢复
- [ ] 旧版分片部署：升级前已按[手动迁移说明](single-process.md#从旧分片部署迁移-手动)停止旧进程、禁用自动拉起并完整备份配置、数据及协议端

上列未勾选完成前，不要直接上线升级。

## 推荐顺序

### CLI 一条流（源码部署）

在 Pallas-Bot 仓库根：

```bash
uv run pallas maintenance run \
  --update-bot \
  --update-webui \
  --dev
```

| 附加项 | 操作 |
| --- | --- |
| AI Runtime | Pallas-Bot-AI 仓 `git pull` 后执行 `uv run pallas ai setup` |
| 官方插件 | 一般随已装 pip 保留，升 V4 不必重装；对齐 PyPI 新版时在控制台 **插件商店** 点「更新」 |

分步等价：`pallas update bot` → `pallas update webui` → `pallas sync` → `pallas restart`。详见 [CLI 参考](/maintainer/reference/cli)。

### 分步清单

1. **备份运行数据** — 保存配置、应用数据、业务库和独立协议端的数据，记录备份时间和运行版本
2. **升级主仓** — 代码与 `uv sync`；补齐新配置项
3. **升级官方插件** — 控制台 **插件商店** 查看版本；无 UI 时用 `pallas ext install` 覆盖
4. **同步 WebUI** — 页面或 API 契约变更时须同步静态资源至 `data/pb_webui/public-react/`（默认 React）
5. **联调协议端与 AI** — 验证地址、回调、字段未因版本漂移

## 升级后验证

- [ ] Bot 正常启动
- [ ] WebUI 可打开且非旧静态资源
- [ ] `/pallas/api/health` 与基础状态接口正常
- [ ] 协议端在线，账号状态正确
- [ ] 官方插件列表、治理页、命令权限页正常
- [ ] AI Runtime（若接入）：最小任务走通

<details>
<summary>运维参考：备份文件校验覆盖什么？</summary>

备份先写入隐藏暂存目录，完成产物检查并生成 SHA-256 清单后才会出现在历史列表；下载 ZIP 的临时文件会在响应结束或中断时清理。清单校验用于发现产物损坏或改动，不等同于数据库复原测试。PostgreSQL custom/directory 使用不带 `-d` 的 `pg_restore --file`，将输出指向 `os.devnull` 做归档读取/解压 smoke check，清单标记为 `archive_read_check`；这不保证可成功复原或 SQL 语义正确。单独的 `pg_restore --list` 只读取 TOC；plain 格式仅检查 `pg_dump` 完成标记，没有等价的离线语义检查。

</details>

## 升级失败时回退

出现迁移失败、关键功能验收失败或数据不符时，停止升级并暂停写入，保留日志、故障现场和升级前备份。先在隔离环境启动匹配的旧版，用已验证备份检查数据和服务。若新版本已迁移库结构，不要让旧程序连接已迁移的生产库；切回匹配的配置、程序和数据库。确认切换会丢失多少升级后的写入，并保留待核对的写入记录后再恢复生产流量。

## 常见故障

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| 页面样式或字段像旧版 | WebUI 静态资源未同步 | 执行 `pallas update webui` 或维护流中的 WebUI 同步步骤 |
| 插件行为与帮助不一致 | 主仓与扩展版本不对齐 | 插件商店更新；核对治理与元数据能力 |

## 升级策略

- 一次升级一类环境；升级后立即做最小回归
- 区分「主仓升级」与「整套运行环境升级」
- 协议端、AI Runtime、WebUI、主仓分步执行，保留回退路径

## 站点定制：更新时不丢本地改动

| 内容 | 位置 | 更新主仓时 |
| --- | --- | --- |
| 监听、数据库、超管 | `config/pallas.toml` | 保留 |
| 插件 / 通用配置 | `data/pallas_config/webui.json` | 保留 |
| 运行数据、协议实例 | `data/` | 保留 |
| 站点自有插件 | `local/plugins/` + `extra_plugin_dirs` | 保留 |

避免直接改已跟踪源码；否则「应用 Bot 更新」需 stash / 手工合并。

### 站点自有插件

1. 代码置于 `local/plugins/<插件名>/`（NoneBot 插件结构）
2. `config/pallas.toml`：

```toml
[bootstrap]
extra_plugin_dirs = ["local/plugins"]
```

3. 重启 Bot
4. 与官方 / 内置插件同名时 **local 优先**

社区与官方插件商店：[社区插件商店](/guide/community-plugin-store) · [安装插件](/guide/install-plugins)

### 部署形态与更新方式

控制台「更新 → Bot 本体」检测 `deployment_mode`：

| 模式 | 含义 | 推荐更新 |
| --- | --- | --- |
| `docker` | 镜像部署 | 控制台应用正式 Release；持久更新用 `docker compose pull` + `up -d` |
| `release_tag` | HEAD 在 Release tag 且干净 | WebUI「应用 Bot 更新」或 `git checkout --detach vX.Y.Z` |
| `release_tag_dirty` | tag 上有本地改动 | 先迁定制到 `local/`；手动安全更新会暂存并尝试恢复本地改动 |
| `dev_clone` | 非精确 tag（如 `main`） | 跟随开发进度请选择分支模式；正式版安全更新切换到发布标签对应的独立提交，保留原分支 |

自动更新遇到未提交改动会跳过 Bot。手动安全更新若恢复失败，请先用 `git status` 检查冲突，再用 `git stash list --format="%H %s"` 核对错误中给出的 stash 提交 ID。部分改动可能已恢复，解决冲突前不要重复执行 `git stash pop` 或重启 Bot。

私聊和定时更新会等所有目标处理结束再统一安排重启。Bot 更新失败时，即使插件已更新也不会自动重启。若提示更新任务占用，请等待当前任务结束后重试，无需删除锁文件。

Docker 控制台更新写入当前容器文件层，`restart` 后保留、容器重建后恢复为镜像版本。WebUI 与插件更新仍可使用。Docker 可挂载 `./pallas-bot/local/plugins:/app/local/plugins`；镜像更新只替换代码，挂载的插件与 `data/`、`config/` 保留。

### 更新预检与恢复

Git 更新会检查目标 Python 版本和直接依赖，不会自动改写站点虚拟环境。若缺依赖，请在独立副本切到目标提交，用 `uv sync --locked --inexact`（按需补齐原有 extras）验证后再部署。切换后的启动检查失败时不要重启；先用 `git status` 检查本地改动并备份，确认目录干净后再用错误中给出的 `git switch --detach refs/pallas/updates/<id>` 返回原提交。恢复点只保存提交，无法恢复强制重置丢弃的未提交文件。

#### 源码依赖版本与手动升级

源码更新成功只代表代码目标已切换，不代表站点虚拟环境已升级。目标提交可声明 `[tool.pallas.update]` 下的 `recommended-nonebot`，它与最低兼容版本分别管理。旧版更新器仍可安装此过渡版本；更新结果会提供当前 NoneBot 安装版本、目标推荐版本和是否需要手动同步。回退到未声明推荐版本的旧提交不产生新版升级建议。

若提示 NoneBot 已安装 2.5.x、推荐 2.6.0：

1. 先停止 Bot 和守护进程（systemd 站点用 `sudo systemctl stop pallas-bot`），在隔离副本备份并保留站点 `.venv`、`uv.lock`、原有 extras 与插件列表；不要仅备份代码。
2. 在目标提交的独立环境核对解析计划：`uv sync --inexact --no-dev --upgrade-package nonebot2==2.6.0 --dry-run`。原站点使用 `--extra`（例如 `embedding-local`、`perf`）或 dev 依赖时，保持相同参数与原有包源。不使用无范围的 `--upgrade`。
3. 检查计划无插件兼容性冲突再去掉 `--dry-run`；`--inexact` 保留未列入项目依赖的插件包，但共享依赖仍可能变化，须核验锁文件、`uv pip check` 及代表性插件。项目声明的 Pillow/fastembed 临时覆盖仍需遵照 pyproject 的已知约束，不把其他冲突忽略。验证新环境能启动后再部署，失败保留原环境与恢复点。
4. 用原部署方式启动，检查 `/pallas/api/health` 的 NoneBot 版本、消息收发与插件状态。

目前不在运行中改写源码站点的 `.venv`，也不把已解决的 Docker 依赖隔离同步套用到源码部署。

后续自动化需先将守护程序移出可替换环境，在独立候选环境按目标依赖、原 extras 和插件版本准备并核验；依赖与插件安装使用同一互斥机制，停完 Bot 和辅进程后才能在恢复点保护下完成环境切换并验证新进程。手工启停、系统守护、Windows 文件占用和中止/回滚均需通过实测，才能启用无人值守同步。最低版本须在过渡更新器已下发、旧更新器不再因新下限阻塞更新之后另行提升；当前仅提供安全提示与手动操作，不是自动同步已实现。

Docker 先在临时卷解包并安装隔离依赖；需要足够的临时空间和可写的程序、Python site 目录。更新失败时查看错误中的恢复提示。容器强制终止、磁盘损坏或回滚未完成时，保留数据卷并用原镜像重建；不要把半更新的容器固化为新镜像。安装检查不执行数据库迁移，不负责回滚外部数据。

### Docker 外挂插件卷

[`docker-compose.yml`](https://github.com/PallasBot/Pallas-Bot/blob/main/docker-compose.yml) 可选挂载：

```yaml
- ./pallas-bot/local/plugins:/app/local/plugins
```

宿主机 `pallas-bot/config/pallas.toml` 中设置 `extra_plugin_dirs = ["local/plugins"]`。

### 生产门禁：重复命令 prefix

local 整包覆盖与官方插件并存时，可能重复注册同一命令。生产建议：

```toml
[env]
PALLAS_DUPLICATE_PREFIX_STRICT = "true"
```

检测到冲突时阻断启动。

## 相关文档

- [运维入口](/maintainer/quickstart)
- [配置参考](/maintainer/reference/config)
- [配置存储](/developer/architecture/config-storage)
- [WebUI](/maintainer/install/webui)
- [协议端](/maintainer/install/protocol)
- [LLM 与 AI 运维](/maintainer/operate/llm-and-ai)
- [3.0 迁移（归档）](/maintainer/reference/migration-archived)

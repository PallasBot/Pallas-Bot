# 配置从哪改

让牛牛先跑起来需要的设置不多：首次部署改 `config/pallas.toml`，之后开关插件、调权限和接模型，基本都在网页控制台完成。

::: tip
第一次部署，只要先把 `config/pallas.toml` 里的超管、监听地址和数据库填对。启动后，再登录控制台按需要调整。
:::

## 日常配置从控制台开始

登录控制台，按你想做的事找入口：

- **账号与插件**：在 **数据库实例** 配号主（见 [号主](bot-owner.md)）；在 **插件商店** 安装或更新官方插件；在对应插件页开关插件和调整冷却。
- **权限与 AI**：在 **命令权限** 调整可用范围；在 **AI 配置** 配 Provider、聊天和媒体能力。
- **语料与服务**：在 **通用配置** 配语料和外部服务地址。

只想让 `@牛牛` 聊天时，在 **AI 配置** 配好 Provider 即可；唱歌、TTS 和遗留 RWKV 需额外部署 AI Runtime，见 [LLM 对话、媒体与 AI Runtime](ai-runtime-choice.md)。

## 启动前设置：编辑 `pallas.toml`

端口、数据库和超管属于启动前设置，修改后需重启 Bot 生效。编辑 `config/pallas.toml`：

```toml
[bootstrap]
host = "0.0.0.0"
port = 8088
superusers = ["你的QQ号"]
db_backend = "postgresql"

[bootstrap.postgres]
host = "127.0.0.1"
port = 5432
user = "pallas"
password = "pallas"
db = "PallasBot"
```

从 `config/pallas.example.toml` 复制为 `config/pallas.toml` 再改。

使用仓库根目录 Docker Compose 部署时，数据库连接由 `pallas-bot/config/compose.env` 的 `PG_*` 注入，`pallas.toml` 无需重复写 `[bootstrap.postgres]`；[Docker 部署](/maintainer/deploy/docker)的初始化脚本会直接生成最小配置和随机数据库密码。

单机部署也可将 `[bootstrap] db_backend` 设为 `sqlite`；这会使用独立的 `data/pallas.sqlite3`，不会迁移已有 PostgreSQL 数据。SQLite 的备份、离线恢复与升级限制见[生产配置说明](/maintainer/reference/config-production)。

## 三处的职责

| 位置 | 什么时候改 | 典型内容 |
| --- | --- | --- |
| `config/pallas.toml` | 首次部署，或修改端口、数据库等进程级设置 | `superusers`、监听地址、数据库 |
| 网页控制台 | 日常管理 | 插件开关、命令权限、AI 配置、语料与服务地址 |
| `.env` | 维护旧部署或第三方 NoneBot 插件时 | 遗留兼容项；不再新增主能力键 |

控制台保存的内容会写入 `data/pallas_config/webui.json`。这是保存结果，不是日常编辑入口。

同名配置的覆盖顺序为：`pallas.toml` → `.env` → `webui.json`，后者优先。

```mermaid
flowchart LR
    Toml[config/pallas.toml] --> Env[.env 遗留项]
    Env --> Webui[webui.json<br/>控制台落盘]
    Webui --> Final[最终运行值]
    style Final stroke-width:2px
```

## 保存后如何确认

多数控制台配置会热重载：保存后，正在运行的 Bot 会重新读取配置，不需要中断服务。

| 需要重启 Bot | 通常保存后生效 |
| --- | --- |
| 端口、数据库连接 | 多数插件页配置（已接热重载） |
| 官方插件装 / 卸 / 升级 | 冷却、策略类开关 |

控制台显示“需重启”时再重启。保存后未生效，先检查是否有同名项被 `webui.json` 覆盖，再查看运行日志。

## 需要更多细节时

- [网页控制台](web-console.md)：控制台的登录、侧栏和保存方式。
- [号主](bot-owner.md)：`admins` 的作用和配置方法。
- [配置要点（生产）](/maintainer/reference/config-production)：部署检查清单与 `[bootstrap]` 细节。
- [配置参考](/maintainer/reference/config)：热生效边界与排障顺序。
- [配置存储](/developer/architecture/config-storage)：开发向合并与读取合同。

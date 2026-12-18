# 配置要点（生产）

本页列出生产环境最少要改的配置、配置合并顺序，以及需要备份的文件。首次部署先照这里把 `config/pallas.toml` 配好，其余插件开关和业务参数再到控制台按需调整。

相关：[配置存储](/developer/architecture/config-storage) · [标准生产部署](/maintainer/deploy/deployment) · [Docker](/maintainer/deploy/docker) · [FAQ](/FAQ)

## 最少能跑

复制 `config/pallas.example.toml` → `config/pallas.toml`，配置 **`superusers`** 与 **`[bootstrap.postgres]`** 即可启动；其余在 WebUI 按需配置。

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

启动后打开 `/pallas/`，使用日志里的控制台初始密钥登录。

## 配置合并顺序（优先级从低到高）

1. `config/pallas.toml` — 监听、超管、数据库
2. 遗留 `.env` / `.env.{ENVIRONMENT}`（若存在）
3. `data/pallas_config/webui.json` — WebUI 保存后覆盖同名键

生产建议：启动项、密钥、数据库写在 `pallas.toml`；插件开关与业务参数在控制台修改并落盘 `webui.json`。改了 `pallas.toml` 却不生效时，先查同名键是否已被 `webui.json` 覆盖。

---

## 首次部署检查清单

- [ ] 已复制 `config/pallas.example.toml` → `config/pallas.toml`
- [ ] `[bootstrap] superusers` 已填 QQ 号
- [ ] `db_backend` 与 `[bootstrap.mongo]` / `[bootstrap.postgres]` 与实际库一致
- [ ] `host` / `port` 与防火墙、反向代理一致（默认 `0.0.0.0:8088`）
- [ ] `data/` 目录可写
- [ ] 已记录控制台初始密钥（`data/pallas_console/`；遗忘见 [FAQ](/FAQ)）
- [ ] 未在生产环境开启 `pallas_webui_dev_mode`

---

## `[bootstrap]` 必改项

| 配置项 | 说明 | 生产注意 |
| --- | --- | --- |
| `superusers` | 超管 QQ 列表 | 至少一名可信管理员 |
| `host` / `port` | HTTP 监听 | 反代后仍常为 `0.0.0.0` + 应用端口 |
| `db_backend` | `postgresql`（V4 默认）、`mongodb`（3.x 升级）或显式单机 `sqlite` | 与部署方式一致；SQLite 限制见下 |
| `access_token` | HTTP API 鉴权 | 公网或不可信网络建议设置 |

### PostgreSQL（V4 默认）

```toml
[bootstrap]
db_backend = "postgresql"

[bootstrap.postgres]
host = "127.0.0.1"
port = 5432
user = "pallas"
password = "your_password"
db = "PallasBot"
# auto_create_db = true  # 可选：无库时自动 CREATE DATABASE（需 CREATEDB）
```

驱动随 `uv sync` 安装。Docker 内置 Postgres 时配置 `pallas-bot/config/compose.env` 的 `PG_*` 即可，Compose 会注入 Bot 与 work，无需在 `pallas.toml` 重复 `[bootstrap.postgres]`；**`PG_DB` 与数据卷初始化库名一致**。应用账号须能连目标库并建表，不必为超级用户。扩展见 [deploy/pg/README.md](https://github.com/PallasBot/Pallas-Bot/blob/main/deploy/pg/README.md)。

### MongoDB（3.x 升级沿用）

```toml
[bootstrap]
db_backend = "mongodb"

[bootstrap.mongo]
host = "127.0.0.1"
port = 27017
user = ""
password = ""
db = "PallasBot"
```

Docker Compose 升级栈中 Bot 容器内 host 为 **`mongodb`**（compose 注入），见 [Docker 部署](/maintainer/deploy/docker)。

### SQLite（显式单机选项）

仅用于单机部署。在 `config/pallas.toml` 的 `[bootstrap]` 中将 `db_backend` 设为 `sqlite`，或在 WebUI 数据库后端配置中选择 SQLite，然后重启 Bot：

```toml
[bootstrap]
db_backend = "sqlite"
```

若部署通过环境变量设置启动项，对应变量为 `DB_BACKEND=sqlite`。

Bot 与同机的 work 进程共用仓库根目录下的 `data/pallas.sqlite3`。SQLite 是独立的新库，不会导入或迁移已有 PostgreSQL 数据；WebUI 切换需重启 Bot 生效，不支持热切换或控制台在线恢复。图片缓存、消息历史、复读上下文、LLM 对话/记忆、后台任务等生命周期清理与周期语料清理均支持 SQLite。

使用当前配置备份到默认 `backups/` 目录：

```bash
uv run python tools/scripts/backup_database.py
```

离线恢复时，先停止 Bot 和 work 进程，并将 `data/pallas.sqlite3` 及其 `-wal`、`-shm` 伴随文件一起移到安全位置，使目标文件和 sidecar 均不存在。然后把 `<备份目录>` 替换为完整的 `backups/sqlite_<时间戳>` 目录执行：

```bash
uv run python -c 'from pallas.core.foundation.config.repo_settings import apply_repo_settings_to_environ; apply_repo_settings_to_environ(); from pallas.core.foundation.db.backup import run_database_restore; print(run_database_restore("<备份目录>").message)'
```

恢复只允许停机操作并发布到空目标，不会覆盖已有数据库。SQLite schema 不兼容时启动会拒绝，不会自动迁移；遇到“没有迁移”错误时不要手改 `user_version`，保留数据库与备份并使用兼容版本，等待对应迁移说明。Windows 尚未实机验证；恢复需要目标文件系统支持硬链接，不支持时会失败且不改目标。

启动无 `connection refused` / 认证失败、日志完成 `init_db`、控制台无持久 5xx 时，数据库配置可用。

---

## WebUI 与控制台

| 内容 | 存储位置 |
| --- | --- |
| 插件开关、业务配置 | `data/pallas_config/webui.json` |
| 控制台 / 协议端登录 | `data/pallas_console/auth_state.json` |
| 只读导出快照 | `config/pallas.webui.export.toml`（保存时自动生成） |
| 前端静态资源（默认） | `data/pb_webui/public-react/` |

浏览器修改插件项后，是否须重启因插件而异；关键项保存后观察日志或按插件文档操作。

---

## Redis 与后台任务（按需）

```toml
[env]
REDIS_URL = "redis://127.0.0.1:6379/0"
```

Bot 消息主路径与 `work aux` 默认使用 PostgreSQL / MongoDB outbox，**不要求 Redis**。跨部署联邦与 Pallas-Bot-AI 的 Celery 按需使用 Redis；共用同一服务时通过键前缀或逻辑 DB 隔离。

需要跨部署联邦时配置该项。`redis` 客户端已在主依赖，无需额外安装依赖。本机没有 Redis 时可执行：

```bash
uv run pallas redis start
```

命令优先复用可达服务；否则通过 Docker 创建仅绑定回环地址、带持久卷的 Redis，并把最终 `REDIS_URL` 写入 `data/pallas_config/webui.json`。无 Docker 时 Bot / work aux 仍可运行，但不能启用联邦协调或本机 AI 队列。

## `[community_stats]`（可选）

默认开启，一般无需整段配置。关闭：

```toml
[community_stats]
enabled = false
```

或 `PALLAS_COMMUNITY_STATS_ENABLED=false`。详见 [社区统计](/common/community_stats)。

## 从旧 `.env` 迁移

```bash
uv run python tools/migrate_env_to_pallas.py
```

迁移后 `.env` 可保留 nb/pip 插件专用项；与 `webui.json` 避免同名键重复。

## 生产备份

定期备份：

- `config/pallas.toml`
- `data/pallas_config/webui.json`
- `data/pallas_console/`
- 整个 `data/`（含协议端实例与运行时数据）

恢复时保持路径与挂载一致；Docker 见 [配置存储 · Docker 挂载](/developer/architecture/config-storage)。

---

## 相关文档

| 主题 | 文档 |
| --- | --- |
| 分步部署 | [标准生产部署](/maintainer/deploy/deployment) |
| Docker 卷 | [Docker 部署](/maintainer/deploy/docker) |
| 合并与热重载 | [配置存储](/developer/architecture/config-storage) |
| 站点插件 | [站点定制](/maintainer/deploy/upgrade) |
| 配置键索引 | [配置参考](/maintainer/reference/config) |

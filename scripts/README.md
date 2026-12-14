# 运维脚本索引

> **4.0 运维**：在 Bot 仓库根目录执行 **`uv run pallas`**（或 `./scripts/pallas`）。`run_unified_bot.sh` 为兼容入口，由 `pallas run|stop|restart` 内部调用。需先 `uv sync` 以注册 `pallas` 命令。

| 目录 | 用途 |
| --- | --- |
| `scripts/pallas` | **统一 CLI**（推荐：`doctor`、`sync`、`ext`、`update`、`run`、`maintenance`） |
| `scripts/run_unified_bot.sh` | 单进程启停（**兼容**；内部仍由 `pallas run unified` 调用） |
| `tools/scripts/` | 备份、watchdog、文档同步 |

## 单进程 unified

| 脚本 | 说明 |
| --- | --- |
| `run_unified_bot.sh` | `start` / `stop` / `restart` / `status` |
| `sync_unified_protocol_ports.py` | 对齐协议端 `ws_url` 到 unified 监听端口 |

## 插件资源

| 脚本 | 说明 |
| --- | --- |
| `sync_arknights_data.py` | 方舟数据同步（决斗六星表、头像、档案、敌人图鉴） |
| `fetch_arknights_duel_data.py` | 兼容入口 → `sync_arknights_data.py` |
| `cache_ark_lore_for_duel.py` | 兼容入口 → `sync_arknights_data.py --maintainer-lore` |
| `generate_pallas_help_style.py` | 帮助图样式生成 |

## tools/scripts

| 脚本 | 说明 |
| --- | --- |
| `sync_docs_to_web.py` | 主仓 `docs/` → Pallas-Bot-Docs |
| `backup_database.py` / `backup_pg.py` | 数据库备份 |
| `backup_pg.sh` | PostgreSQL 备份的 shell 入口 |

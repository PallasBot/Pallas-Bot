# 数据库

| 方法 | 路径 | 写 | 说明 |
| --- | --- | --- | --- |
| GET | `/db/overview` | | 表概览、行数、后端类型 |
| GET | `/db/storage` | | Bot 数据库总占用、各表/集合实际存储量（含索引）与采样时间 |
| GET | `/db/health` | | 健康状态、原因摘要、连接池摘要 |
| GET | `/db/tables` | | 表白名单元数据与是否可分页浏览 |
| GET | `/db/table-rows` | | 白名单表分页只读（`bot_config`/`group_config`/`user_config`/`blacklist`/`blacklist_audit`） |
| GET | `/db/migrate/mongo-to-pg/info` | | Mongo→PG 向导元数据（表清单、schema 步骤） |
| POST | `/db/migrate/mongo-to-pg` | 是 | 异步启动迁移（可 dry-run / 切后端 / 尝试热切换） |
| GET | `/db/migrate/mongo-to-pg/jobs/active` | | 进行中迁移任务 |
| GET | `/db/migrate/mongo-to-pg/jobs/{job_id}` | | 迁移任务状态与日志 |
| GET | `/db/backend` | | 数据库后端配置（密码掩码） |
| PUT | `/db/backend` | 是 | 保存后端配置到 webui.json（需重启） |
| POST | `/db/backend/probe` | 是 | 用草稿参数探测连通性 |
| GET | `/db/backup/info` | | 备份目录与策略信息 |
| POST | `/db/backup` | 是 | 发起备份任务 |
| GET | `/db/backup/jobs/active` | | 进行中任务 |
| GET | `/db/backup/jobs/{job_id}` | | 单任务状态 |
| GET | `/db/backup/runs` | | 历史备份记录 |
| GET | `/db/backup/runs/download` | | 打包并下载备份 ZIP |
| POST | `/db/backup/runs/delete` | 是 | 删除备份文件 |
| POST | `/db/mongodb/aggregate` | 是 | Mongo 聚合查询（遗留后端） |
| GET | `/db/table-row` | | 读 config 表行 |
| PUT | `/db/table-row` | 是 | 更新 bot/group/user config 行 |
| DELETE | `/db/table-row` | 是 | 删除行 |

`/db/table-rows` 的 `table` 参数支持 `bot_config` / `group_config` / `user_config` / `blacklist` / `blacklist_audit`；
`/db/table-row` 的写入参数仍仅支持前三种 config 表，黑名单审计只读。

`/db/storage` 为只读、独立缓存（60 秒）统计。PostgreSQL/MongoDB 合计仅包含 Bot 注册的表或集合及索引，不包含同库其他应用的数据；SQLite 总量为数据库主文件、WAL 与 SHM 文件大小之和，各表包含表及索引 B-tree 页，合计可能不等于文件大小。统计不含日志、备份、外部图片文件或 Redis。部分不可测对象返回 null，不以 0 冒充已测结果；采样时间与已测表合计可用于标识部分或缓存结果。

备份为异步 job；大表读取有超时（WebUI 使用 `DB_HEAVY_READ_TIMEOUT_MS`）。

备份先写入隐藏暂存目录，完成产物检查并生成 SHA-256 清单后才发布；下载 ZIP 在备份父目录的独立临时目录中生成并随响应清理。清单校验用于发现文件改动，不等同于数据库复原测试。PostgreSQL custom/directory 使用不带 `-d` 的 `pg_restore --file`，将输出指向 `os.devnull` 做归档读取/解压 smoke check，清单标记为 `archive_read_check`，不保证可成功复原或 SQL 语义正确；单独的 `pg_restore --list` 只读取 TOC。plain 格式只检查 `pg_dump` 完成标记，没有等价的离线语义检查。

## 前端对应

- `DatabasePage`、`DatabaseBackupsPage`：`fetchDbOverview`、`postDbBackup`、`fetchDbBackendConfig` 等

实现：`db_api.py` + `pallas/core/foundation/db/`；备份脚本见 `tools/scripts/`。

部署说明：[Docker 部署](/maintainer/deploy/docker) 卷挂载需包含 `data/`。

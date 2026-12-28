# 单进程部署

统一运行时由单个消息进程接入配置的多个 Bot 账号，并自动维护 **work aux**；本机 Embedding 也可另起 `bot_embed_aux`。适合本地开发、自用与生产部署。

## 特点

| 项 | 说明 |
| --- | --- |
| 架构 | 单 ingress 进程 + 一个数据库 outbox 消费者；本进程可接入多个 Bot 账号 |
| 依赖 | work aux 和本机 Embedding 均无需 Redis |
| 排障 | 主日志、`data/pallas_work/logs/work.log` 与可选 `data/pallas_embed/logs/` |

## 部署检查

- [ ] `config/pallas.toml` 已配置 `superusers` 与数据库段
- [ ] WebUI 可访问：`http://<主机>:8088/pallas/`
- [ ] 协议端 WebSocket 指向当前进程
- [ ] 所需官方插件已安装并重启生效

## 启动与验证

```bash
cd /path/to/Pallas-Bot
uv run pallas                 # 或 uv run pallas run unified
uv run pallas status
uv run pallas logs            # Bot + 可选 embed 辅进程
```

| 检查项 | 预期 |
| --- | --- |
| 进程日志 | 无数据库连接致命错误 |
| Health | `curl -s http://127.0.0.1:8088/pallas/api/health` 返回 JSON |
| 协议端 | 控制台显示账号在线 |
| 群内命令 | **牛牛帮助** 有响应 |
| 后台任务 | `status` 中 work 辅进程为运行中 |
| 本机 Embedding | `status` 中 embed 辅进程为运行中（需 `embedding-local` 组件和 `local` 配置） |

## 失败分支

| 现象 | 先查 |
| --- | --- |
| 启动即退出 | `pallas doctor`；数据库连通性与 `pallas.toml` |
| Health 拒绝连接 | `host`/`port`、防火墙、进程是否在跑 |
| QQ 在线无回复 | 协议端 `ws_url`、是否连到当前进程 |
| 插件无功能 | 是否重启；`local/plugins/` 同名覆盖 |

## 从旧分片部署迁移（手动）

升级不会自动停止旧 hub / worker、禁用自动拉起、迁移配置或改写协议端账号的 WebSocket 地址。不要在旧进程仍运行时升级或启动新版；本项目不提供自动迁移脚本。

### 升级前

1. **仍在旧版仓库和旧运行环境中**查看并停止分片进程：

   ```bash
   ./scripts/run_sharded_bot.sh status
   ./scripts/run_sharded_bot.sh stop
   ./scripts/run_sharded_bot.sh status
   ```

   确认旧 hub / worker 已全部退出。再按实际部署方式禁用会重新拉起它们的 systemd、Supervisor、容器重启策略、定时任务或自定义守护脚本；确认不会自动重启后再继续。具体服务名和操作取决于站点配置。

2. 在旧 Bot 与协议端按各自支持的方式停止或冻结写入，并制作**可恢复的完整备份**：
   - 整个仓库 `config/`、`data/`；若使用根目录 `.env` 或环境专属 `.env.*`，一并备份。
   - 协议端的完整配置与数据。检查 `data/pallas_protocol/accounts.json` 中各账号的 `account_data_dir`；其指向 `data/` 之外的目录也必须单独备份。
   - 数据库若不在上述目录中，另行制作数据库备份。

   备份完成后确认文件齐全、存储位置独立且具备恢复路径；不要只备份 `accounts.json` 或 registry。

3. 完成上述停服、禁用自动拉起和备份后，再按正常升级流程更新 Pallas-Bot。升级前不要删除旧配置、`data/` 或协议端实例。

### 升级后

1. 先核对新版实际生效的 Bot 监听主机与端口，以及 OneBot V11 反向 WebSocket 路径。检查 `config/pallas.toml`、`data/pallas_config/webui.json` 和仍在使用的 `.env` 覆盖项；配置优先级见[配置存储](../../developer/architecture/config-storage.md)。
2. 在协议端逐个检查账号的反向 WS 地址，手动改为新版统一 Bot 可达的监听地址，不再指向旧 worker 端口。默认路径为 `/onebot/v11/ws`；主机名、端口、`ws` / `wss` 与反向代理路径须按实际网络拓扑填写。
3. 按部署管理器的正常流程启动新版 Bot 和协议端账号。确认所有目标账号在控制台在线，并用测试消息验证收发与插件处理。

保留升级前备份，直到新版稳定运行且回退方案不再需要。升级与 WS 地址变更都是人工操作；请逐项核对，不要假定旧配置已自动转换。

## 相关文档

- [标准生产部署](/maintainer/deploy/deployment)
- [Docker 部署](/maintainer/deploy/docker)
- [排障](/maintainer/operate/troubleshooting)
- [运维入口](/maintainer/quickstart)

### Linux 受管源码更新（可选）

默认的 Git、Docker、Windows 和旧 daemon 更新方式不变；它们不会自动切换 Python 环境。
Linux 源码部署可改用独立 supervisor，实现隔离依赖准备、受控重启及代码/环境回退。
启用前须先升级到支持此协议的版本，再备份配置、数据库与 `data/`，停止 Bot、辅进程和旧
daemon，并禁用旧 systemd/Supervisor/定时任务的自动启动。不要同时保留另一套启动方式。

在仓库根目录（干净工作树、已有可用 `.venv`），使用不属于 Bot venv 的 Python 3.12：

```bash
mkdir -p data/pallas_source_update
cp pallas/console/cli/source_supervisor.py data/pallas_source_update/supervisor.py
/usr/bin/python3.12 data/pallas_source_update/supervisor.py run
```

独立脚本须保留在持久化目录，不能在 Bot 正运行时覆盖。若采用 systemd，只由其启动上述
supervisor，设置工作目录为 Bot 仓库根目录；旧服务停止后再启用。不能使用 `uv run` 启动受管
supervisor，否则会触碰原 venv。受管命令（另一个终端）：

```bash
/usr/bin/python3.12 data/pallas_source_update/supervisor.py status
/usr/bin/python3.12 data/pallas_source_update/supervisor.py cli update bot --restart
/usr/bin/python3.12 data/pallas_source_update/supervisor.py cli restart
/usr/bin/python3.12 data/pallas_source_update/supervisor.py cancel
```

正常使用 WebUI 的「安全更新并重启」即可；不选择重启时仅准备候选环境，稍后重启激活，
也可用上述 `cancel` 取消尚未安排重启的候选。Git 强制更新、工作树本地改动、直接链接/
editable 第三方发行包、未声明兼容协议或依赖解析/兼容检查失败均拒绝自动切换。
受管模式要求软件源可以重新提供已安装的软件包，保留原发行包（允许目标直接依赖必要变更），
可选 extras 和依赖组所安装的包也保留；遇到插件或附加包版本变化、删除、依赖冲突则停止。
目标涉及数据库/存储/ORM 模型或迁移文件时也停止自动切换，需人工核对兼容性。
在线备份、复原与迁移任务和受管切换互斥。
这不是对插件业务行为的完整测试。

候选环境位于 `data/pallas_source_update/environments/`，事务记录为同目录上级的
`state.json`；原环境不会重命名或修改。候选准备期间 Bot 继续使用原环境。成功确认新 Bot 的
启动提交与实际 NoneBot 版本后才结束事务；若候选启动失败，先确认整个运行时退出，再恢复原
Git 提交与环境并重新启动。管理员不得在候选等待期间另行使用 git、uv/pip 修改环境。
受管更新只回退代码和 Python 环境，不回退数据库迁移、配置或业务数据，升级前仍须备份。
若 supervisor 被强杀或机器断电，下次启动会先核对进程记录并恢复未确认的切换；
如果仍有孤儿进程、工作树冲突或外部改动，必须手动停止进程、检查日志和事务记录后再重试。
不要删除状态文件或旧环境来强行清除错误。

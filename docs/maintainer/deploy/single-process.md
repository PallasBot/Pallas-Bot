# 单进程部署

统一运行时由单个消息进程接入配置的多个 Bot 账号，并自动维护 **work aux**；本机 Embedding 也可另起 `bot_embed_aux`。适合本地开发、自用与生产部署。

## 特点

| 项 | 说明 |
| --- | --- |
| 架构 | 单 ingress 进程 + 一个数据库 outbox 消费者；本进程可接入多个 Bot 账号 |
| 依赖 | work aux 不强制 Redis；本机 Embedding 需要 Redis + embed 辅进程 |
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
| 本机 Embedding | `status` 中 embed 辅进程为运行中（需 Redis + `local`） |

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

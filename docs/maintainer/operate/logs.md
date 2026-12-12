# 日志位置与导出

查运行问题时，先确认部署形态（默认 **unified + 可选 aux** / 分片 / Docker），再按下表找日志。日常优先：

```bash
uv run pallas logs          # 默认 Bot + embed 辅进程；分片时给 hub
uv run pallas logs -f       # 实时跟随主日志（终端染色；后台运行在前台观测；Ctrl+C 退出）
uv run pallas logs -f --all # 实时跟随主日志 + 全部辅进程日志
uv run pallas status
```

更广的排障顺序见 [排障](troubleshooting.md)。

## 落盘位置

| 场景 | 位置 |
| --- | --- |
| unified（默认） | Bot 业务日志 `data/bot/nonebot_*.log`（消息实例持续写入）；`data/pallas_unified/logs/bot_*.log` 为启动器捕获 stdout，仅后台运行时产生 |
| embed 辅进程 | `data/pallas_embed/logs/embed.log`（本机 Embedding + Redis 时） |
| 分片（进阶） | `data/pallas_shard/logs/hub.log`、`worker-*.log`，以及同目录 bootstrap / archive |
| 控制台实时 | 内存环 + 上述文件尾；WebUI「运行日志」页 |
| Docker | 数据卷内对应 `data/`（具体挂载以 Compose 为准，常见为 `./pallas-bot/data`） |

默认排障跟 **unified Bot 日志**；语义/向量异常再看 embed 辅进程。分片故障优先查 hub，需要账号级再打开对应 `worker-*.log`，不要一上来扫全部分片文件。

## 控制台查看与导出

1. 打开 **`/pallas/` → 运行日志**。
2. 按范围（全部 / WebUI / 协议）、分片来源、级别与关键词筛选。
3. 点 **导出**：下载当前视图（结构化或原始行），文件名形如 `pallas-logs_{scope}_{source}_{YYYYMMDD-HHMM}.txt`。

浏览器导出在 Docker 下同样落到你本机；不依赖容器内另开 shell。

![网页控制台运行日志：按结构化级别、范围和关键词筛选后导出](/assets/webui-logs.png)

## API / curl（含 Docker）

与页面相同筛选参数：

```bash
# 需已登录控制台会话，或按你环境的鉴权方式带 Cookie / Token
curl -fsS -o pallas-logs.txt \
  -H "Cookie: …" \
  "http://127.0.0.1:<port>/pallas/api/logs/export?n=500&scope=all&source=all"
```

容器侧也可用 `docker compose logs pallasbot` 看编排 stdout；完整落盘仍以卷内 `data/` 为准。

## LLM 观测文件自动保留

自动清理只处理 `data/pb_webui/llm_runtime/` 中的 v2 快照分片、`llm_runtime/runtime_traces/v2/` 中的脱敏 trace 分片，以及 `data/pb_webui/llm_telemetry/v2/` 中的事件分片和日报。快照保留 7 个本地日，trace 与 telemetry 保留 14 个本地日。恢复、搬迁或手工替换这些目录、分片或锁文件前，先停止 Bot / 自动保留任务；其他进程不得绕过应用锁修改 v2 目录或替换锁 inode。锁是协作式的，目录权限只能约束无写权限的其他账号，不能防有写权限的同 UID / root 非合作进程。

legacy `runtime_traces.jsonl`、旧 snapshots、旧 telemetry 与 `hmac.key` 不会被自动改写或删除。显式 `tools/observe_runtime.py --prune` 仍按 TTL 处理 legacy trace 与 snapshots，不负责 v2 trace。清理要求安全 dirfd、no-follow 和文件锁能力；Windows 等缺少所需原语的平台会 fail-closed 跳过，不承诺 7 / 14 日自动回收。

版本化快照、trace 与 turn event 追加要求 no-follow、non-blocking 打开及普通文件校验；平台缺少安全原语或目标不是普通文件时，会限频记录并跳过本次旁路写入，不影响聊天，也不写入 legacy 文件。

## 相关阅读

- [排障](troubleshooting.md)
- [WebUI 运维](webui.md)
- 开发者联调：[WebUI 前端开发](/developer/webui)

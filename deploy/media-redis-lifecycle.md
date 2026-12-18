# 媒体专用 Redis：本机生命周期基础（未接入安装器）

适用范围：当前 Redis 7 + Celery 媒体栈。此阶段仅提供经 Python 调用的受管实例生命周期原语，不是已发布的 Redis 分发包，不修改现有 `pallas redis start`、AI bootstrap、WebUI 安装或 Compose 的行为。正常安装仍应显式配置外部 Redis。

## 边界和接线顺序

- 先用 `explicit_redis_choice(configured_url, inherited_url)` 核对 AI 的 `.env` 与实际进程继承值。两者冲突时要求管理员确认，不覆盖任何一方。非空的外部连接优先且不被接管；无法连接也不得改成内存派发或新建实例。
- 只有已确认、本地、受 Bot 管理的源码 AI 目录（有效 `.pallas-managed` 标记，归属和目录权限正确），并且不是 Docker 内运行，才可实例化 `MediaRedisRuntime`。当前仅支持有 `/proc` 的 Linux 原生 Redis 7；Windows、其他平台、远端及 Docker 保留明确外部依赖。
- `RedisBinary(path, sha256)` 只接受由上层另行验证过来源、签名、许可及升级责任的本地 Redis 7 可执行文件。这里检查稳定摘要、实际版本，复制到受限目录后运行，不下载、不信任 PATH、不以摘要校验代替签名。未提供经审核的平台包之前，禁止启用自动托管；测试中的本地编译二进制不是发行包。
- `MediaRedisRuntime.start` 生成并复用私有连接（`MediaRedisConnection.url` 仅供安装编排内部接线，禁止 `asdict` 或序列化到页面/日志）。上层应在计划签名和恢复日志内依据实际配置变更，仅写 AI 最终有效连接，不改 Bot 全局 `REDIS_URL`。当前尚未添加该自动接线，不能直接从已有 WebUI 点击启动此生命周期。
- 接线后先启动 Redis，再启动经验证的 AI API/worker，分别验证实际队列消费、结果后端写入、媒体账本与 GPU 锁、回调鉴权。不能把能 ping 或本原语通过所有权检查当成四项能力均已就绪。
- 停机先停止 AI 接单、完成在途工作并退出所有相关 worker/API。仅在独立的进程/队列探测确认后调用 `stop(quiesced=...)`。若发现其他 Redis 客户端、队列未消费、unacked、未终结的 Celery 结果/媒体账本状态、GPU 锁、未知数据状态或扫描超限，则拒绝停止。数据库只执行有所有权证据的 `SHUTDOWN SAVE`，不会清库、强杀或覆盖外部实例。

## 私有状态及恢复

受 Bot 管理的 AI 根目录下创建 `.pallas-media-redis/`，仅安装账号可读写。包含按摘要命名的已核验二进制、`redis.conf`、`instance.json`、`data/`、`lifecycle.lock` 与本机 Redis 私有日志。状态与配置逐文件原子替换，包含凭据，不属于普通 job 快照，禁止上传、导出或提交版本库。监听仅 `127.0.0.1`、随机专用端口、独立随机凭据、AOF 持久化；已有端口占用不会被接管。每次启停串行跨进程加锁，实例须同时匹配持久记录的进程 PID、启动指纹、系统启动 ID、可执行文件、Redis run ID、配置路径、认证和实际监听/持久化配置。

同版本受控重启保留账号、端口和数据。旧进程明确不存在且 AOF 仍完整时可安全重启；启动结果未知、私有状态异常、人工改动配置、已有数据不明或缺失时停止并复查，不能根据 PID/端口直接接管。新二进制摘要会返回 `redis_upgrade_requires_offline_backup`，不原地覆盖旧版本。以后升级必须在停止并核实归属后生成完整可验证备份，再使用候选数据副本启动新版和执行联调，回退须恢复与旧版一致的数据副本；本阶段未实现升级/卸载自动操作，不允许删数据或替换在用实例。人工检查勿把私有配置或原始日志贴到诊断导出。

## 验证与后续门禁

独立测试可指定本地、非生产 Redis 7 二进制：

```bash
PALLAS_TEST_REDIS_SERVER=/path/to/isolated-test/redis-server \
  uv run pytest -q tests/platform/test_media_redis_runtime.py -p no:nonebug
```

测试使用临时 AI 根目录、随机回环端口，验证不接管已配置/占用端口、无授权认证失败、跨进程互斥、所有权不符拒绝停止、人工配置改动不覆盖、队列/任务/锁阻塞停机、正常保存关闭后结果和账本数据保留。未执行真实模型、实际 QQ、平台包安装/签名审计、Windows/Linux 空机安装或 Docker 编排测试。

下一次独立交付需完成：认证凭据不出现在任何 bootstrap/ctl stderr 或 UI/SSE；禁止故障清库以及不经确认的 Docker 自动安装；集成真实队列、自检和排空协议；安装包签名、许可证和升级路径；Windows/Linux 空机与标准 Docker Compose 验收。届时方可开启自动接线与生命周期联动。

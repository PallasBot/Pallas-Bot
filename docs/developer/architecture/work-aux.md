# Work Aux

`work aux` 是与消息进程并列的后台消费者。它把可重试、会写数据库或产生派生数据的工作移出 ingress；普通单进程部署不需要 Redis，任务默认保存在当前 PostgreSQL、MongoDB 或显式启用的单机 SQLite outbox。

## 图片缓存回收

PostgreSQL 按文件内容哈希获取事务锁，SQLite 使用 `BEGIN IMMEDIATE` 串行化写入与回收。清理先提交行删除，再在锁内按哈希和文件路径复查引用。PostgreSQL 存量图片迁移先锁哈希再锁行，清空旧二进制列前核对实际文件内容。

## 消息路径

```mermaid
flowchart LR
    QQ[Protocol / QQ] --> Ingress[消息进程]
    Ingress --> Claim[跨 Bot claim]
    Claim --> Window[本地近期消息窗口]
    Window --> Outbox[(PostgreSQL / MongoDB / single-host SQLite outbox)]
    Outbox --> Work[work aux]
    Work --> Corpus[上下文与消息持久化]
```

主进程只保留下一次接话所需的近期窗口，并冻结当前消息及其前序快照后提交 outbox。`work aux` 领取带租约的任务，执行上下文学习、消息持久化及其他派生工作；异常会按任务状态重试。这样辅进程延迟或短暂重启不会阻塞命令、回复和多 Bot claim。

当前首个任务类型是 `repeater.learn`。它不会修改消息进程的内存窗口，因此新消息在 aux 尚未完成时仍可参与后续接话。

PostgreSQL work-job 的单条入队、批量入队与终态重入队共用 JSONB payload 规范化：递归移除实际 NUL，不修改调用方对象；仅接受 JSON 值与字符串键，键清理后碰撞则拒绝，避免静默丢字段。图片采集与复读 outbox 隔离永久无效任务；瞬时写入失败按有上限的退避重试，错误日志只记录批次数量与异常类型。消费者关停时会结清已取出批次的队列记账。

领取（`claim_many`）共用一条总预算（默认 4s，可用 `PALLAS_WORK_CLAIM_STATEMENT_TIMEOUT_MS` 调整）：查询前按剩余预算重设 `SET LOCAL statement_timeout`，异步总 deadline 同时覆盖查询、ORM flush 与 commit；预算耗尽后不再发后续查询或提交，慢查询按失败退避重试。

## 插件后台群回复

直达群命令可返回 `ctx.group_work("demo.echo", {"text": ctx.command_text})`。内核按 Bot、群、非零消息 ID 和任务类型生成去重键，业务数据需可用 JSON 表示。消费者仍通过 `pallas.work_handlers` 入口点提供映射，例如：

```python
from pallas.api.runtime import group_work_handler


@group_work_handler
async def echo(data):
    return data["text"]


def work_handlers():
    return {"demo.echo": echo}
```

返回非空文本由原 Bot 回群，返回 `None` 静默完成。处理可能重试，外部写操作仍需业务幂等。多动作结果按同 Bot 同动作的出现顺序去重，重试时应保持顺序稳定。

`data/pallas_work/run/status.json` 的 `by_kind` 记录本进程各类任务的在途数、成功、失败、取消次数，以及最近开始时的任务年龄（含重试等待）和最近结束的执行耗时，单位毫秒。成功指处理与结果提交成功，不含原任务 ACK 或消息送达。未被领取的任务不产生该统计。

## 运行与扩展

`queue_by_kind` 从持久化队列按类型聚合等待数、租约数、死信数、最大尝试次数与最早等待任务的年龄，包含本机没有 handler 的任务。年龄从首次创建算起，包含退避，并非可立即执行的等待时间。`pallas status` 显示积压；心跳超过 30 秒则提示检查日志。队列统计查询超过 10 秒取消，下轮重试。心跳过期也可能是数据库变慢，不能据此直接重启进程。

`sing.submit`、`sing.request_song`、`tts.submit` 启用超时时取全局预算和 90 秒的较小值；全局关闭超时仍生效。超时依赖协程响应取消。续租查询预算为租期的三分之一，失败时取消未完成的处理，按原租约条件重试或转死信。提交回复前若已发现续租停止，则丢弃结果。已发生的外部操作无法回滚。

`uv run pallas`、`uv run pallas run unified` 会同时维护消息实例与一个 `work aux`；`uv run pallas status` 显示它的 pid 和日志。

CLI 与容器通过 `python -m pallas.core.platform.work_jobs.entrypoint` 启动消费者。

当并发槽至少为 2、且首个 `priority_tiers` 分桶中存在可运行的非短链路 handler 时，work aux 会为交互任务保留一个独立消费者。该 lane 只通过 `kinds` 领取首个 priority tier 中的 kind（生产入口为 `sing.submit`、`sing.request_song`、`tts.submit`），使用单任务批次；普通后台任务通过 `exclude_kinds` 排除这些 kind，不能占用该 lane。默认并发 4 时容量拆为交互 1、短链路 2、通用 1；并发 3 时各 1。若并发只有 2 且三类 handler 都存在，无法同时隔离三条 lane，则保留 1 个交互槽，剩余槽在短链路与其他任务间共享，并让短链路通过 priority tier 优先。

其余容量继续静态分池：向上取整的一半留给 `repeater.message`、`repeater.learn`、`image_cache.capture`，其余槽处理其他任务。每个常规池均用 `kinds` 正向限定为本进程实际加载的 handler kind；`bot_action.send` 等显式排除对所有池生效。不会动态借出保留槽，也不会增加 handler 总容量。

当前版本只领取本地已注册 handler 的 kind；无法识别不代表全局未知，因此无匹配 handler 的任务保持 pending。本地 handler 列表不是共享数据库的全局权威注册表，多个 aux 消费者或缺少插件包时，各实例可能认识不同 kind。旧版消费者没有本地 kind 过滤，仍可能领取并死信新 kind；新增 kind 的生产者必须等所有 work aux 都升级到能识别该 kind 后再启用。只有建立全局权威注册并经明确授权后，才可重新讨论自动清理。

仅 PostgreSQL 后端的 `run_work_service` 显式启用 lane-local 轮询；SQLite 使用通用轮询循环，MongoDB 与消息进程的 `bot_action.send` 消费也不随 PG 优化改变。PG work aux 按本地注册 kind 轮转，并以 worker 的 `batch_size` 为上限并发执行单任务探测：每次只按一个 kind 领取一个 job，因此慢 handler 不会阻止 lane 探测其他 kind，也不会突破该 worker 的 handler 并发额度。PostgreSQL 仍用原生 `SKIP LOCKED` 与单个原子领取事务，通用存储的多 kind 语义不变。空结果只增加该 kind 的独立退避；同 kind 并发探测按发起序号应用观察，较早的 handler 成功不能清除较新的空结果退避。领取错误进入独立 cooldown，不计作空结果；处理或完成错误只冷却失败 kind，其他可用槽继续探测，在途任务不因错误被取消。ACK 失败不会当作完成；行仍受原租约保护，正常到期前不会被重新领取。外部取消仍会向上传播。若该 lane 所有 kind 均未到期，只等待最近 due；空结果退避有上限，因此新任务与到期租约会被周期性探测。priority tier 仅约束 lane 内的探测顺序：较高 tier 有 due kind 时先探测，高层退避期间可继续处理其他已到期 kind。

`WorkJobWorker` 的 handler 表在构造时复制并只读；运行期间不动态增删 handler。变更 handler 集合需重建 worker，避免已领取任务在 handler 被删除后被误判为 unknown 并死信。

短链路池按 `created_at` FIFO，不使用严格优先级，避免持续消息/学习积压令图片采集永远排在后面。若首个 priority tier 没有可运行的非短链路 handler，或不存在两类以上任务，则退回原有的两池/单池逻辑；单槽或缺少任一类 handler 时不分池，存在短链路 handler 时回退 FIFO，避免严格优先级长期饿死某类任务，也不为不存在的 handler 空留槽。独立通道只能避免普通任务阻塞交互任务，不能抢占已经卡死的 handler；发现租约长期续期时仍需清理卡死任务并重启 work aux，参考 `docs/agents/playbooks/sing-work-aux-stuck.md`。`image_cache.capture` 还需下载外部图片，因此分池不保证任务必在图片 TTL 内完成，现有 TTL 和超时保持不变。

消费者池和状态发布器由 `asyncio.TaskGroup` 托管；服务取消或任一子任务异常时，会取消并等待所有同级任务清理后再退出。

多机或更高吞吐时可手动启动更多 `pallas.core.platform.work_jobs.entrypoint` 消费者。数据库领取使用租约，多个消费者不会领取同一条正在持有租约的任务。先观察 outbox 积压与数据库写入能力，再增加消费者；不要把 worker 数与 QQ 账号数绑定。

## Redis

Redis 不参与默认 work aux 的可靠性：PostgreSQL / MongoDB outbox 是任务事实源。Redis 用于跨部署联邦以及 Pallas-Bot-AI 的 Celery broker、结果和 GPU 锁。

本地语义检索使用独立的 embed 辅进程。启动器在选择 `local` 且已安装推理组件时启动它。进程预热模型后通过 `data/pallas_embed/run/endpoint.json` 发布回环端口、进程号、模型名和临时密钥。业务进程与辅进程相互验证后交换 JSON，模型不一致时拒绝请求。记忆、知识和反馈共用此通道，反馈仍保留进程内和磁盘缓存。

控制台启动及保存检索提供方或模型时，`embedding_setup` 在后台按最新配置串行管理辅进程。缺少依赖时通过 `uv sync --inexact --no-dev --no-install-project --extra embedding-local` 安装项目声明的组件，保留额外插件。更换模型只重启 embed，切出本地模式会停止它。状态读取无安装副作用；重试使用受写权限保护的 `POST /common-config/llm/embedding-status/setup`，仅使用已保存的本地配置。

统一运行时每两分钟检查一次本地模型就绪状态。开启记忆和语义检索时，每次最多为各群合计补写 16 条缺失或模型过期的向量。远程服务只允许手动发起批量回填。

本机希望由项目创建 Redis 时执行：

```bash
uv run pallas redis start
```

该命令会先复用可达的 `REDIS_URL`；未配置时用 Docker 创建带持久卷的 `redis:7-alpine`，仅绑定 `127.0.0.1` 的随机端口，再写入 `data/pallas_config/webui.json`。没有 Docker 时不会阻止单机 Bot 或 work aux 启动。

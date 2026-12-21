# 更新与 AI 扩展

本页覆盖 WebUI / Bot 更新接口，以及 **Pallas-Bot-AI**（媒体 Runtime / 遗留 RWKV）扩展接口。普通 `@` 聊天走 Bot Provider，在侧栏 **AI 配置** 配接入即可，**不要求**本页 `/ai-extension/*` 或 `:9099` 可达。

## WebUI / Bot 更新

| 方法 | 路径 | 写 | 说明 |
| --- | --- | --- | --- |
| GET | `/update/check` | | WebUI dist 发行版检查（默认产物 `public-react/`） |
| GET | `/update/webui/versions` | | 按 `channel=stable\|dev` 列出可选构建；响应回传 `data.channel` |
| POST | `/update/apply` | 是 | 按 `channel=stable\|dev` 拉取并应用 WebUI 更新，可用 `tag` 指定构建 |
| GET | `/update/bot/check` | | 主仓 Bot 版本检查 |
| GET | `/update/bot/config-migration/check` | | 配置迁移检查 |
| POST | `/update/bot/config-migration/apply` | 是 | 应用配置迁移 |
| POST | `/update/bot/apply` | 是 | 应用 Bot 更新；Docker 仅支持官方 Release 覆盖 |
| GET | `/update/git/bot/history` | | Git 历史，或 Docker 下的 GitHub Release 历史 |
| POST | `/update/git/bot/apply` | 是 | 应用指定 Release / Commit；Docker 拒绝 Commit 与 force |

WebUI 频道默认 `stable`；`dev` 必须显式选择，仅接受带固定提交 tag 的兼容构建，不会作为正式版自动更新。

写操作可能耗时较长；前端需处理进度与错误 `detail`。

## AI 扩展（Pallas-Bot-AI）

面向唱歌 / TTS 等媒体任务与遗留 RWKV；不是普通聊天 Provider。

| 方法 | 路径 | 写 | 说明 |
| --- | --- | --- | --- |
| GET | `/ai-extension/config` | | 扩展配置 |
| PUT | `/ai-extension/config` | 是 | 保存配置 |
| POST | `/ai-extension/test` | 是 | 探测 AI 服务 |
| GET | `/ai-extension/readiness` | | 能力就绪清单与只读安装预检 |
| GET | `/ai-extension/install/status` | | 源码安装状态（是否已检测到 AI 仓、可否 clone/bootstrap/update） |
| POST | `/ai-extension/install` | 是 | 异步安装：`clone` / `bootstrap` / `clone_and_bootstrap` / `update`（托管目录 pull + bootstrap；SSE job） |
| POST | `/ai-extension/runtime/token/align` | 是 | 显式补齐本机托管 AI/Bot/插件媒体服务凭据，不覆盖冲突、不重启服务 |
| GET | `/ai-extension/install/jobs/{id}/stream` | | 安装进度 SSE；成功时可能写回默认 `ai_extension.json` / `AI_SERVER_*` |
| GET | `/ai-extension/logs` | | 扩展日志 tail（kind: uvicorn / celery / celery-media / celery-fast） |
| GET | `/ai-extension/logs/stream` | | 扩展日志 SSE 实时流 |
| GET | `/ai-extension/ncm/status` | | 网易云登录状态 |
| POST | `/ai-extension/ncm/send-sms` | 是 | 发送验证码 |
| POST | `/ai-extension/ncm/verify-sms` | 是 | 验证登录 |
| POST | `/ai-extension/ncm/logout` | 是 | 退出 NCM |

配置落盘 `data/pb_webui/ai_extension.json`（见仓库 `config/ai_extension.example.json`）。源码一键安装入口在 WebUI **AI 配置 · 连接**。Docker 下 AI Runtime、Redis 与 Ollama 是 Compose 管理的外部服务，上述安装接口不操作其容器。

### Bearer Token 与运维日志

| 侧 | 配置项 | 说明 |
| --- | --- | --- |
| AI 服务 | `PALLAS_AI_API_TOKEN`（`.env`） | 非空时 `GET /api/ops/logs` 要求 `Authorization: Bearer <token>` |
| Bot WebUI | `token`（**AI 配置** · AI 服务） | 与 AI 侧**相同**；Bot 拉取远端日志时自动携带 |

两端 token **须一致**；AI 侧留空则不对 Bearer 校验（仅建议本地调试）。示例见 [Pallas-Bot-AI Deployment](https://github.com/PallasBot/Pallas-Bot-AI/blob/main/docs/Deployment.md#api-bearer-token)。

Bot 读日志顺序：显式配置的本机合法路径 → 当前部署自动探测（仅路径留空时）→ 缺文件时走 AI `GET /api/ops/logs`。远端非官方共享卷部署不自动探测本机其它 AI 仓。Docker 官方模板按固定分目录只读挂载，使用已验证路径，不迁移已有日志。显式路径越界或文件不可读时直接提示，不把其它来源日志冒充结果。

历史和实时接口共用 `kind`。`celery-fast` 对应点歌、随机播放，`celery-media` 对应唱歌与 TTS。旧版 AI 不支持 `celery-fast` 时需升级远端服务或挂载日志。远端实时流按相邻窗口的重叠内容去重，无重合时在新窗口前发送 `type=warning, code=window_gap`（不是日志行）。连续完全相同的行或两次轮询之间超过窗口的突发日志可能无法完整还原。本机流按实际字节偏移跟读，同一连接识别轮转/截断；单次读取最多 256000 字节，完整行分批保留，超长单行跳过并发出 `window_gap` 提示。旧断点仅含字节偏移，跨断线轮转无法保证无损。

历史响应 `data.source` 为 `local/remote/none`。失败附 `code` 和 `retryable`；`auth_failed`、`unsupported_source`、`log_missing`、`path_denied`、`log_unreadable` 为终止性错误，`remote_unavailable` 可手动或自动重连。实时 SSE 的 `type=error` 沿用这些字段并结束当前连接；不传回远端原始异常。日志分享前需检查并去除凭据及个人信息。

## 前端对应

- `UpdatePage`：`fetchUpdateCheck`、`postUpdateApply`、`fetchBotUpdateCheck` 等
- **AI 配置**（连接 / 媒体服务）：`fetchAiExtensionConfig`、`putAiExtensionConfig` 等

实现：`update_api.py` + `ai_extension_api.py` + `pallas_webui/manager.py`（GitHub Release 拉取）。

AI 仓库：[Pallas-Bot-AI](https://github.com/PallasBot/Pallas-Bot-AI)。

### 媒体能力就绪

`GET /ai-extension/readiness` 返回 `data.mode`（`local` 为本机源码安装，`connect` 为 Docker 或连接已有服务）、`data.capabilities`（唱歌、牛牛说、点歌、播放）以及 `data.preflight`；每项能力含 `state`（`ready/missing/stopped/error/unknown`）和 `checks`。

检查项含稳定的 `id`、名称、`status`（`ok/missing/failed/unknown`）、原因、`required` 与可选的 `action`（现有界面的操作导航提示，不自动执行）。能力状态不能仅根据 HTTP 健康接口判断；检查插件加载/启用、模型、鉴权、回调、队列和执行进程。远端无法核验的进程或回调标记未知；网易云登录为可选。只返回判断结果，不返回 Bearer、Redis URL 或会话。预检不执行 bootstrap、下载或启动服务；没有发行包容量清单时磁盘/网络/显存匹配仍标记未知。

本机源码安装任务先核对所需工具；同一进程拒绝并发安装，远端和 Docker 返回 409。现有 job、SSE 新增 `step`（`preflight/clone/update/token/bootstrap/writeback/verify`），使失败可定位到阶段；启动型安装脚本返回零但运行状态未通过检查时仍报告失败。脚本完成仅代表相应阶段完成，不代表能力全部可用；安装、素材和扩展仍分别走已有接口。媒体素材与模型代理的所有请求复用 Bot/AI 回调 Bearer，不跟随重定向，不自动重试写请求。

### 安装计划与执行前复检

`POST /ai-extension/install/plan` 沿用 install 请求选项。计划有效期五分钟，
只查询本机状态、官方 Git 版本及小型版本资源清单；不克隆、下载权重、
生成凭据、修改配置、启动服务或提交业务任务。检查返回 `id`、`required`、
`status`、稳定 `reason_code`、修复 `action`、受影响的 `capabilities`，
并分别提供 `blocked_reasons` 与 `warnings`。计划包含
`selected_capabilities`、`device`、`target_version`、`manifest_version`、
`extension_action`、`restart_scope`、`download_bytes`、`disk_bytes` 和
`disk_volumes`（各卷可用/预算字节及状态）。未知值为 null，不能视为 0。
下载量只计经版本清单确认缺失的去重资源压缩包；容量预算按分卷累计候选、
临时包和回滚保留，加 256 MiB 或预算 10% 中较大的安全余量。
缺失解压/运行时体积时总峰值未知，但已知容量下界仍可阻断。
旧安装回执不代表当前版本完整性，GPU 探测不等于实际推理验证。

确认时传 `plan_id`；即使旧端未传，服务端仍在安装互斥范围内复检。
改变选项、版本、清单或配置、环境、端口归属和其他必要检查时不得执行旧计划。
409 的 detail 可为 `{code,message,job_id?}`：`plan_stale` 需重新预览，
`preflight_blocked` 需按清单修复，`install_conflict` 指向当前任务。
同一计划再次确认返回原 job，不重复启动安装。非本机/Docker 不允许安装。
预检不预留系统端口与空间，安装期间仍有外部资源变化的风险。

### 能力自检及安全回调探测

`POST /ai-extension/readiness/probe`（控制台写鉴权，body: `{"capabilities":["tts"]}`）
显式触发 AI 短时队列消费和回调探测；GET readiness 只读有效证据，不跑实际模型。
回调使用 Bot 预先签发的短期一次性随机标识，独立于媒体任务登记和领取；
未消费、过期、重放均不能当作回调可达。能力检查分别展示 API 鉴权、消费者、
回调、插件实际连接、音色/设备/音频工具和来源；实际推理未经运行会明确未知。
`probe_checked_at`、`probe_expires_at` 表示证据有效期，`latest_failure_task_id`
仅提供最近失败任务标识；远端错误文字不直接显示。

### 显式本机媒体鉴权对齐

仅 Bot 托管的本机默认运行时支持对齐；自管源码、远端和 Docker 应手动配置。首次安装请求需明确设置 `prepare_media_token: true`（仅 `bootstrap` / `clone_and_bootstrap` 接受），在启动 bootstrap 前执行；没有设置此选项时不自动生成凭据。已有运行时可使用 `POST /ai-extension/runtime/token/align`（沿用控制台写鉴权，无 body），返回 `changed`、`generated`、`restart_required` 三个布尔值，不返回密钥。安装 job 的 `result.token_alignment` 与此结构一致。

三个存储位置为 AI `.env`（使用 `PALLAS_AI_API_TOKEN`，兼容已有别名）、Bot `ai_extension.json` 的 `token`、Bot WebUI 环境配置中的 `TTS_API_TOKEN`。所有值均空时才生成随机凭据；有唯一已有值时只填缺失，检测到别名、遗留配置或运行进程环境的不同既有值返回冲突并不写入。跨进程凭据锁与现有 WebUI 配置锁配合，文件采用私有临时文件原子替换；受控启动配置在支持新协议的 AI 上与凭据一同记录受限恢复材料；写入失败尽量恢复本次修改，不覆盖并发外部变更。如果异常中断留下相同的部分凭据，后续显式重试可继续补齐，不再生成新值。已有运行进程时，只有当前受保护媒体接口明确接受既有值才允许补齐；否则须先停止媒体服务。因此不会因生成新值而让运行中的服务立即出现鉴权不一致。对齐不自动启动、重启或安装插件；AI `.env` 发生变化时需在适当时机重启媒体服务（首次安装由后续 bootstrap 启动）。本次安装的输出日志与失败信息隐藏当前 Bearer。

初始化安装可额外传入 `prepare_capabilities`（`sing`、`tts`、`request`、
`play` 数组，默认空）。仅受控本机的 bootstrap / clone_and_bootstrap，
且同意 `prepare_media_token=true`、启动服务时支持。运行状态核验成功后，
按选择检查模型（唱歌：sing_pallas、sing_pretrain；牛牛说：tts；点歌/播放无额外模型），
必要时准备共享官方插件；不自动重启 Bot，也不擅自启用被管理员禁用的插件。
只有已确认计划、本机托管归属、实际 HTTP 地址和受管监听归属一致、当前清单摘要吻合且 AI 鉴权接口确认资产锁协议、
缺失状态、压缩大小和发布摘要均匹配时才自动下载缺失资源。旧 AI 或未知状态
仅列待准备项，不重发不明确的下载请求。受控配置安装须显式配置 AI 的外部 Redis；
不继承 Bot 全局 Redis、不因默认端口可达接管实例。
新增进度步骤 `capabilities`，结果 `capability_preparation` 包含
selected、required_assets、missing_assets、unknown_assets、download_allowed、
download_started、asset_download_job_id（有则保留）、asset_download_state、extension_state、restart_required、
capability_verified（固定 false）、checks。
扩展未准备成功时任务失败；即便任务结束仍需补齐模型、确认插件生效及就绪清单。
任务仅保存在 Bot 当前进程，退出页面不取消；重启 Bot 不恢复此任务。

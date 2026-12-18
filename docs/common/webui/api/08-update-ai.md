# 更新与 AI 扩展

本页覆盖 WebUI / Bot 更新接口，以及 **Pallas-Bot-AI**（媒体 Runtime / 遗留 RWKV）扩展接口。普通 `@` 聊天走 Bot Provider，在侧栏 **AI 配置** 配接入即可，**不要求**本页 `/ai-extension/*` 或 `:9099` 可达。

## WebUI / Bot 更新

| 方法 | 路径 | 写 | 说明 |
| --- | --- | --- | --- |
| GET | `/update/check` | | WebUI dist 发行版检查（默认产物 `public-react/`） |
| POST | `/update/apply` | 是 | 拉取并应用 WebUI 更新 |
| GET | `/update/bot/check` | | 主仓 Bot 版本检查 |
| GET | `/update/bot/config-migration/check` | | 配置迁移检查 |
| POST | `/update/bot/config-migration/apply` | 是 | 应用配置迁移 |
| POST | `/update/bot/apply` | 是 | 应用 Bot 更新；Docker 仅支持官方 Release 覆盖 |
| GET | `/update/git/bot/history` | | Git 历史，或 Docker 下的 GitHub Release 历史 |
| POST | `/update/git/bot/apply` | 是 | 应用指定 Release / Commit；Docker 拒绝 Commit 与 force |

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
| GET | `/ai-extension/logs` | | 扩展日志 tail（kind: uvicorn / celery / celery-media） |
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

Bot 读日志顺序：本机落盘路径 → AI `GET /api/ops/logs` → 报错提示。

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

### 显式本机媒体鉴权对齐

仅 Bot 托管的本机默认运行时支持对齐；自管源码、远端和 Docker 应手动配置。首次安装请求需明确设置 `prepare_media_token: true`（仅 `bootstrap` / `clone_and_bootstrap` 接受），在启动 bootstrap 前执行；没有设置此选项时不自动生成凭据。已有运行时可使用 `POST /ai-extension/runtime/token/align`（沿用控制台写鉴权，无 body），返回 `changed`、`generated`、`restart_required` 三个布尔值，不返回密钥。安装 job 的 `result.token_alignment` 与此结构一致。

三个存储位置为 AI `.env`（使用 `PALLAS_AI_API_TOKEN`，兼容已有别名）、Bot `ai_extension.json` 的 `token`、Bot WebUI 环境配置中的 `TTS_API_TOKEN`。所有值均空时才生成随机凭据；有唯一已有值时只填缺失，检测到别名、遗留配置或运行进程环境的不同既有值返回冲突并不写入。跨进程凭据锁与现有 WebUI 配置锁配合，文件采用私有临时文件原子替换；写入失败尽量恢复本次修改，不覆盖并发外部变更。如果异常中断留下相同的部分凭据，后续显式重试可继续补齐，不再生成新值。已有运行进程时，只有当前受保护媒体接口明确接受既有值才允许补齐；否则须先停止媒体服务。因此不会因生成新值而让运行中的服务立即出现鉴权不一致。对齐不自动启动、重启或安装插件；AI `.env` 发生变化时需在适当时机重启媒体服务（首次安装由后续 bootstrap 启动）。本次安装的输出日志与失败信息隐藏当前 Bearer。

初始化安装可额外传入 `prepare_capabilities`（`sing`、`tts`、`request`、
`play` 数组，默认空）。仅受控本机的 bootstrap / clone_and_bootstrap，
且同意 `prepare_media_token=true`、启动服务时支持。运行状态核验成功后，
按选择检查模型（唱歌：sing_pallas、sing_pretrain；牛牛说：tts；点歌/播放无额外模型），
必要时准备共享官方插件，绝不自动重启、启用插件或下载权重。
新增进度步骤 `capabilities`，结果 `capability_preparation` 包含
selected、required_assets、missing_assets、unknown_assets、download_allowed、
download_started（固定 false）、extension_state、restart_required、
capability_verified（固定 false）、checks。
扩展未准备成功时任务失败；即便任务结束仍需补齐模型、确认插件生效及就绪清单。
任务仅保存在 Bot 当前进程，退出页面不取消；重启 Bot 不恢复此任务。

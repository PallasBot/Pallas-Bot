# MAA 远控 `maa`

在 QQ 里喊一声，就能让牛牛帮你的 MAA 挂任务，打完把截图发回来。想用牛牛远控明日方舟助手时，安装本插件。

**类型**：官方插件（需安装）

## 看看牛牛怎么远控 MAA

<ChatPanel title="群聊示意">

<ChatMessage nickname="群友">牛牛长草</ChatMessage>

<ChatMessage nickname="牛牛">已把「长草」任务交给当前 MAA 设备。</ChatMessage>

<ChatMessage nickname="群友">牛牛MAA状态</ChatMessage>

<ChatMessage nickname="牛牛">当前设备：模拟器 · 最近任务：长草已完成。</ChatMessage>

</ChatPanel>

## 安装

控制台插件商店，或：

```bash
uv run pallas ext install pallas-plugin-maa
```

第一步先把对外访问地址配好，再到 MAA 里填帮助页上的 URL 和你的 QQ。完成后私聊牛牛绑定设备，就可以在群里发任务了。

## 用法

| 命令 / 触发 | 场景 | 说明 |
| --- | --- | --- |
| `牛牛绑定MAA` | 私聊 | 绑定当前 QQ 到自己的 MAA 设备（设备 id 带尖括号或标签也可粘贴） |
| `牛牛MAA状态` | 私聊 / 群内 | 绑定情况、当前设备、未拉取/已下发任务与最近轮询 |
| `牛牛切换MAA设备` | 私聊 | 多台设备间切换远控目标；不带参数列出设备 |
| `牛牛MAA设备名` | 私聊 | 设置设备别名；不写别名或填 `-` 清除 |
| `牛牛长草` / `牛牛作战` / `牛牛公招` / `牛牛基建` / `牛牛截图` / `牛牛停止` | 群内 | 常用远控任务 |
| `牛牛MAA任务 <type> [params]` | 群内 | 手动指定任务类型与参数 |
| `牛牛清空MAA队列` | 群内 | 清空当前选用设备队列 |

精确命令与「何人可用」以群内 **牛牛帮助** 为准。排队、状态与结果通知会显示中文任务名；执行类命令默认完成后自动截图，结果通知按成功/失败展示截图或详情。

清队列只移除 MAA 尚未拉取的任务；已拉取任务仍保留以接收后续状态汇报。统一运行时会校验汇报中的任务、用户和设备归属，通知失败会在当前进程内自动重试；进程重启会丢失未完成任务/通知。插件端 `getTask` / `reportStatus` 请求体上限为 80 MiB（按实际接收字节计数），可容纳 MAA 协议所述数十 MB Base64 截图；反向代理也须允许至少 80 MiB 请求体。旧版分片 hub 路由仅供历史部署识别，沿用旧汇报逻辑且未加流式限额。请求中的用户、设备和任务字段不是身份认证；部署时应使用 HTTPS 或网络访问控制。

## 命令权限（代码默认）

| 命令 ID | 默认等级 |
| --- | --- |
| `maa.bind` | 所有人 |
| `maa.switch_device` | 所有人 |
| `maa.device_alias` | 所有人 |
| `maa.control` | 所有人 |
| `maa.raw_task` | 所有人 |
| `maa.clear_queue` | 所有人 |
| `maa.status` | 所有人 |

可在控制台插件页或「命令权限」覆盖。面向用户的 usage 不要写死角色名。

## 配置

一般只需 **对外访问地址**（**通用配置 → 外部服务地址** 或插件页）。完整键以扩展仓 `pallas-plugin-maa` 的 `config.py` 为准。

| 键 | 默认 | 说明 |
| --- | --- |
| `maa_public_base_url` | 空 | 对外 HTTP 基址 |
| `maa_attach_screenshot` | true | 指令后附加截图 |
| `maa_combat_auto_prepare` | true | 作战前自动排队关卡设置 |

保存后写入 `data/pallas_config/webui.json`。

## 排障

| 现象 | 处理 |
| --- | --- |
| 未检测到轮询 | MAA 端点不可达或 URL 错误；多机部署须各实例共用 `data/` |
| 下发后无任务 | 未绑定或用户标识非 QQ；查 `牛牛MAA状态` |
| 队列有、MAA 无 | 设备 id 与「当前选用」不一致；可清空队列重试 |
| 截图失败 | 调大反代上传大小限制 |

## 源码

扩展仓 `pallas-plugin-maa`（`tasks.py`、`http_api.py`、`store.py` 等）。

仓库：[Plugin-Maa](https://github.com/PallasBot/Plugin-Maa) · 协议：[MAA 远程控制](https://docs.maa.plus/zh-cn/protocol/remote-control-schema.html)

## 相关链接

- [插件索引](../README.md)
- [命令权限](../../common/cmd_perm/README.md)

# 连接 QQ

能[登录控制台](quickstart.md#安全访问与登录)了？接下来给牛牛连上 QQ。你需要准备一个 OneBot V11 协议端，由它登录 QQ，帮牛牛收发消息。

在协议端里设置**反向 WebSocket**，让它主动连接 Pallas-Bot。下面用默认端口 `8088` 举例。如果你改过 `config/pallas.toml` 里 `[bootstrap]` 的 `port`，记得一起换掉。

## 选择反向连接地址

### 协议端与 Bot 在同一网络环境

同机且都不在隔离容器中，使用 `ws://127.0.0.1:8088/onebot/v11/ws`。在同一 Compose 网络里，改用协议端能解析的 Bot 服务名和容器端口；容器内的 `127.0.0.1` 只指向该容器自身。

### 协议端在另一台主机

优先通过 VPN 或受限内网访问 Bot，防火墙只允许协议端来源。仓库 Docker Compose 默认只绑定 `127.0.0.1`；跨主机接入时需要把 `pallas-bot/config/compose.env` 的 `BOT_BIND_HOST` 设为 `0.0.0.0` 或指定内网地址，再执行 `up -d`，并限制防火墙来源。不可信网络上使用有受信证书的 `wss://<协议域名>/onebot/v11/ws`。反向代理保留 WebSocket 升级和鉴权头，并限制来源；不要因此开放后台的 `8088` 或将控制台路径一起暴露。跨主机或经过反向代理时，建议同时配置下方「配置访问令牌」。

### 配置访问令牌（跨主机 / 反代推荐）

在 `config/pallas.toml`（Docker 部署为 `pallas-bot/config/pallas.toml`）的 `[env]` 段添加 `ONEBOT_ACCESS_TOKEN`，保存后重启 Bot：

```toml
[env]
ONEBOT_ACCESS_TOKEN = "替换为随机长字符串"
```

然后在协议端的反向 WebSocket 鉴权 / Access Token 字段填入相同字符串（协议端会以 `Authorization: Bearer <令牌>` 发起连接）。仅本机 `127.0.0.1` 回环接入时可留空；`ONEBOT_ACCESS_TOKEN` 与控制台登录密钥、`[bootstrap]` 段的 `access_token` 相互独立。

## 第 1 步：准备协议端

自选一个兼容 OneBot V11 的协议端，自行部署并遵守它自己的许可证：

- **SnowLuma**：<https://github.com/SnowLuma/SnowLuma>。从 Releases 下载对应平台发行包解压，Windows 跑 `launcher.bat`、Linux 跑 `launcher.sh`，在自带 WebUI 里接入 QQ。其许可为源码可见的非 OSI 许可，商业使用或公开发布修改版、衍生版需事先取得书面授权。
- **NapCat**：<https://github.com/NapNeko/NapCatQQ>，同样以它自己的许可为准。
- Lagrange、LLOneBot 等其它 OneBot V11 实现也可。

Pallas 不提供协议端的安装、托管或容器管理入口，也不随发行包分发协议端。

## 第 2 步：接入反向 WebSocket

1. 在协议端新增或启用 **OneBot V11 反向 WebSocket**（Reverse WebSocket / WebSocket 客户端）。
2. URL 填本页开头的 `/onebot/v11/ws` 地址；若 Bot 已配置 `ONEBOT_ACCESS_TOKEN`，在协议端填入相同的 Access Token。
3. 启动连接并登录 QQ。

连接成功后，账号会自动出现在 Pallas 控制台首页与 **数据库实例** 中，并标记为“外置账号”。外置账号的安装、升级、扫码和进程生命周期由协议端自己负责；Pallas 只显示连接状态并使用该连接收发消息。

## 邀请进正式群前：核对学习范围

- **同一部署的接话语料**：默认 `corpus_share_mode=global`，符合阈值的短句可能被其他群复用；不是把完整群聊发给别的群。要限制范围，在控制台的复读配置把它改为 `sharing_groups`，只给允许互通的群启用互通组的「接话语料」。详见[复读插件](../plugins/repeater/README.md)。
- **跨部署联邦**：独立于本机的互通组，按需配置；启用前核对[联邦语料的共享范围](/common/corpus)。
- **外部模型**：日常复读不调用模型。启用 Bot Provider 后，明确唤醒的对话可能将所需上下文发送给选定的 Provider；见[两条回复路径](llm-and-repeater.md)和[上下文说明](llm-context-and-guardrails.md)。单群表达参考本身不在群之间共享。

## 验收

把 Bot 拉进测试群并发送：

```text
牛牛帮助
```

收到帮助图表示 QQ、OneBot V11 与 Bot 的群消息收发链路正常，不代表所有数据库读写均通过。

## 按现象排查

| 现象 | 先检查 |
| --- | --- |
| 外置账号未出现 | 协议端反向 WS URL、网络可达性和协议端日志 |
| 已连接但群里无响应 | 账号是否在群、Bot 日志是否收到事件、插件是否启用 |
| 协议端登录失败 | 协议端自身日志、QQ 版本与登录方式 |

下一步：[安装插件](install-plugins.md)。

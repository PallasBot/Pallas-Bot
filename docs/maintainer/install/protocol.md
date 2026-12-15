# 协议端

QQ 账号通过**协议端**接入 Pallas-Bot：协议端负责登录 QQ、维护账号实例，向 Bot 发起反向 WebSocket。Pallas 控制台首页显示 Bot 在线状态，好友、群列表等现有功能仍保留。

## 两层职责

| 层 | 职责 |
| --- | --- |
| `Pallas-Bot` | 接收 OneBot 事件、运行插件、WebUI 与治理 |
| 协议端 | 登录 QQ、维护账号实例、向 Bot 发起反向 WebSocket |

新部署请自备兼容 OneBot V11 的协议端，通过反向 WS 接入 Pallas。

记住三点：

- 协议端异常 ≠ Bot 本体异常
- Bot 正常启动 ≠ QQ 账号已接入

## 何时查协议端

- 新号接入后，Pallas 控制台首页显示 Bot 未在线
- 协议端实例能启动，但 Bot 不收消息
- Docker 下反向 WS 一直连不上

## 接入链路

```text
QQ / 协议端实例
  -> OneBot 反向 WebSocket
  -> Pallas-Bot 统一运行时
  -> 插件与运行时
```

## 接入顺序

1. 确认本体与 WebUI 已启动
2. 准备兼容 OneBot V11 的协议端（如 [SnowLuma](https://github.com/SnowLuma/SnowLuma)、[NapCat](https://github.com/NapNeko/NapCatQQ)），并遵守其许可证
3. 配置协议端向 Pallas-Bot 监听地址发起反向 WS
4. 在 Pallas 控制台首页确认 Bot 在线状态；好友、群列表等现有功能仍可使用

## 常查三项

### 1. 协议端实例是否在线

- 协议端实例日志
- 账号登录状态
- 实例程序目录是否正确

实例未真正跑起来时，不要先怀疑 Bot 侧插件。

### 2. 反向 WS 地址是否正确

单进程：连到当前 Bot 监听地址即可。

多个账号可连接同一统一运行时监听地址；Docker、反向代理场景需确认协议端侧可达。

### 3. Bot 侧是否收到连接

- Bot 进程日志
- Pallas 控制台首页在线状态

日志里没有连接建立记录时，继续查协议端与网络，不要先改插件逻辑。

## Docker 常见错误

- 容器内外主机名不一致，协议端写了错误的 WS 主机
- Compose 服务名在协议端侧不可达，却被写成对外地址
- Bot 容器虽有 Docker CLI，但未挂载 `/var/run/docker.sock`，或当前用户无权访问 socket

若既有本地部署仍启用协议端容器托管，Docker socket 只授权该协议端操作；不要让协议插件管理 Bot、AI、Redis、Ollama 或数据库容器。

::: tip
先确认协议端容器或宿主机能访问 Bot 监听端口，再确认写入实例配置的地址与实际网络拓扑一致。
:::

## 排障顺序

1. 协议端实例是否启动成功
2. QQ 账号是否已登录并保持在线
3. 反向 WS 地址是否正确
4. Bot 进程日志里是否看到连接建立与事件进入

## 避免

- 未确认 WS 连通就怀疑命令权限或插件故障
- 看到 WebUI 能打开就以为协议端已接好

## 相关阅读

- [连接 QQ](/guide/connect-qq)
- [排障](/maintainer/operate/troubleshooting)

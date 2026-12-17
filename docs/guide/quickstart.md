# 快速开始

第一次启动 Pallas-Bot、登录控制台，再在 QQ 测试群验证消息。先准备一台能长期运行的主机和一个 Bot 专用 QQ 账号。

## 1. 选择部署方式

- **推荐：[Docker 部署](https://PallasBot.github.io/Pallas-Bot-Docs/maintainer/deploy/docker)**。Compose 一起启动 Bot 和 PostgreSQL；适合 Windows、macOS、Linux。
- **不用 Docker：[Release 部署包](https://PallasBot.github.io/Pallas-Bot-Docs/maintainer/install/bot)**。下载命令行用的 `.tar.gz`，不是图形安装器；需 Python 3.12、`uv` 和 PostgreSQL。
- **要改代码：[源码安装](install-source.md)**。另需 Git；非 Docker 路径先看[环境准备](prepare-environment.md)。

按所选指南配置 `superusers` 和数据库并启动。完成标志：进程持续运行，日志中没有反复出现数据库连接失败。

<details>
<summary>下载慢或失败怎么办？</summary>

容器镜像见 [Docker 下载慢与镜像源](/maintainer/deploy/docker#下载慢与镜像源)；Python 依赖见 [Python 依赖镜像源](prepare-environment.md#python-依赖镜像源)。控制台的 Git 镜像只用于 GitHub 资源。

</details>

## 安全访问与登录

> [!WARNING]
> 不要为了登录把 `8088` 向全网开放。控制台和 OneBot 反向 WebSocket 默认共用这个端口；Compose 的默认端口映射也需要纳入防火墙检查。

### 本机

打开 `http://127.0.0.1:8088/pallas/`。只需本机访问时，将宿主机监听或 Compose 端口映射限制在回环地址；容器内部的监听配置不必因此改成回环。

### 可信内网

只允许管理设备或指定私网网段访问，使用主机的内网地址。除本机登录外，优先使用加密连接；共享网络和访客网络不要用明文 HTTP 登录。

### 远程管理

优先用受限 VPN 或 SSH 隧道，不开放公网 `8088`。例如在管理电脑运行下列命令，把 `user@server` 换成可登录的服务器：

```bash
ssh -N -L 127.0.0.1:18088:127.0.0.1:8088 user@server
```

保持隧道打开，在管理电脑访问 `http://127.0.0.1:18088/pallas/`。确需公网入口时，为控制台使用 HTTPS、登录鉴权及来源限制；另按[连接 QQ](connect-qq.md#协议端在另一台主机)保护协议端入口，不直接公开后端端口。

使用启动日志中的**控制台初始密钥**登录。Docker 可用 `docker compose logs pallasbot` 查看日志；源码部署见 [Web 控制台](web-console.md)。完成标志：能打开已登录的控制台首页。

<details>
<summary>进阶：让 Bot 在关闭终端后仍保持运行</summary>

临时运行直接使用 `uv run pallas` 即可；需要守护时使用 CLI：

```bash
uv run pallas daemon
```

它会启动 unified Bot，定时探活控制台，连续失败后自动重启。Windows、macOS 和 Linux 都可以使用。Linux 服务器可交给 systemd：

```ini
[Unit]
Description=Pallas-Bot
After=network.target postgresql.service

[Service]
Type=simple
User=pallas
WorkingDirectory=/opt/Pallas-Bot
ExecStart=/home/pallas/.local/bin/uv run pallas daemon
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
```

保存为 `/etc/systemd/system/pallas-bot.service` 后执行：

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now pallas-bot
sudo journalctl -u pallas-bot -f
```

systemd 日志用于查看守护进程状态；Bot 业务日志仍按自身配置写入 `data/bot/`，控制台也可以查看日志。
</details>

## 3. 连接 QQ 并验证

<DocSteps>

1. 按[连接 QQ](connect-qq.md)配置 OneBot V11 反向 WebSocket。完成标志：控制台「实例与连接」显示外置账号在线。
2. 把 Bot 拉进测试群，发送命令：

   ```text
   牛牛帮助
   ```

   完成标志：收到帮助图。这验证群消息收发，不等于所有数据库功能通过验证。

</DocSteps>

下一步：[为这只牛牛配置号主](bot-owner.md)。

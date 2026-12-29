# 快速开始

想自己养一只牛牛？先准备一台能长期运行的电脑或服务器，再给牛牛准备一个 QQ 账号。

## 1. 选择部署方式

- **Windows x64 本机：[下载牛牛桌面版](https://github.com/PallasBot/Pallas-Bot-Desktop/releases/latest)**。初次部署选择 `Setup` 安装版，引导安装 Python、`uv` 与牛牛本体，默认使用 SQLite；也可连接已有 PostgreSQL 或 MongoDB。已有后端可选择 `Portable` 便携版，连接运行中的控制台或选择已有后端目录，不会自动下载后端。
- **服务器或容器：[Docker 部署](https://PallasBot.github.io/Pallas-Bot-Docs/maintainer/deploy/docker)**。Compose 一起启动 Bot 和 PostgreSQL；适合 Windows、macOS、Linux。页面里的初始化脚本会询问 QQ 号并自动生成随机数据库密码、启动服务。
- **不用 Docker：[Release 部署包](https://PallasBot.github.io/Pallas-Bot-Docs/maintainer/install/bot)**。下载命令行用的 `.tar.gz`，不是图形安装器；需 Python 3.12、`uv` 和 PostgreSQL。
- **要改代码：[源码安装](install-source.md)**。另需 Git；非 Docker 路径先看[环境准备](prepare-environment.md)。

桌面版当前尚未进行 Windows 代码签名，请从官方发布页下载并对照同版 `SHA256SUMS.txt` 校验。首次准备需联网，不会自动安装 QQ 协议端或 PostgreSQL、MongoDB 服务。安装、连接及排障详见[桌面版说明](https://github.com/PallasBot/Pallas-Bot-Desktop#readme)。

按所选教程配置管理员 QQ 并启动牛牛（桌面版引导与 Docker 初始化脚本均提供填写入口；手动部署填写 `superusers`）。确认程序一直在运行，日志里没有反复报数据库连接失败，就可以登录控制台了。

<details>
<summary>下载慢或失败怎么办？</summary>

容器镜像见 [Docker 下载慢与镜像源](/maintainer/deploy/docker#下载慢与镜像源)；Python 依赖见 [Python 依赖镜像源](prepare-environment.md#python-依赖镜像源)。控制台的 Git 镜像只用于 GitHub 资源。

</details>

## 安全访问与登录

> [!WARNING]
> 不要为了登录把 `8088` 向全网开放。控制台和 OneBot 反向 WebSocket 默认共用这个端口；根目录 Compose 默认只绑定宿主机 `127.0.0.1`，跨主机协议端需要显式设置 `BOT_BIND_HOST` 并用防火墙限制来源。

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

## 2. 登录控制台

第一次登录，用**控制台初始密钥**。桌面版首次打开控制台时会提示并可复制密钥，手动部署可从启动日志获取。Docker 初始化脚本会在结束时打印密钥；错过时可运行 `docker compose --env-file ./pallas-bot/config/compose.env exec -T pallasbot cat /app/data/pallas_console/default_login_password.txt`（修改过密钥后该文件会移除），或查看 `docker compose logs pallasbot`。看到[控制台首页](web-console.md)时，牛牛还没连上 QQ 也正常。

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

1. 按[连接 QQ](connect-qq.md)配置协议端。打开控制台的「数据库实例」，看看牛牛的 QQ 账号有没有上线。
2. 把牛牛拉进测试群，发一句：

   ```text
   牛牛帮助
   ```

   收到帮助图，就说明牛牛已经能在群里收发消息了。

</DocSteps>

下一步：[为这只牛牛配置号主](bot-owner.md)。

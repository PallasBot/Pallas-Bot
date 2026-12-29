# Release 部署包安装

不用 Docker，也不打算改代码？用 Release 部署包就能把牛牛跑起来，适合放在服务器上长期运行。它提供的是命令行使用的 `.tar.gz` 部署目录，不是图形安装器。Windows x64 本机图形安装请使用独立发布的[牛牛桌面版](https://github.com/PallasBot/Pallas-Bot-Desktop/releases/latest)；Docker 和源码安装见文末。

## 开始前准备

1. 按 [环境准备](../../guide/prepare-environment.md) 安装 `uv`、Python 3.12，并准备 PostgreSQL 连接信息。从 3.x 升级、继续用 MongoDB 的话，看 [配置参考](../reference/config.md)。
2. 从 [GitHub Releases](https://github.com/PallasBot/Pallas-Bot/releases/latest) 下载当前版本的 `pallas-bot-<version>.tar.gz`。不要把 `dist.zip` 当作 Bot 安装包：它只包含网页控制台静态资源。

## 1. 解压部署包

::: code-group

```bash [Linux / macOS]
tar -xzf pallas-bot-<version>.tar.gz
cd pallas-bot-<version>
```

```powershell [Windows PowerShell]
tar -xzf pallas-bot-<version>.tar.gz
Set-Location pallas-bot-<version>
```

:::

::: details Windows：没有 `tar`
使用 7-Zip 或其他解压工具依次解开 `.gz` 与 `.tar`，进入得到的 `pallas-bot-<version>` 目录后继续下一步。
:::

## 2. 安装依赖并生成配置

```bash
uv sync --extra perf
```

::: code-group

```bash [Linux / macOS]
cp config/pallas.example.toml config/pallas.toml
```

```powershell [Windows PowerShell]
Copy-Item config\pallas.example.toml config\pallas.toml
```

:::

编辑 `config/pallas.toml`，填写 `[bootstrap] superusers` 与 `[bootstrap.postgres]`。数据库连接示例和建库方式见 [源码安装](../../guide/install-source.md#_3-准备可连接的-postgresql-数据库)。

## 3. 启动并验证

```bash
uv run pallas
```

启动日志会打印网页控制台初始密钥。浏览器能打开 `http://<主机>:8088/pallas/` 时，牛牛本体已经启动；部署在服务器上时，先按[安全访问与登录](../../guide/quickstart.md#安全访问与登录)选择访问方式，不要把 `8088` 直接开放到公网。

部署包包含对应版本的 WebUI 与 Release 更新所需的浅层 Git 元数据。`config/pallas.toml`、`data/` 和 `local/plugins/` 保留在部署目录中，更新策略见 [更新 Pallas-Bot](../../guide/update.md)。

## 安装后继续配置

1. 打开 [网页控制台](../../guide/web-console.md)，用启动日志里的密钥登录并查看运行状态。
2. 按 [连接 QQ](../../guide/connect-qq.md) 接入协议端与机器人账号。
3. 为每只牛牛配置 [号主](../../guide/bot-owner.md)，再安装需要的 [插件](../../guide/install-plugins.md)。
4. 上线前走查 [安装验收 Checklist](ga-install-checklist.md)。

## 其他安装路径

- 希望由 Compose 同时管理 Bot、PostgreSQL 和控制台时，使用 [Docker 部署](../deploy/docker.md)。宿主机不需要安装 Python、`uv` 或 PostgreSQL。
- 需要修改本体、运行测试或提交 PR 时，使用 [源码安装](../../guide/install-source.md)。

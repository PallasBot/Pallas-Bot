# 源码安装

想自己部署牛牛，又想改代码或参与开发，可以走源码安装。备好 `git`、Python 3.12+ 和一台能一直开着的电脑或服务器，连上 PostgreSQL 后就能看到网页控制台。只想把牛牛养起来？可以先看 [快速开始](quickstart.md)，挑个省事的办法。

尚未安装 Python、`uv` 或 PostgreSQL 时，先完成 [环境准备](prepare-environment.md)。

## 1. 获得可运行的源码目录

部署稳定版请指定 `main`。仓库默认分支 `dev` 包含尚未发布的改动，适合参与开发或测试。

```bash
git clone --branch main https://github.com/PallasBot/Pallas-Bot.git
cd Pallas-Bot
```

进入目录后，能看到 `pyproject.toml` 和 `config/pallas.example.toml`，说明位置正确。

## 2. 安装项目依赖

```bash
uv run pallas sync
```

命令完成且未报错后，依赖已就绪。

::: details 可选：环境自检
```bash
uv run pallas doctor
```

还没有 `pallas.toml` 时，doctor 提示缺配置是正常的，下一步补上即可。
:::

## 3. 准备可连接的 PostgreSQL 数据库

需要一个**空库**，首次启动时会自动建表。下面两种方式任选其一。

::: details 推荐：Docker 起库
::: code-group

```bash
docker run -d --name pallas-pg \
  -e POSTGRES_USER=pallas \
  -e POSTGRES_PASSWORD=pallas \
  -e POSTGRES_DB=PallasBot \
  -p 5432:5432 \
  postgres:16-alpine

docker exec pallas-pg pg_isready
# 回复类似 accepting connections 即可
```

```powershell [Windows PowerShell]
docker run -d --name pallas-pg `
  -e POSTGRES_USER=pallas `
  -e POSTGRES_PASSWORD=pallas `
  -e POSTGRES_DB=PallasBot `
  -p 5432:5432 `
  postgres:16-alpine

docker exec pallas-pg pg_isready
```

:::

`pg_isready` 回复类似 `accepting connections`，说明数据库可以使用。
:::

::: details 备选：本机安装 PostgreSQL

- Windows 使用 [PostgreSQL Windows 安装包](https://www.postgresql.org/download/windows/)。
- Linux / macOS 使用 [PostgreSQL 官方下载](https://www.postgresql.org/download/)。

建一个空库（示例名 `PallasBot`），账号能建表即可。权限说明见 [deploy/pg](https://github.com/PallasBot/Pallas-Bot/blob/main/deploy/pg/README.md)。
:::

::: details 可选：自动建库
在 `[bootstrap.postgres]` 加 `auto_create_db = true`（账号需有 `CREATEDB`）。上面 Docker 方式已经建好库时不必开。
:::

## 4. 生成并填写启动配置

复制一份配置：

::: code-group

```bash [Linux / macOS]
cp config/pallas.example.toml config/pallas.toml
```

```powershell [Windows]
copy config\pallas.example.toml config\pallas.toml
```

:::

编辑 `config/pallas.toml`，至少让以下配置与上一步创建的数据库一致：

```toml
[bootstrap]
host = "0.0.0.0"          # 仅本机可写 127.0.0.1
port = 8088
superusers = ["你的QQ号"]
db_backend = "postgresql"

[bootstrap.postgres]
host = "127.0.0.1"
port = 5432
user = "pallas"
password = "pallas"
db = "PallasBot"
```

::: warning 注意：配置勿提交
`pallas.toml` 已在 `.gitignore`，**不要**提交到公开仓库。
:::

配置保存后，Bot 已知道监听地址、超级用户和数据库位置。

## 5. 启动 Bot 并打开网页控制台

```bash
uv run pallas
```

这等价于 `uv run pallas run unified`。第一次运行会自动建表，日志里也会出现网页控制台的初始密钥，这是正常现象。

- 日志里没有反复出现数据库 `connection refused`，并且已经打印**控制台初始密钥**，就说明启动成功了。密钥文件也保存在 `data/pallas_console/`。
- 在本机浏览器打开 `http://127.0.0.1:8088/pallas/`，用这把密钥登录。

::: warning 部署到服务器时
不要把 `8088` 直接开放给所有人。先看[安全访问与登录](quickstart.md#安全访问与登录)，按本机、内网或远程管理选择访问方式。
:::

## 接下来：登录控制台并连接 QQ

先阅读 [网页控制台](web-console.md) 登录控制台，再按 [连接 QQ](connect-qq.md) 让牛牛上线。首次登录使用启动日志里的密钥，不是协议端令牌。

# 准备 Python、uv 与 PostgreSQL

想走 Release 部署包或源码安装，需要先在这台机器上备好 `uv`、Python 3.12 和 PostgreSQL。用 [Docker 部署](/maintainer/deploy/docker) 的话，Compose 会把 Bot 和数据库一起管起来，直接照 Docker 文档做就行。

照着下面做完，你会得到可用的 `uv`、Python 3.12，以及一份能填进 `pallas.toml` 的 PostgreSQL 连接信息。

## 1. 安装 uv 与 Python 3.12

`uv` 同时管理 Python 版本和项目依赖。安装后由它准备 Python 3.12：

::: code-group

```bash [Linux / macOS]
curl -LsSf https://astral.sh/uv/install.sh | sh
uv python install 3.12
```

```powershell [Windows PowerShell]
irm https://astral.sh/uv/install.ps1 | iex
uv python install 3.12
```

:::

安装脚本完成后，若终端提示找不到 `uv`，重新打开一个终端再执行 `uv --version`。

## Python 依赖镜像源

`uv` 下载依赖较慢或无法连接 PyPI 时，可为单次命令指定兼容 PEP 503 的索引地址：

```bash
UV_DEFAULT_INDEX=https://<你的 Python 包索引>/simple uv sync
```

需要持续使用时，将 `UV_DEFAULT_INDEX` 写入当前用户的 shell 环境或系统守护服务环境。镜像站需自行确认可信度、同步完整性与可用性。

## 2. 准备 PostgreSQL

Release 与源码路径需要一个可连接的 PostgreSQL。可选择以下任一方式：

- **本机 Docker 数据库**：已安装 Docker 时，按 [源码安装：Docker 起库](install-source.md#_3-准备可连接的-postgresql-数据库) 执行命令。
- **本机 PostgreSQL**：使用 [Windows 安装包](https://www.postgresql.org/download/windows/)、[macOS 安装包](https://www.postgresql.org/download/macosx/) 或 [Linux 发行版说明](https://www.postgresql.org/download/linux/) 安装后，新建空数据库 `PallasBot`。
- **托管 PostgreSQL**：使用服务商提供的主机、端口、用户、密码和数据库名。

应用账号需要能连接目标库并建表；数据库名可使用 `PallasBot`，也可使用其他名称，只需与 `pallas.toml` 保持一致。

## 3. 记录连接信息

后续填写 `config/pallas.toml` 时需要以下值：

```toml
[bootstrap.postgres]
host = "127.0.0.1"
port = 5432
user = "pallas"
password = "pallas"
db = "PallasBot"
```

本机 Docker 数据库使用上面的默认值即可。托管或已有数据库时，替换为实际连接信息。

## 下一步

- 不使用 Docker：继续 [Release 部署包安装](/maintainer/install/bot) 或 [源码安装](install-source.md)。
- 使用 Docker：直接进入 [Docker 部署](/maintainer/deploy/docker)。

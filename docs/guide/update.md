# 更新 Pallas-Bot

已经跑起来的牛牛，按当前部署方式更新到新版本。Docker 容器只支持正式 Release，不支持 Git 分支或 Commit 更新。

## 更新前确认备份覆盖业务库

应用目录和数据库不是同一份备份。默认 Compose 把应用数据放在 `./pallas-bot/data`，把 PostgreSQL 放在 `./postgres/data`；外置数据库则可能在另一台主机。先核对当前生效的数据库后端、实例和库名。

- **已有备份**：确认它覆盖当前业务库、时间符合可接受的数据损失范围，并能在隔离环境恢复。仅有文件或校验通过，不代表数据库能恢复。
- **还没有可恢复备份**：先保存 `config/`、应用 `data/`（Docker 下在 `./pallas-bot/`）、本地插件和独立协议端数据，再从 **控制台 → 数据库 → 数据库备份** 导出业务库。也可按 [FAQ 的备份入口](../FAQ.md#如何备份数据库) 使用 CLI。不要在线复制正在写入的 PostgreSQL 数据目录作为备份。
- **确认是空库**：记录数据库实例、库名和空库状态，仍备份配置和应用目录。不确定是不是空库就先备份。

先把备份恢复到**隔离、为空且与生产不同的目标**。恢复前再次核对主机、端口和库名；不要对生产库试跑。校验清单后，用隔离实例检查代表性记录及应用读写，通过后再更新。更新后若迁移失败、数据不符或关键功能异常，暂停写入并保留故障现场；按[运维升级与回退](/maintainer/deploy/upgrade#升级失败时回退)用匹配的版本和经验证的备份回退。

本地定制放在 `local/plugins/`，不要直接修改已跟踪的源码文件，以免拉取上游时冲突。

## 选择更新方式

| 你的部署方式 | 推荐方式 | 适用场景 |
| --- | --- | --- |
| Docker Compose | 控制台 Release 更新或[更新 Docker 镜像](#docker-compose) | 临时更新当前容器，或持久更新镜像 |
| Release 部署包或源码目录，想由 Bot 处理 | [控制台或命令更新](#控制台或命令更新) | 想更新 Bot 或 WebUI，且当前实例可正常运行 |
| 源码目录，想自行控制过程 | [手动更新源码](#手动更新源码) | 需要先检查变更、处理定制或维护开发分支 |
| 源码 Release 部署，接受定时升级 | [Bot 自动更新](#bot-自动更新) | 希望按计划检查并应用上游更新 |

更新完成后，通过原有受限访问路径打开 `/pallas/api/health`，再登录控制台确认页面不是旧版本。官方插件需要时在**插件商店**单独更新。

## Docker Compose

在保存 `docker-compose.yml` 和 `pallas-bot/` 的部署目录执行持久更新脚本（快速开始已放入 `update.sh`，Windows 为 `update.ps1`）：

```bash
bash update.sh
```

脚本会拉取 `pallasbot` 镜像、重建受影响的服务并等待健康检查。旧部署可从 [Docker 部署 · 持久更新与自动更新](/maintainer/deploy/docker#持久更新与自动更新) 下载脚本。也可手动执行：

```bash
docker compose --env-file ./pallas-bot/config/compose.env pull pallasbot
docker compose --env-file ./pallas-bot/config/compose.env up -d
docker compose --env-file ./pallas-bot/config/compose.env ps
```

这是 Docker 的持久更新方式。重建后运行版本与新镜像一致；挂载的 `config/`、`data/` 与 `local/plugins/` 会保留。`docker compose ps` 中 `pallasbot` 显示 `healthy` 后再使用控制台；自动更新可用 `bash update.sh --install-auto` 或 `.\update.ps1 -InstallAuto`，详见 [Docker 部署](/maintainer/deploy/docker#持久更新与自动更新)。

Docker 用户也可在控制台“更新”选择正式 Release。Bot 会下载官方 `pallas-bot-<tag>.tar.gz` 并覆盖当前容器内代码：`docker compose restart` 后仍保留，但 `docker compose up -d` 重建容器后会恢复为镜像版本。控制台会同时显示运行版和镜像版。需要长期保留时仍应拉取对应新镜像并重建。

## 控制台或命令更新

此方式适用于带 `.git` 的源码部署、官方部署包，以及 Docker 的 Release 覆盖更新。Docker 下不会显示 Commit、分支或 force/reset 操作。

1. 在控制台打开**更新**，先检查当前版本和部署模式。
2. 选择**应用 Bot 更新**，并按需更新 WebUI。Bot 会在更新后安排重启；若页面提示无法安排重启，按你的 systemd 或启动脚本手动重启。
3. 不方便打开控制台时，在仓库根目录运行：

```bash
uv run pallas update bot --restart
uv run pallas update webui
```

也可以一次执行：

```bash
uv run pallas maintenance run --update-bot --update-webui
```

两条命令分别更新当前 Git 跟踪的 Bot 版本和 Release 中的 WebUI `dist.zip`，互不强制绑定。不要添加 `--dev`，除非此机器还需要安装测试等开发依赖。

## 手动更新源码

在 Pallas-Bot 仓库根目录执行：

```bash
git pull --ff-only
uv sync
uv run pallas update webui
```

随后按当前部署方式重启 Bot：systemd 部署使用 `systemctl restart pallas-bot`；手工启动时重新运行 `uv run pallas`。仍在运行旧版分片的站点须先按[手动迁移说明](/maintainer/deploy/single-process#从旧分片部署迁移-手动)在旧版停服、禁用自动拉起并完整备份，升级后手动核对配置与协议端 WS 地址。若 `git pull` 提示本地改动，先迁走定制或自行处理冲突，不要强制覆盖。

若你固定在某个 Release tag，使用控制台的更新按钮或选择目标 tag 后再同步依赖；完整的 tag、分支和定制策略见[升级与站点定制](/maintainer/deploy/upgrade)。

## Bot 自动更新

自动更新由已运行的 Bot 按控制台设置的时间表检查更新并应用。Docker 下它更新当前容器内容，不会拉取或重建镜像；需要持久自动更新时，改用宿主机侧的 `update.sh --install-auto` / `update.ps1 -InstallAuto`。

在控制台**更新**中开启 Bot 自动更新，并选择更新轨道：

| 更新轨道 | 可自动应用的部署 |
| --- | --- |
| Release | 干净的 Release tag 源码目录、官方部署包或 Docker 当前容器 |
| 分支 | 可访问 Git 的非 Docker 源码目录 |

也可由超管私聊 Bot 执行 `牛牛更新 自动 bot 开` 或 `牛牛更新 自动 bot 关`。WebUI 自动更新是独立开关，Bot 更新不会强制替换当前 WebUI。启用自动更新前先确认备份及隔离恢复验证可以持续执行，再确认本地定制已移到 `local/plugins/`，并启用通知，以便在更新完成后收到结果。

需要立即更新时，仍使用控制台的**应用 Bot 更新**或上面的 CLI 命令。WebUI 与插件更新是独立能力，在 Docker 下同样可用。自动更新检查和失败排查见[升级与站点定制](/maintainer/deploy/upgrade)。


### 更新网络与镜像

在控制台的更新页面打开「网络与镜像」，可选择跟随 Bot 或 CLI 的运行环境代理、直连，或自定义 HTTP(S)/SOCKS5 出站代理（含端口，暂不支持账号密码）。点击「测试连接」检查 GitHub API 后保存。设置保存在服务端，CLI、控制台和自动更新共用。镜像源仍用于改写 GitHub 下载地址，失败切换遵循相同出站代理设置。

此设置只影响 Bot 和 WebUI 的版本检查、Git HTTP(S) 更新和 Release 资产下载，不改变操作系统代理，也不影响聊天、AI、数据库、插件安装、SSH Git、Docker 镜像拉取或 uv/PyPI 依赖下载。

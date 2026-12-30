# 使用 Docker 部署

本页用 Docker Compose 一起启动 Bot、PostgreSQL 和网页控制台。镜像里已经带了代码，本机只要准备 compose 文件和配置，适合不改代码、想省去 Python 环境配置的部署。

::: warning 无需 clone 整仓
镜像内已包含代码，**不要** `git clone` Pallas-Bot 仓库；本机只需要 compose 文件和配置。
:::

先确认 Docker 可用：

```bash
docker compose version
```

看到版本信息后，可以继续部署。

## 快速开始

准备一个**空的部署目录**。初始化脚本会询问你的 QQ 号（超级用户），自动生成随机数据库密码、最小配置、数据目录和更新脚本，然后拉取镜像、启动服务并等待健康检查；首次登录密钥会打印在结尾。

::: code-group

```bash [Linux / macOS / WSL / Git Bash]
mkdir -p ~/pallas-deploy && cd ~/pallas-deploy
curl -fsSL -o quickstart.sh https://raw.githubusercontent.com/PallasBot/Pallas-Bot/main/deploy/docker/quickstart.sh
bash quickstart.sh
```

```powershell [Windows PowerShell]
New-Item -ItemType Directory -Force -Path pallas-deploy | Out-Null
Set-Location pallas-deploy
Invoke-WebRequest -UseBasicParsing "https://raw.githubusercontent.com/PallasBot/Pallas-Bot/main/deploy/docker/quickstart.ps1" -OutFile quickstart.ps1
powershell -ExecutionPolicy Bypass -File .\quickstart.ps1
```

:::

脚本默认只把控制台和 OneBot 入口发布到宿主机 **`127.0.0.1:8088`**，不会暴露到公网。常用选项：

- Linux/macOS：`bash quickstart.sh --superusers 123456789` 非交互指定超管；`--port 18088` 更换宿主机端口；`--bind-host 0.0.0.0` 允许跨主机协议端访问；`--auto-update` 部署完成后安装每天 04:00 的自动更新；`--no-start` 只生成配置不启动。
- Windows：对应 `-Superusers`、`-Port`、`-BindHost`、`-AutoUpdate`、`-NoStart`。

脚本拒绝覆盖已有配置。升级已有部署时，在部署目录执行下面「日常命令」中的 `pull` 和 `up -d` 即可。

::: details 手动准备配置（不使用脚本）
1. 创建 `pallas-bot/config`、`pallas-bot/data`、`pallas-bot/resource/voices` 和 `pallas-bot/local/plugins`，下载仓库的 `docker-compose.yml`、`config/compose.env.example` 和 `config/pallas.example.toml`，分别放到 `docker-compose.yml`、`pallas-bot/config/compose.env`、`pallas-bot/config/pallas.toml`。
2. 在 `compose.env` 中填写随机 `PG_PASSWORD`（例如 `openssl rand -hex 16`），按需修改 `BOT_BIND_HOST` / `BOT_PORT`。Compose 会把 `PG_*` 注入 Bot、work 和 PostgreSQL，**`pallas.toml` 不需要再写 `[bootstrap.postgres]`**；如果使用示例文件，请删除该段或保持与 `compose.env` 一致。
3. 编辑 `pallas.toml` 的 `[bootstrap]`：`host = "0.0.0.0"`、`port = 8088`、`superusers = ["你的QQ号"]`、`db_backend = "postgresql"`。
4. 确保 `pallas.toml` 是文件而非目录，然后启动并检查健康状态：

```bash
docker compose --env-file ./pallas-bot/config/compose.env up -d
docker compose --env-file ./pallas-bot/config/compose.env ps
curl -fsS http://127.0.0.1:8088/pallas/api/health
```
:::

## 登录控制台并连接 QQ

浏览器打开脚本给出的控制台地址（默认 `http://127.0.0.1:8088/pallas/`），使用首次登录密钥登录，并立刻在「偏好 → 控制台访问」修改密钥。若错过脚本输出，可执行：

```bash
docker compose --env-file ./pallas-bot/config/compose.env exec -T pallasbot cat /app/data/pallas_console/default_login_password.txt
```

修改过密钥后该文件会被移除，请使用新密钥。登录后按 [网页控制台](/guide/web-console) 完成首次设置，再让自备的 OneBot V11 协议端反向连接 `ws://127.0.0.1:8088/onebot/v11/ws`；协议端在另一台主机时，将 `BOT_BIND_HOST` 改为 `0.0.0.0` 并限制防火墙来源。部署在远程服务器时，先看[远程管理](../../guide/quickstart.md#远程管理)中的 SSH 隧道方式。

配置完成后，在群里发 **牛牛帮助**，应能收到帮助图；完整步骤见 [连接 QQ](/guide/connect-qq)。

## 日常命令

```bash
docker compose --env-file ./pallas-bot/config/compose.env ps
docker compose --env-file ./pallas-bot/config/compose.env logs -f pallasbot
docker compose --env-file ./pallas-bot/config/compose.env restart pallasbot
docker compose --env-file ./pallas-bot/config/compose.env pull
docker compose --env-file ./pallas-bot/config/compose.env up -d
docker compose --env-file ./pallas-bot/config/compose.env down
```

`ps` 中 `pallasbot` 和 `pallasbot_postgres` 显示 `healthy` 表示服务与数据库都已就绪。控制台更新页会显示运行版、镜像版和容器覆盖提示；控制台内更新只覆盖当前容器，重建容器后会恢复为镜像版本。持久升级使用下面的更新脚本。

## 持久更新与自动更新

快速开始会在部署目录放置 `update.sh`（Windows 为 `update.ps1`）。它会在宿主机拉取 `pallasbot` 镜像并通过 Compose 重建受影响的服务，等待 Bot 健康检查，保留配置、数据与本地插件，同时清除容器内的覆盖版本：

```bash
bash update.sh
```

```powershell
.\update.ps1
```

已有旧部署可单独下载更新脚本后放到部署目录：

```bash
curl -fsSL -o update.sh https://raw.githubusercontent.com/PallasBot/Pallas-Bot/main/deploy/docker/update.sh
chmod +x update.sh
```

Windows 可下载 [`update.ps1`](https://raw.githubusercontent.com/PallasBot/Pallas-Bot/main/deploy/docker/update.ps1)。

### 定时自动更新

在宿主机侧安装每日任务，不向 Bot 容器挂载 `docker.sock`：

```bash
# Linux / macOS：写入当前用户 crontab，默认每天 04:00
bash update.sh --install-auto
bash update.sh --install-auto --time 04:30
bash update.sh --uninstall-auto
```

```powershell
# Windows：创建当前用户的计划任务，默认每天 04:00
.\update.ps1 -InstallAuto
.\update.ps1 -InstallAuto -Time "04:30"
.\update.ps1 -UninstallAuto
```

- 自动更新只拉取 `pallasbot` 服务镜像；默认 `:latest` 会跟随最新正式版。若在 `compose.env` 固定了 `PALLAS_BOT_IMAGE` 的版本 tag 或 digest，需要先修改 tag，脚本不会跨 tag 升级。
- 任务运行时宿主机需开机且 Docker 正在运行；Windows 计划任务使用当前登录用户，需保持 Docker Desktop 已启动。
- 自动更新不代替备份。开启前按[更新前确认备份覆盖业务库](../../guide/update.md#更新前确认备份覆盖业务库)配置可恢复的数据库备份；Linux/macOS 的 cron 日志在部署目录的 `update.log`，Windows 可在任务计划程序查看运行结果。
- 控制台的“Bot 自动更新”仍只覆盖容器内的当前版本，不拉取镜像；需要持久自动更新请使用本节脚本。

## 下载慢与镜像源

先按失败对象选择配置；下面三类来源互不替代。

### 拉取 Docker 镜像

`docker pull` 或 `docker compose pull` 访问 Docker Hub 失败时，可为宿主机 Docker daemon 配置 Registry mirror。Linux 通常编辑 `/etc/docker/daemon.json`，将 `https://<你的 Docker Registry mirror>` 合并到已有 JSON，不要覆盖其他 daemon 配置：

```json
{
  "registry-mirrors": ["https://<你的 Docker Registry mirror>"]
}
```

保存后重启并验证；Docker Desktop 用户在设置页的 Docker Engine 中修改同一字段：

```bash
sudo systemctl restart docker
docker info --format '{{json .RegistryConfig.Mirrors}}'
```

如果镜像服务要求使用完整代理地址，而不是 daemon mirror，可在 `pallas-bot/config/compose.env` 覆盖 Compose 镜像：

```dotenv
PALLAS_BOT_IMAGE=<Registry>/pallasbot/pallas-bot:latest
POSTGRES_IMAGE=<Registry>/library/postgres:16-alpine
MONGO_IMAGE=<Registry>/library/mongo:8.0.10-noble
REDIS_IMAGE=<Registry>/library/redis:7-alpine
OLLAMA_IMAGE=<Registry>/ollama/ollama:latest
```

不同服务的路径规则由 Registry 提供方决定。启动前检查 Compose 最终采用的地址：

```bash
docker compose --env-file ./pallas-bot/config/compose.env config --images
```

### 自建 Bot 镜像与 Python 依赖

本地构建时，`BASE_IMAGE` 替换 Dockerfile 的 Python 基础镜像，`UV_DEFAULT_INDEX` 指定安装 uv 和项目依赖所用的 Python 包索引：

```bash
docker build \
  --build-arg BASE_IMAGE=<Registry>/library/python:3.12-slim \
  --build-arg UV_DEFAULT_INDEX=https://<你的 Python 包索引>/simple \
  -t pallasbot:local .
```

运行中的 Bot / work 容器安装插件时也会读取 `compose.env` 的 `UV_DEFAULT_INDEX`；不设置则使用 `https://pypi.org/simple`。直接使用 pip 时另配 `PIP_INDEX_URL`。

### WebUI Git 镜像源

Bot 启动后可在控制台的 **更新 → 镜像源** 或 **插件商店 → 镜像源** 设置首选 Git 镜像、分目标覆盖并测试连通性。它用于 Bot/WebUI 更新、GitHub Release、Git clone 和插件资源下载。

该配置**不影响** `docker pull`、Dockerfile 基础镜像或 uv/PyPI 依赖下载；这些仍使用上面对应的 Docker 与 Python 配置。

### 「牛牛帮助」只出 Pillow 版

新版官方镜像内置 Chromium（`amd64` 使用 Playwright Chromium，`arm64` 使用 Debian 原生 Chromium）、运行库和中文字体，默认使用 HTML，不需要在容器启动后下载浏览器；启动时若未显式指定浏览器路径，也会在 revision 变更或 `arm64` 场景下自动复用镜像内已安装的 Chromium。旧镜像请拉取更新并重建容器；仅 `restart` 或仅容器内更新 Bot 不会更换底层镜像。自建镜像访问 Chromium 下载站失败时，可在构建时用 `--build-arg PLAYWRIGHT_DOWNLOAD_HOST=...` 指定可信的 Playwright 下载镜像。

若仍回退 Pillow，先确认「牛牛帮助」插件选中 HTML，再查看 Bot 日志中 `HTML help menu rendering failed; falling back to Pillow` 后的异常。不要把整个宿主机 `resource/` 挂到 `/app/resource`，以免盖住镜像内的素材。

### 镜像内置运维工具

官方 Bot 镜像内置 PostgreSQL 16 客户端（`psql`、`pg_isready`、`pg_dump`、`pg_restore`），用于默认 PostgreSQL 16 部署的控制台备份与恢复。如果外接其他主版本的 PostgreSQL，请使用与服务端主版本匹配的客户端。MongoDB 的备份工具不包含在内。

镜像也带 Git 和 FFmpeg，可供社区插件安装和需要本地音频处理的功能使用。镜像仍不带 Bot 源码的 `.git` 工作副本；Git 不会改变 Bot 镜像的升级方式。唱歌、TTS 等仍按需部署独立 AI Runtime。自建镜像如需使用镜像源，还可通过 `--build-arg POSTGRES_CLIENT_IMAGE=...` 指定可信镜像源中的 `postgres:16-trixie`。

## 容器内更新与 Docker 权限

控制台可以更新 Bot 正式 Release、WebUI 和插件。Bot Release 会覆盖当前容器，普通 `docker compose restart` 不会丢失；容器重建后会恢复为镜像版本。持久更新请使用上面的 `update.sh` / `update.ps1`（或手动 `pull` + `up -d`）。

官方镜像默认包含 Docker CLI。新部署无需挂载 `/var/run/docker.sock`；若仍按 `docker-compose.yml` 注释挂载，该 socket 接近宿主机 root 权限，不用于管理 Bot 自身、AI、数据库、Redis 或 Ollama。自建镜像可用 `--build-arg INSTALL_DOCKER_CLI=0` 移除 CLI。

AI Runtime、Redis、Ollama 和数据库始终由 Compose 或外部运维负责。控制台不会因为拥有 Docker socket 而创建、更新或重建这些服务。

## 媒体全栈（NVIDIA GPU，可选独立模板）

### 已有 Docker Redis，怎么让媒体服务连接？

- **AI 在宿主机运行**：确认 Redis 已将端口发布到宿主机回环地址。在 AI 仓 `.env` 设置 `REDIS_URL`，使用实际映射端口、凭据和分配给媒体服务的数据库。仅在容器网络内开放的端口无法直接通过宿主机回环地址访问。
- **AI 也在容器中运行**：让 API 和各 Worker 使用同一 Redis 连接。若在同一 Compose 网络，使用 Redis 服务名和容器端口；`127.0.0.1` 指向 AI 容器自身。

仅配置 Bot 的 Redis 连接不会自动配置 AI。复用实例前先核对队列和数据隔离，避免与其他服务共用键空间。无需向公网开放 Redis。外部实例由部署方启停，停止媒体服务不会停止该容器。

### 使用独立模板

只需 Bot 与控制台时，继续使用根目录默认 Compose。需要唱歌、牛牛说、点歌等媒体能力时，另用 [docker-compose.media.yml](https://github.com/PallasBot/Pallas-Bot/blob/main/docker-compose.media.yml)，无需叠加默认 Compose。

- 模板使用 Linux amd64、NVIDIA GPU 和 NVIDIA Container Toolkit，AI 镜像为官方 CUDA 12.8 构建；目前不提供经验证的 CPU-only/slim 镜像。
- Bot 镜像须包含对应媒体任务接口及后台 work 辅进程。当前公开的旧 Bot 镜像早于新媒体任务接口，不作为完整观测验收版本；请使用含这些接口的兼容正式版本或自行构建的测试镜像。
- 独立运行 API、media 队列和 fast 队列。不会自动启用 Bot LLM 对话、安装 Ollama 或下载遗留 chat 权重。

### 1. 准备独立目录

使用全新目录，避免与已有 Bot/数据库混用。在 Linux 或具备上述 GPU 条件的 WSL2 环境执行（非 macOS 原生 GPU 部署）：

```bash
mkdir -p ~/pallas-media-deploy
cd ~/pallas-media-deploy
mkdir -p pallas-bot/{config,data,local/plugins,resource/voices} \
         pallas-bot-ai/{resource/sing,resource/music,data,logs}
BASE=https://raw.githubusercontent.com/PallasBot/Pallas-Bot/main
AI_BASE=https://raw.githubusercontent.com/PallasBot/Pallas-Bot-AI/ce7863a88310d82cf9cd96a2a2dac4ea3bd423f2
curl -fsSL -o docker-compose.media.yml "$BASE/docker-compose.media.yml"
curl -fsSL -o pallas-bot/config/pallas.toml "$BASE/config/pallas.example.toml"
curl -fsSL -o pallas-bot/config/compose.media.env "$BASE/config/compose.media.env.example"
curl -fsSL -o pallas-bot-ai/resource/sing/registry.yaml "$AI_BASE/resource/sing/registry.yaml"
chmod 600 pallas-bot/config/compose.media.env pallas-bot/config/pallas.toml
```

镜像与歌声 backend registry 的版本需对应。历史镜像的资源目录并未内置 registry，而挂载本地 resource 后也不会自动补齐，因此唱歌部署必须准备该配置。

### 2. 设置镜像、地址与密钥

编辑 `pallas-bot/config/compose.media.env`：

- `PALLAS_BOT_IMAGE` 填兼容镜像 tag 或 digest（生产建议固定 digest）；模板没有可用的默认 Bot 镜像承诺。
- `PALLAS_AI_IMAGE` 已固定到已发布的官方 CUDA amd64 manifest digest。升级时同时核对 registry、API、插件及 worker 兼容性。
- 分别生成两个独立随机值（例如各执行一次 `openssl rand -hex 32`），填入 `PALLAS_AI_API_TOKEN` 与 `PG_PASSWORD`，不要提交或分享密钥。
- `MEDIA_ASSETS` 默认准备唱歌与牛牛说所需素材，只需牛牛说时可设为 `tts`。点歌/播放还需要对应音乐会话或已有素材。
- 默认只在宿主机 `127.0.0.1:8088` 发布 Bot；AI、Redis、PG 都不发布宿主机端口。容器内 Bot 固定使用 8088，AI 使用 9099。远程管理优先用 SSH 隧道或经过认证的 TLS 反向代理。

将上文 `pallas.toml` 的 `[bootstrap]` 与 `[bootstrap.postgres]` 配置补齐，保持 `host=postgres`、PG 用户、密码及库名与环境文件一致。此模板将同一随机 Bearer 注入 AI API、Bot 回调及 TTS 客户端，并仅在不存在时创建控制台 AI 扩展连接配置；如果已有持久配置，请核对其地址 `http://pallasbot-ai:9099` 与 Bearer，不会覆盖已有文件。

### 3. 检查编排、准备资产并启动

```bash
docker compose -f docker-compose.media.yml --env-file pallas-bot/config/compose.media.env config --quiet
docker compose -f docker-compose.media.yml --env-file pallas-bot/config/compose.media.env config --images

# 显式准备所选素材，不随 up 自动下载。
docker compose -f docker-compose.media.yml --env-file pallas-bot/config/compose.media.env \
  --profile prepare-media run --rm --no-deps media-prepare

docker compose -f docker-compose.media.yml --env-file pallas-bot/config/compose.media.env up -d
docker compose -f docker-compose.media.yml --env-file pallas-bot/config/compose.media.env ps
curl -fsS http://127.0.0.1:8088/pallas/api/health
```

资产初始化沿用当前 AI 仓库的官方模型地址，可能需要较长下载时间和磁盘空间；目前无独立固定校验和及断点续传承诺。若提示缺少文件，检查资源和下载日志后重试，不要直接删除数据目录。健康检查与文件存在仅表示基础服务/素材可访问，并不等同于真实 GPU 推理或发送成功。

### 4. 接入与验收

登录控制台，安装并启用官方媒体扩展，按实际需要配置音色、点歌服务及音乐会话。Bot 和后台 work 辅进程共享容器、插件环境及回调 loopback，安装后通过 `docker compose -f docker-compose.media.yml --env-file pallas-bot/config/compose.media.env restart pallasbot` 一并重启。没有自动安装插件，亦没有自动启用 LLM。

查看 API、快任务与媒体任务的独立日志：

```bash
docker compose -f docker-compose.media.yml --env-file pallas-bot/config/compose.media.env logs pallasbot-ai fast-worker media-worker
docker compose -f docker-compose.media.yml --env-file pallas-bot/config/compose.media.env exec -T pallasbot-ai curl -fsS http://127.0.0.1:9099/health
```

确认 worker 健康、控制台媒体服务连接成功、所需素材已就绪，再通过已连接的测试账号实际验证牛牛说、唱歌及点歌，并在兼容控制台的「任务 → 媒体任务」核对提交、进度、回调与送达。不同 AI 镜像版本支持的阶段事件可能不同；没有阶段数据时不要误认任务完成。当前模板已核对上游镜像构建、命令及配置，但并未代替实际 GPU/插件安装和真实任务验收。

### 5. 更新与外部服务

保留 Bot 配置/数据/本地插件、AI 素材/数据/日志及 PG、Redis 数据卷；升级前备份。不要使用 `down -v` 清除卷。镜像重建后应复核在容器内动态安装的插件依赖，必要时补装。

模板无 Docker socket，AI 与 Redis 仅经 Compose 内部网络通信；凭据会出现在 Docker 管理员可读取的容器配置里，请限制宿主访问。不要公开完整 `docker compose config` 输出，因为包含实际密钥。

若不具备 NVIDIA GPU，可继续使用默认 Bot 模板并连接你已经独立部署、验证过的兼容媒体服务；在控制台填写实际可达地址与 Bearer，同时让该服务的回调可到达 Bot。Docker 内的 127.0.0.1 指当前容器，不能直接用于另一台服务。此模式不代表当前官方 AI Docker 镜像支持 CPU，也不要求安装 Ollama。

::: details 备选：MongoDB（3.x 升级沿用）
`pallas.toml` 设 `db_backend = "mongodb"` 并填写 `[bootstrap.mongo]`，然后：

```bash
docker compose --env-file ./pallas-bot/config/compose.env --profile mongo up -d
```

根目录 compose 默认只起 PostgreSQL；Mongo 需显式加 `--profile mongo`。MongoDB 只在 Compose 内部网络访问，不向宿主机发布 `27017`；需要调试时执行 `docker compose --env-file ./pallas-bot/config/compose.env --profile mongo exec mongodb mongosh`。
:::

::: warning 备份与防火墙
- `./pallas-bot/data/` 是应用数据；`./postgres/data`（或 `./mongo/data`）是数据库持久化目录。不要把运行中的库目录直接复制当成可恢复备份；按[更新前的业务库检查](../../guide/update.md#更新前确认备份覆盖业务库)导出并验证恢复。
- 默认只把端口发布到宿主机 `127.0.0.1`。不要向公网直接开放 **8088**；需要跨主机协议端时再显式设置 `BOT_BIND_HOST=0.0.0.0`，并用防火墙只放行可信来源。见[控制台安全访问](../../guide/quickstart.md#安全访问与登录)。
:::

::: details 自建镜像与 extras
官方镜像偏单进程用途。自行 `docker build` 时可用 `--build-arg PALLAS_UV_EXTRAS=perf`（PG 驱动已在主依赖）。基础镜像与 Python 包索引参数见上方 [下载慢与镜像源](#下载慢与镜像源)。
:::

## 排障

::: details 排障：配置路径被建为目录
宿主机路径被建成了目录（旧版 Compose 或手动建错时会出现）。删掉错误目录后重新运行初始化脚本，或下载 `pallas.toml` 为**文件**再 `up`；新版 Compose 在文件缺失时会直接报错，不会悄悄创建目录。
:::

::: details 排障：数据库不存在
旧数据卷库名与当前 `PG_DB` 不一致。对齐库名，或清空 `./postgres/data` 后重建（会丢数据）。见 [FAQ](/FAQ)。
:::

::: details 排障：帮助图样式路径缺失
勿把空 `resource` 整目录挂到 `/app/resource`；只挂 `voices`（与官方 compose 一致）。
:::

::: details 排障：Compose 项目名缺失
仓库 compose 已设 `name: pallas-bot`。仍报错时用 `docker compose -p pallas-bot ...`，或避免特殊字符目录名。
:::


控制台「更新 → 网络与镜像」中的出站代理作用于容器内 Bot / WebUI 的 GitHub Release 下载与版本检查，不配置 Docker daemon 的镜像拉取代理。自定义地址使用容器可访问的代理地址；容器内的 localhost 并非宿主机。

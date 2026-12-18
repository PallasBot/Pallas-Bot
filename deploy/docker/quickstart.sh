#!/usr/bin/env bash
# Pallas-Bot Docker 首次部署助手：生成配置、随机数据库密码并启动 Compose。
set -euo pipefail

BASE="${PALLAS_DOCKER_RAW_BASE:-https://raw.githubusercontent.com/PallasBot/Pallas-Bot/main}"
COMPOSE_FILE="docker-compose.yml"
CONFIG_DIR="pallas-bot/config"
COMPOSE_ENV="$CONFIG_DIR/compose.env"
PALLAS_TOML="$CONFIG_DIR/pallas.toml"

SUPERUSERS="${PALLAS_SUPERUSERS:-}"
BIND_HOST="127.0.0.1"
BOT_PORT="8088"
START=1
AUTO_UPDATE=0

usage() {
  cat <<'EOF'
用法：bash quickstart.sh [选项]

在当前目录生成 Docker Compose 部署配置并启动 Pallas-Bot。

选项：
  --superusers QQ[,QQ...]  超级用户 QQ 号（多个用逗号分隔；不传则交互询问）
  --port PORT              宿主机控制台端口，默认 8088
  --bind-host ADDR         宿主机监听地址，默认 127.0.0.1（仅本机）
  --no-start               只生成配置，不拉取或启动容器
  --auto-update            部署完成后安装每天 04:00 的宿主机自动更新任务
  -h, --help               显示本帮助

示例：
  mkdir -p ~/pallas-deploy && cd ~/pallas-deploy
  curl -fsSL -o quickstart.sh https://raw.githubusercontent.com/PallasBot/Pallas-Bot/main/deploy/docker/quickstart.sh
  bash quickstart.sh
EOF
}

die() {
  printf '错误：%s\n' "$*" >&2
  exit 1
}

info() {
  printf '%s\n' "$*"
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --superusers)
      [ "$#" -ge 2 ] || die "--superusers 需要一个值"
      SUPERUSERS="$2"
      shift 2
      ;;
    --superusers=*)
      SUPERUSERS="${1#*=}"
      shift
      ;;
    --port)
      [ "$#" -ge 2 ] || die "--port 需要一个值"
      BOT_PORT="$2"
      shift 2
      ;;
    --port=*)
      BOT_PORT="${1#*=}"
      shift
      ;;
    --bind-host)
      [ "$#" -ge 2 ] || die "--bind-host 需要一个值"
      BIND_HOST="$2"
      shift 2
      ;;
    --bind-host=*)
      BIND_HOST="${1#*=}"
      shift
      ;;
    --no-start)
      START=0
      shift
      ;;
    --auto-update)
      AUTO_UPDATE=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      die "未知参数：$1（使用 --help 查看用法）"
      ;;
  esac
done

if [ -f ./bot.py ] && [ -f ./pyproject.toml ] && [ -d ./packages ]; then
  die "请在空的部署目录运行本脚本，不要在 Pallas-Bot 源码仓库根目录运行"
fi
if [ "$START" -eq 0 ] && [ "$AUTO_UPDATE" -eq 1 ]; then
  die "--auto-update 不能与 --no-start 同时使用"
fi

command -v docker >/dev/null 2>&1 || die "未找到 docker，请先安装 Docker Desktop 或 Docker Engine"
docker compose version >/dev/null 2>&1 || die "需要 Docker Compose v2（docker compose version 无法运行）"

if [ -d "$CONFIG_DIR/pallas.toml" ] || [ -d "$COMPOSE_ENV" ]; then
  die "检测到配置路径是目录而非文件，请先移除错误目录：$CONFIG_DIR"
fi
if [ -e "$PALLAS_TOML" ] || [ -e "$COMPOSE_ENV" ]; then
  die "检测到已有配置（$CONFIG_DIR），为避免覆盖数据库密码与超管，请勿重复初始化；升级请在原目录执行 bash update.sh（或 docker compose --env-file ./$COMPOSE_ENV pull && docker compose --env-file ./$COMPOSE_ENV up -d）"
fi

if [ -z "$SUPERUSERS" ]; then
  [ -t 0 ] || die "非交互环境请通过 --superusers 指定超级用户 QQ 号，例如 --superusers 123456789"
  while :; do
    printf '请输入你的 QQ 号（超级用户，多个用逗号分隔）：'
    IFS= read -r SUPERUSERS || true
    SUPERUSERS="$(printf '%s' "$SUPERUSERS" | tr -d '[:space:]')"
    if printf '%s' "$SUPERUSERS" | grep -Eq '^[0-9]{5,12}(,[0-9]{5,12})*$'; then
      break
    fi
    printf 'QQ 号格式不正确，请输入 5-12 位数字，多个用英文逗号分隔。\n' >&2
  done
fi
SUPERUSERS="$(printf '%s' "$SUPERUSERS" | tr -d '[:space:]')"
printf '%s' "$SUPERUSERS" | grep -Eq '^[0-9]{5,12}(,[0-9]{5,12})*$' \
  || die "超级用户 QQ 号格式不正确，应为 5-12 位数字，多个用英文逗号分隔"

BOT_PORT="$(printf '%s' "$BOT_PORT" | sed 's/^0*//')"
[ -n "$BOT_PORT" ] || BOT_PORT=0
case "$BOT_PORT" in
  *[!0-9]*|'') die "端口必须是 1-65535 的数字" ;;
esac
[ "$BOT_PORT" -ge 1 ] && [ "$BOT_PORT" -le 65535 ] || die "端口必须是 1-65535 的数字"

[ -n "$BIND_HOST" ] || die "监听地址不能为空"
case "$BIND_HOST" in
  *[!0-9A-Za-z._-]*) die "监听地址格式不正确：$BIND_HOST" ;;
esac

if [ "$START" -eq 1 ]; then
  docker info >/dev/null 2>&1 || die "Docker 未启动或当前用户无权访问 Docker daemon"
fi

generate_password() {
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -hex 16
  elif [ -r /dev/urandom ] && command -v od >/dev/null 2>&1; then
    od -An -N16 -tx1 /dev/urandom | tr -d ' \n'
  else
    die "无法生成随机密码，请安装 openssl 或提供 /dev/urandom"
  fi
}

DB_PASSWORD="$(generate_password)"
[ "${#DB_PASSWORD}" -ge 32 ] || die "生成数据库密码失败"

mkdir -p "$CONFIG_DIR" pallas-bot/data pallas-bot/resource/voices pallas-bot/local/plugins postgres/data

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd 2>/dev/null || true)"
TMP_COMPOSE="${COMPOSE_FILE}.tmp.$$"
if [ -n "$REPO_ROOT" ] && [ -f "$REPO_ROOT/docker-compose.yml" ] && [ -f "$REPO_ROOT/deploy/docker/quickstart.sh" ]; then
  cp "$REPO_ROOT/docker-compose.yml" "$TMP_COMPOSE"
else
  command -v curl >/dev/null 2>&1 || die "未找到 curl，无法下载 docker-compose.yml（也可手动部署）"
  if ! curl -fsSL "$BASE/docker-compose.yml" -o "$TMP_COMPOSE"; then
    rm -f "$TMP_COMPOSE"
    die "下载 docker-compose.yml 失败，请检查网络或镜像源"
  fi
fi
mv "$TMP_COMPOSE" "$COMPOSE_FILE"

UPDATE_SCRIPT="update.sh"
TMP_UPDATE="${UPDATE_SCRIPT}.tmp.$$"
if [ -n "$REPO_ROOT" ] && [ -f "$REPO_ROOT/deploy/docker/update.sh" ] && [ -f "$REPO_ROOT/deploy/docker/quickstart.sh" ]; then
  cp "$REPO_ROOT/deploy/docker/update.sh" "$TMP_UPDATE"
else
  command -v curl >/dev/null 2>&1 || die "未找到 curl，无法下载 update.sh"
  if ! curl -fsSL "$BASE/deploy/docker/update.sh" -o "$TMP_UPDATE"; then
    rm -f "$TMP_UPDATE"
    die "下载 update.sh 失败，请检查网络或镜像源"
  fi
fi
mv "$TMP_UPDATE" "$UPDATE_SCRIPT"
chmod 755 "$UPDATE_SCRIPT"

cat > "$COMPOSE_ENV" <<EOF
# 由 deploy/docker/quickstart.sh 生成；包含数据库密码，请勿分享或提交到 Git。
PG_USER=pallas
PG_PASSWORD=$DB_PASSWORD
PG_DB=PallasBot
BOT_BIND_HOST=$BIND_HOST
BOT_PORT=$BOT_PORT
EOF
chmod 600 "$COMPOSE_ENV"

SUPERUSER_TOML="$(printf '%s' "$SUPERUSERS" | sed 's/,/", "/g')"
cat > "$PALLAS_TOML" <<EOF
# 由 deploy/docker/quickstart.sh 生成；数据库连接由 compose.env 注入。
[bootstrap]
host = "0.0.0.0"
port = 8088
superusers = ["$SUPERUSER_TOML"]
db_backend = "postgresql"
EOF
chmod 600 "$PALLAS_TOML"

docker compose --env-file "./$COMPOSE_ENV" config --quiet \
  || die "生成的 Compose 配置校验失败，请检查 Docker 版本与目录内容"

if [ "$START" -eq 0 ]; then
  cat <<EOF
已生成部署配置：
  编排文件：./$COMPOSE_FILE
  Bot 配置：./$PALLAS_TOML
  编排环境：./$COMPOSE_ENV（权限 600）
  更新脚本：./$UPDATE_SCRIPT

启动命令：
  docker compose --env-file ./$COMPOSE_ENV up -d
EOF
  exit 0
fi

info "正在拉取镜像并启动服务，首次可能需要几分钟..."
if ! docker compose --env-file "./$COMPOSE_ENV" up -d; then
  docker compose --env-file "./$COMPOSE_ENV" logs --tail=60 pallasbot >&2 || true
  die "docker compose up 失败，请根据上方日志排查"
fi

info "等待 Bot 通过健康检查..."
WAIT_SECONDS=420
ELAPSED=0
STATUS=""
while [ "$ELAPSED" -lt "$WAIT_SECONDS" ]; do
  STATUS="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' pallasbot 2>/dev/null || true)"
  case "$STATUS" in
    healthy)
      break
      ;;
    unhealthy|exited|dead)
      docker compose --env-file "./$COMPOSE_ENV" logs --tail=80 pallasbot >&2 || true
      die "Bot 启动失败（容器状态：$STATUS）"
      ;;
  esac
  sleep 2
  ELAPSED=$((ELAPSED + 2))
done
if [ "$STATUS" != "healthy" ]; then
  docker compose --env-file "./$COMPOSE_ENV" logs --tail=80 pallasbot >&2 || true
  die "等待 Bot 健康检查超时（${WAIT_SECONDS}s），容器状态：${STATUS:-unknown}"
fi

CONSOLE_KEY="$(docker compose --env-file "./$COMPOSE_ENV" exec -T pallasbot sh -c 'cat /app/data/pallas_console/default_login_password.txt 2>/dev/null || true' 2>/dev/null | tr -d '\r\n' || true)"

cat <<EOF

部署完成。
控制台地址：http://127.0.0.1:$BOT_PORT/pallas/
EOF
if [ -n "$CONSOLE_KEY" ]; then
  cat <<EOF
首次登录密钥：$CONSOLE_KEY
登录后请立即在「偏好 → 控制台访问」修改控制台密钥。
EOF
else
  info "未找到默认密钥（可能已修改），请使用你设置的控制台密钥登录。"
fi
if [ "$AUTO_UPDATE" -eq 1 ]; then
  if bash ./"$UPDATE_SCRIPT" --install-auto; then
    info "自动更新任务已安装。"
  else
    info "警告：自动更新任务安装失败，可稍后在部署目录执行 bash update.sh --install-auto 重试。"
  fi
fi
cat <<EOF

下一步：
  1. 打开控制台完成首次设置，并修改初始密钥。
  2. 在协议端配置 OneBot V11 反向 WebSocket：ws://127.0.0.1:$BOT_PORT/onebot/v11/ws（另一台主机请填本机内网 IP；跨主机连接需将 BOT_BIND_HOST 设为 0.0.0.0 并限制防火墙来源）。
  3. 详细说明：https://PallasBot.github.io/Pallas-Bot-Docs/maintainer/deploy/docker

常用命令：
  bash ./$UPDATE_SCRIPT
  bash ./$UPDATE_SCRIPT --install-auto
  docker compose --env-file ./$COMPOSE_ENV ps
  docker compose --env-file ./$COMPOSE_ENV logs -f pallasbot
EOF

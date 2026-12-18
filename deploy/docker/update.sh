#!/usr/bin/env bash
# 宿主机侧持久更新：拉取 pallasbot 镜像并通过 Compose 重建受影响的服务。
set -euo pipefail

PATH="$PATH:/usr/local/bin:/usr/bin:/bin:/opt/homebrew/bin:/Applications/Docker.app/Contents/Resources/bin"
COMPOSE_FILE="docker-compose.yml"
COMPOSE_ENV="pallas-bot/config/compose.env"
PALLAS_TOML="pallas-bot/config/pallas.toml"
LOCK_DIR=".pallas-update.lock"
CRON_BEGIN="# >>> Pallas-Bot docker auto update >>>"
CRON_END="# <<< Pallas-Bot docker auto update <<<"

ACTION="update"
ACTION_SET=0
AUTO_TIME="04:00"

usage() {
  cat <<'EOF'
用法：bash update.sh [选项]

在当前部署目录执行持久更新，或安装每天自动更新的宿主机计划任务。

选项：
  --once                   执行一次更新（默认）
  --install-auto           安装当前用户的定时更新任务，默认每天 04:00（Linux/macOS 使用 crontab）
  --uninstall-auto         移除定时更新任务
  --time HH:MM             配合 --install-auto 指定每天更新时间，默认 04:00
  -h, --help               显示本帮助
EOF
}

die() {
  printf '错误：%s\n' "$*" >&2
  exit 1
}

info() {
  printf '%s\n' "$*"
}

set_action() {
  if [ "$ACTION_SET" -eq 1 ] && [ "$ACTION" != "$1" ]; then
    die "一次只能执行一个操作"
  fi
  ACTION="$1"
  ACTION_SET=1
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --once)
      set_action update
      shift
      ;;
    --install-auto)
      set_action install_auto
      shift
      ;;
    --uninstall-auto)
      set_action uninstall_auto
      shift
      ;;
    --time)
      [ "$#" -ge 2 ] || die "--time 需要一个 HH:MM 值"
      AUTO_TIME="$2"
      shift 2
      ;;
    --time=*)
      AUTO_TIME="${1#*=}"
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

SCRIPT_PATH="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")"
DEPLOY_DIR="$(pwd)"

require_deploy_files() {
  [ -f "$COMPOSE_FILE" ] || die "当前目录缺少 $COMPOSE_FILE，请在部署目录（与 pallas-bot/ 同级）运行"
  [ -f "$COMPOSE_ENV" ] || die "当前目录缺少 $COMPOSE_ENV，请在部署目录运行"
  [ -f "$PALLAS_TOML" ] || die "当前目录缺少 $PALLAS_TOML，请在部署目录运行"
}

single_quote() {
  printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"
}

normalize_time() {
  printf '%s' "$AUTO_TIME" | grep -Eq '^([01][0-9]|2[0-3]):[0-5][0-9]$' \
    || die "时间格式应为 HH:MM（例如 04:30）"
  local hour="${AUTO_TIME%%:*}"
  local minute="${AUTO_TIME#*:}"
  hour="$(printf '%s' "$hour" | sed 's/^0*//')"
  minute="$(printf '%s' "$minute" | sed 's/^0*//')"
  [ -n "$hour" ] || hour=0
  [ -n "$minute" ] || minute=0
  printf '%s %s' "$hour" "$minute"
}

filter_cron() {
  awk -v begin="$CRON_BEGIN" -v end="$CRON_END" '
    $0 == begin { skipping = 1; next }
    $0 == end { skipping = 0; next }
    !skipping { print }
  '
}

install_auto() {
  require_deploy_files
  command -v crontab >/dev/null 2>&1 || die "未找到 crontab，无法安装定时任务；请手动配置 cron 或 systemd timer"

  local schedule hour minute filtered line new_crontab
  schedule="$(normalize_time)"
  hour="${schedule%% *}"
  minute="${schedule#* }"
  filtered="$(crontab -l 2>/dev/null | filter_cron || true)"
  line="$minute $hour * * * cd $(single_quote "$DEPLOY_DIR") && bash $(single_quote "$SCRIPT_PATH") --once >> $(single_quote "$DEPLOY_DIR/update.log") 2>&1"
  new_crontab=""
  if [ -n "$filtered" ]; then
    new_crontab="$filtered"$'\n'
  fi
  new_crontab="${new_crontab}${CRON_BEGIN}"$'\n'"${line}"$'\n'"${CRON_END}"
  printf '%s\n' "$new_crontab" | crontab - || die "写入当前用户 crontab 失败"

  info "已安装每天 ${AUTO_TIME} 的自动更新任务（当前用户 crontab）。"
  info "日志：$DEPLOY_DIR/update.log"
  info "移除任务：bash update.sh --uninstall-auto"
}

uninstall_auto() {
  command -v crontab >/dev/null 2>&1 || die "未找到 crontab"
  local existing filtered
  existing="$(crontab -l 2>/dev/null || true)"
  if ! printf '%s\n' "$existing" | grep -Fq "$CRON_BEGIN"; then
    info "当前用户 crontab 中没有 Pallas-Bot 自动更新任务。"
    return 0
  fi
  filtered="$(printf '%s\n' "$existing" | filter_cron)"
  printf '%s\n' "$filtered" | crontab - || die "写入当前用户 crontab 失败"
  info "已移除 Pallas-Bot 自动更新任务。"
}

run_update() {
  require_deploy_files
  command -v docker >/dev/null 2>&1 || die "未找到 docker"
  docker compose version >/dev/null 2>&1 || die "需要 Docker Compose v2（docker compose version 无法运行）"
  docker info >/dev/null 2>&1 || die "Docker 未启动或当前用户无权访问 Docker daemon"

  if [ -d "$LOCK_DIR" ]; then
    local old_pid
    old_pid="$(cat "$LOCK_DIR/pid" 2>/dev/null || true)"
    if [ -n "$old_pid" ] && kill -0 "$old_pid" 2>/dev/null; then
      die "已有更新任务在运行（PID $old_pid）"
    fi
    rm -rf "$LOCK_DIR"
  fi
  if ! mkdir "$LOCK_DIR" 2>/dev/null; then
    die "无法获取更新锁，请检查是否有另一个更新任务在运行"
  fi
  printf '%s\n' "$$" > "$LOCK_DIR/pid"
  trap 'rm -rf "$LOCK_DIR"' EXIT

  docker compose --env-file "./$COMPOSE_ENV" config --quiet \
    || die "Compose 配置校验失败，请检查 $COMPOSE_ENV 与 $PALLAS_TOML"

  info "正在拉取 pallasbot 镜像..."
  if ! docker compose --env-file "./$COMPOSE_ENV" pull pallasbot; then
    die "拉取 pallasbot 镜像失败"
  fi

  info "正在应用镜像并重建受影响的服务..."
  if ! docker compose --env-file "./$COMPOSE_ENV" up -d; then
    docker compose --env-file "./$COMPOSE_ENV" logs --tail=80 pallasbot >&2 || true
    die "docker compose up -d 失败，请根据上方日志排查"
  fi

  info "等待 Bot 通过健康检查..."
  local wait_seconds=420 elapsed=0 status=""
  while [ "$elapsed" -lt "$wait_seconds" ]; do
    status="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' pallasbot 2>/dev/null || true)"
    case "$status" in
      healthy)
        break
        ;;
      unhealthy|exited|dead)
        docker compose --env-file "./$COMPOSE_ENV" logs --tail=80 pallasbot >&2 || true
        die "Bot 启动失败（容器状态：$status）"
        ;;
    esac
    sleep 2
    elapsed=$((elapsed + 2))
  done
  if [ "$status" != "healthy" ]; then
    docker compose --env-file "./$COMPOSE_ENV" logs --tail=80 pallasbot >&2 || true
    die "等待 Bot 健康检查超时（${wait_seconds}s），容器状态：${status:-unknown}"
  fi

  local bot_port=""
  bot_port="$(awk -F= '/^[[:space:]]*BOT_PORT=/{v=$2} END{gsub(/\r/,"",v); print v}' "$COMPOSE_ENV" 2>/dev/null || true)"
  [ -n "$bot_port" ] || bot_port=8088
  info "更新完成。"
  info "控制台地址：http://127.0.0.1:$bot_port/pallas/"
}

case "$ACTION" in
  update)
    run_update
    ;;
  install_auto)
    install_auto
    ;;
  uninstall_auto)
    uninstall_auto
    ;;
esac

"""托管 AI Runtime：通过 AI 仓 scripts/ctl.sh 启停与状态探测。"""

from __future__ import annotations

import os
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pallas.console.cli.ai_ops import (
    ai_runtime_process_env,
    has_ai_ctl_entry,
    managed_ai_root,
    management_settings,
    resolve_ai_repo_root,
    supports_python_ctl,
)
from pallas.console.cli.process_util import pid_alive
from pallas.console.webui.ai_install_writeback import DEFAULT_AI_SERVER_PORT

if TYPE_CHECKING:
    from pallas.console.cli.media_redis_runtime import MediaRedisConnection

MANAGED_MARKER_NAME = ".pallas-managed"
_CTL = "scripts/ctl.sh"
_SERVICES = ("media", "api", "fast")


def mark_ai_root_managed(ai_root: Path) -> None:
    root = ai_root.resolve()
    if management_settings().get("selected") == str(root):
        return
    root.mkdir(parents=True, exist_ok=True)
    (root / MANAGED_MARKER_NAME).write_text("managed-by=pallas-bot\n", encoding="utf-8")


def is_managed_ai_root(ai_root: Path | None) -> bool:
    if ai_root is None:
        return False
    root = ai_root.resolve()
    settings = management_settings()
    if not (root / ".git").exists() and os.path.lexists(root / ".pallas-ai-release.json"):
        from pallas.console.cli.ai_release_archive import archive_receipt

        if not archive_receipt(root):
            return False
    if settings.get("selected") == str(root):
        return bool(settings.get("managed"))
    if (root / MANAGED_MARKER_NAME).is_file():
        return True
    try:
        return root == managed_ai_root()
    except OSError:
        return False


def ai_root_layout(ai_root: Path | None) -> str:
    if ai_root is None:
        return "missing"
    override = os.environ.get("PALLAS_AI_ROOT", "").strip()
    if override:
        try:
            if Path(override).expanduser().resolve() == ai_root.resolve():
                return "env"
        except OSError:
            pass
    if is_managed_ai_root(ai_root):
        return "managed"
    if management_settings().get("selected") == str(ai_root.resolve()):
        return "custom"
    return "sibling"


def _pidfile(ai_root: Path, service: str) -> Path:
    return ai_root / "logs" / f"{service}.pid"


def _read_pid(pidfile: Path) -> int | None:
    if not pidfile.is_file():
        return None
    try:
        raw = pidfile.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not raw.isdigit():
        return None
    return int(raw)


def _pid_alive(pid: int | None) -> bool:
    if pid is None or pid <= 0:
        return False
    return pid_alive(pid)


def service_running(ai_root: Path, service: str) -> bool:
    return _pid_alive(_read_pid(_pidfile(ai_root, service)))


def resolve_ai_listen_port(ai_root: Path | None = None) -> int:
    root = ai_root or resolve_ai_repo_root()
    if root is not None:
        env_path = root / ".env"
        if env_path.is_file():
            try:
                for line in env_path.read_text(encoding="utf-8").splitlines():
                    if line.startswith("UVICORN_PORT="):
                        raw = line.split("=", 1)[1].strip().strip("\"'")
                        if raw.isdigit():
                            return int(raw)
            except OSError:
                pass
    _, port = resolve_configured_ai_endpoint()
    return port


def running_in_docker() -> bool:
    return Path("/.dockerenv").is_file()


def is_loopback_host(host: str) -> bool:
    h = str(host or "").strip().lower()
    return h in {"", "127.0.0.1", "localhost", "::1"}


def resolve_configured_ai_endpoint(*, read_only: bool = False) -> tuple[str, int]:
    """媒体 / 兼容路径探测目标：AI_SERVER_* → extension base_url → 127.0.0.1:9099。"""
    from pallas.core.foundation.config.repo_settings import repo_env_raw_value

    host = (repo_env_raw_value("AI_SERVER_HOST") or "").strip()
    port_raw = (repo_env_raw_value("AI_SERVER_PORT") or "").strip()
    if host:
        port = int(port_raw) if port_raw.isdigit() else int(DEFAULT_AI_SERVER_PORT)
        return host, port

    try:
        from pallas.console.webui.ai_install_writeback import (
            ai_extension_config_path,
            parse_ai_server_from_base_url,
        )

        cfg_path = ai_extension_config_path(read_only=True) if read_only else ai_extension_config_path()
        if cfg_path.is_file():
            import json

            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                parsed = parse_ai_server_from_base_url(str(loaded.get("base_url") or ""))
                if parsed is not None:
                    return parsed[0], int(parsed[1])
    except Exception:  # noqa: BLE001
        pass
    return "127.0.0.1", int(DEFAULT_AI_SERVER_PORT)


def probe_ai_health_at(host: str, port: int, *, timeout_sec: float = 3.0) -> dict[str, Any]:
    h = str(host or "").strip() or "127.0.0.1"
    url = f"http://{h}:{int(port)}/health"
    # 回环探活勿走系统 HTTP(S)_PROXY，否则易被代理成 502 而误判不健康
    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({}))
        if is_loopback_host(h)
        else urllib.request.build_opener()
    )
    try:
        req = urllib.request.Request(url, method="GET")
        with opener.open(req, timeout=timeout_sec) as resp:
            body = resp.read(4096).decode("utf-8", errors="replace")
            return {
                "ok": 200 <= int(resp.status) < 300,
                "url": url,
                "status_code": int(resp.status),
                "body_preview": body[:500],
                "error": None,
            }
    except urllib.error.HTTPError as exc:
        return {
            "ok": False,
            "url": url,
            "status_code": int(exc.code),
            "body_preview": None,
            "error": str(exc),
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "url": url,
            "status_code": None,
            "body_preview": None,
            "error": str(exc),
        }


def probe_ai_health_sync(*, ai_root: Path | None = None, timeout_sec: float = 3.0) -> dict[str, Any]:
    if ai_root is not None:
        port = resolve_ai_listen_port(ai_root)
        return probe_ai_health_at("127.0.0.1", port, timeout_sec=timeout_sec)
    host, port = resolve_configured_ai_endpoint()
    return probe_ai_health_at(host, port, timeout_sec=timeout_sec)


def remote_runtime_layout(host: str) -> str:
    if running_in_docker() or not is_loopback_host(host):
        return "docker"
    return "remote"


def ai_runtime_status(*, ai_root: Path | None = None) -> dict[str, Any]:
    root = ai_root if ai_root is not None else resolve_ai_repo_root()
    if root is None:
        host, port = resolve_configured_ai_endpoint()
        health = probe_ai_health_at(host, port)
        if health.get("ok"):
            layout = remote_runtime_layout(host)
        elif running_in_docker() or not is_loopback_host(host):
            layout = "docker"
        else:
            layout = "missing"
        from pallas.console.cli.ai_ops import default_bot_callback_host, default_bot_callback_port

        return {
            "can_manage": False,
            "ai_root": None,
            "layout": layout,
            "running": bool(health.get("ok")),
            "endpoint": {"host": host, "port": port},
            "services": {name: {"running": False, "pid": None} for name in _SERVICES},
            "health": health,
            "callback": {
                "can_edit": False,
                "host": None,
                "port": None,
                "expected_host": default_bot_callback_host(),
                "expected_port": default_bot_callback_port(),
                "aligned": None,
                "probe": None,
                "error": "无本地 AI Runtime，回调配置在 compose / 远端 .env",
            },
        }

    services: dict[str, dict[str, Any]] = {}
    for name in _SERVICES:
        pid = _read_pid(_pidfile(root, name))
        running = _pid_alive(pid)
        services[name] = {"running": running, "pid": pid if running else None}

    api_up = bool(services["api"]["running"])
    media_up = bool(services["media"]["running"])
    fast_up = bool(services["fast"]["running"])
    # 始终探活：Windows/Git Bash 下 ctl 用 $! 写入的 api.pid 常非原生 PID，
    # 仅信 pid 会误报「api 未运行」并跳过 HTTP（联通测试却能通）。
    health = probe_ai_health_sync(ai_root=root)
    if health.get("ok") and not api_up:
        services["api"]["running"] = True
        api_up = True
    elif not api_up and not health.get("ok"):
        health = {
            "ok": False,
            "url": str(health.get("url") or f"http://127.0.0.1:{resolve_ai_listen_port(root)}/health"),
            "status_code": health.get("status_code"),
            "body_preview": health.get("body_preview"),
            "error": str(health.get("error") or "").strip() or "api 未运行",
        }
    ctl_ready = has_ai_ctl_entry(root)
    from pallas.console.cli.ai_callback_settings import build_callback_status

    return {
        "can_manage": ctl_ready,
        "ai_root": str(root),
        "layout": ai_root_layout(root),
        # 媒体扩展：api + media + fast；LLM 已内置 Bot 内核，不再托管 llm worker
        "running": api_up and media_up and fast_up,
        "endpoint": {"host": "127.0.0.1", "port": resolve_ai_listen_port(root)},
        "services": services,
        "health": health,
        "callback": build_callback_status(ai_root=root),
    }


def run_ctl(
    ai_root: Path,
    *args: str,
    timeout_sec: float = 120.0,
    connection: MediaRedisConnection | None = None,
) -> tuple[int, str]:
    from pallas.console.cli.media_redis_install import media_redis_operation_lock
    from pallas.console.cli.media_redis_runtime import MediaRedisError

    try:
        with media_redis_operation_lock():
            return _run_ctl(ai_root, *args, timeout_sec=timeout_sec, connection=connection)
    except (MediaRedisError, OSError):
        return 1, "媒体 Redis 正在配置或维护；请稍后复检"


def _run_ctl(
    ai_root: Path,
    *args: str,
    timeout_sec: float = 120.0,
    connection: MediaRedisConnection | None = None,
) -> tuple[int, str]:
    from pallas.console.cli.media_redis_install import (
        ai_redis_environment,
        configured_ai_redis,
        local_media_redis,
        media_redis_coordination,
        prepare_install_redis,
    )
    from pallas.console.cli.media_redis_runtime import MediaRedisError
    from pallas.console.cli.process_util import bash_missing_message, bash_script_cmd

    script = ai_root / _CTL
    python_ctl = supports_python_ctl(ai_root)
    if not python_ctl and not has_ai_ctl_entry(ai_root):
        return 1, "未找到媒体运行时脚本"
    if python_ctl:
        cmd = ["uv", "run", "--no-sync", "python", "-m", "app.cli", *args]
    else:
        cmd = bash_script_cmd(script, *args)
        if cmd is None:
            return 1, bash_missing_message(purpose="AI Runtime ctl")
    if args and args[0] in {"start", "restart"}:
        try:
            live = local_media_redis(ai_root)
            if (
                not live.ready
                or live.public.source == "will_create"
                or live.connection is None
                or (live.public.source == "managed" and configured_ai_redis(ai_root) != live.connection.url)
                or (args[0] == "restart" and live.public.source == "managed")
            ):
                raise MediaRedisError("redis_not_confirmed")
            if connection is None:
                # Hold the same cross-process stop lock through the actual
                # child launch (including the callback settings restart entry).
                with media_redis_coordination(ai_root, live):
                    prepared = prepare_install_redis(
                        ai_root, expected=live, confirmed_creation=False, allow_start=True, coordinator_locked=True
                    )
                    return run_ctl(ai_root, *args, timeout_sec=timeout_sec, connection=prepared.connection)
            if live.connection != connection:
                raise MediaRedisError("redis_plan_stale")
        except (MediaRedisError, OSError):
            return 1, "无法核对媒体 Redis；请复检受管安装或显式外部连接"
    env = ai_redis_environment(ai_runtime_process_env(), connection)
    try:
        completed = subprocess.run(
            cmd,
            cwd=ai_root,
            env=env,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
        )
    except (OSError, subprocess.TimeoutExpired):
        return 1, "媒体运行时操作失败；请核对进程状态"
    # Child control scripts can contain arbitrary connection diagnostics. API
    # status is the authority; never expose raw broker credentials.
    return int(completed.returncode), f"媒体运行时操作退出码 {completed.returncode}"


def poll_ai_runtime_status(
    *,
    ai_root: Path,
    want_running: bool,
    timeout_sec: float = 30.0,
    interval_sec: float = 1.0,
    want_healthy: bool | None = None,
) -> dict[str, Any]:
    """ctl 返回后进程/探活常滞后；短轮询再返回，避免控制台立刻读到旧状态。"""
    deadline = time.monotonic() + max(0.0, float(timeout_sec))
    status = ai_runtime_status(ai_root=ai_root)

    def _matched(st: dict[str, Any]) -> bool:
        if bool(st.get("running")) != bool(want_running):
            return False
        if want_healthy is True:
            return bool((st.get("health") or {}).get("ok"))
        return True

    while not _matched(status):
        if time.monotonic() >= deadline:
            break
        time.sleep(max(0.05, float(interval_sec)))
        status = ai_runtime_status(ai_root=ai_root)
    return status


def _local_services_claim_running(status: dict[str, Any]) -> bool:
    services = status.get("services") or {}
    return any(bool((services.get(name) or {}).get("running")) for name in _SERVICES)


def start_ai_runtime(*, ai_root: Path | None = None, with_media: bool = True) -> dict[str, Any]:
    """启动媒体服务（media/fast worker + API）。

    ``with_media`` 保留兼容旧调用，已忽略；聊天/画画不经本 Runtime。
    若本地服务宣称在跑但 ``/health`` 失败（僵死 pid / 空端口），先 stop 再 start，
    避免 ctl「已在运行」空操作导致控制台健康一直异常。
    """
    del with_media  # 兼容参数，行为固定为媒体栈
    root = ai_root or resolve_ai_repo_root()
    if root is None:
        return {"ok": False, "error": "未检测到本地 AI Runtime，Docker 请在宿主机启停容器", "output_tail": ""}
    from pallas.console.cli.media_redis_install import (
        configured_ai_redis,
        local_media_redis,
        media_redis_coordination,
        prepare_install_redis,
    )
    from pallas.console.cli.media_redis_runtime import MediaRedisError

    choice = local_media_redis(root)
    if (
        not choice.ready
        or choice.public.source == "will_create"
        or choice.connection is None
        or (choice.public.source == "managed" and configured_ai_redis(root) != choice.connection.url)
    ):
        return {"ok": False, "error": "无法核对媒体 Redis；请先确认安装配置", "output_tail": ""}
    outputs: list[str] = []
    healed = False
    try:
        with media_redis_coordination(root, choice):
            prepared = prepare_install_redis(
                root, expected=choice, confirmed_creation=False, allow_start=True, coordinator_locked=True
            )
            pre = ai_runtime_status(ai_root=root)
            health_ok = bool((pre.get("health") or {}).get("ok"))
            if _local_services_claim_running(pre) and not health_ok:
                if prepared.connection.source == "managed":
                    return {"ok": False, "error": "媒体服务运行状态需要复检；先安全停机再启动", "output_tail": ""}
                healed = True
                _code, out = run_ctl(root, "stop", "all")
                outputs.append(out)
            for target in _SERVICES:
                code, out = run_ctl(root, "start", target, connection=prepared.connection)
                outputs.append(out)
                if code != 0:
                    return {
                        "ok": False,
                        "error": f"ctl start {target} 退出码 {code}",
                        "output_tail": "\n".join(outputs)[-8000:],
                        "healed": healed,
                    }
            if is_managed_ai_root(root):
                mark_ai_root_managed(root)
            status = poll_ai_runtime_status(
                ai_root=root,
                want_running=True,
                want_healthy=True,
                timeout_sec=20.0,
                interval_sec=1.0,
            )
            ok = bool(status.get("running")) and bool((status.get("health") or {}).get("ok"))
            return {
                "ok": ok,
                "error": None if ok else "媒体服务尚未通过运行状态检查",
                "output_tail": "\n".join(outputs)[-8000:],
                "healed": healed,
                "runtime": status,
            }
    except (MediaRedisError, OSError):
        return {"ok": False, "error": "媒体 Redis 状态需要复检；未自动切换连接", "output_tail": ""}


def stop_ai_runtime(*, ai_root: Path | None = None) -> dict[str, Any]:
    from pallas.console.cli.media_redis_install import media_redis_operation_lock
    from pallas.console.cli.media_redis_runtime import MediaRedisError

    try:
        with media_redis_operation_lock():
            return _stop_ai_runtime(ai_root=ai_root)
    except (MediaRedisError, OSError):
        return {"ok": False, "error": "媒体 Redis 正在配置或维护；请稍后复检", "output_tail": ""}


def _stop_ai_runtime(*, ai_root: Path | None = None) -> dict[str, Any]:
    root = ai_root or resolve_ai_repo_root()
    if root is None:
        return {"ok": False, "error": "未检测到本地 AI Runtime", "output_tail": ""}
    from pallas.console.cli.media_redis_install import local_media_redis
    from pallas.console.cli.media_redis_runtime import MediaRedisError
    from pallas.console.cli.media_redis_supervisor import stop_managed_media_redis

    choice = local_media_redis(root)
    if choice.public.source == "managed":
        try:
            if choice.connection is None:
                raise MediaRedisError("redis_managed_recheck")
            stop_managed_media_redis(root, choice.connection)
            return {"ok": True, "error": None, "output_tail": "", "runtime": ai_runtime_status(ai_root=root)}
        except (MediaRedisError, OSError):
            return {
                "ok": False,
                "error": "无法确认专用 Redis 与媒体进程已安全排空；保留数据，请复检",
                "output_tail": "",
            }
    if choice.public.source == "needs_recheck":
        return {"ok": False, "error": "媒体 Redis 配置或归属需要复检；未停止未知进程", "output_tail": ""}
    code, out = run_ctl(root, "stop", "all")
    status = (
        poll_ai_runtime_status(ai_root=root, want_running=False, timeout_sec=12.0, interval_sec=0.8)
        if code == 0
        else ai_runtime_status(ai_root=root)
    )
    return {
        "ok": code == 0,
        "error": None if code == 0 else f"ctl stop all 退出码 {code}",
        "output_tail": out[-8000:],
        "runtime": status,
    }

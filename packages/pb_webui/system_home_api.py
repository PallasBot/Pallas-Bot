"""Pallas-Bot WebUI console API: system, home, bots, shard observability."""

from __future__ import annotations

import asyncio
import os
import platform
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Header, HTTPException, Query, Response
from fastapi.responses import JSONResponse
from nonebot import get_bots, get_driver, logger
from nonebot.adapters import Bot as BaseBot  # noqa: TC002
from pydantic import BaseModel, ConfigDict

from packages.pb_webui.console_openapi_models import (
    IngressDispatchData as _IngressDispatchData,
)
from packages.pb_webui.console_openapi_models import (
    IngressDispatchHistoryData as _IngressDispatchHistoryData,
)
from packages.pb_webui.console_openapi_models import (
    RepeaterArchiveSearch,
    RepeaterArchiveSearchData,
    RepeaterGroupReport,
    RepeaterMetricsData,
    RepeaterTraceData,
    _ApiOkResponse,
)
from packages.pb_webui.console_openapi_models import (
    ShardObservabilityData as _ShardObservabilityData,
)
from packages.pb_webui.console_openapi_models import (
    SystemRestartAvailabilityData as _SystemRestartAvailabilityData,
)
from pallas.core.shared.utils.format_exception import format_exception_for_log

from .bot_resource_metrics import bot_disk_metrics, bot_process_metrics
from .console_meta_store import get_console_meta, merge_console_version_from_disk
from .console_read_cache import cached_read
from .container_metrics import docker_runtime_metrics
from .extended_common import check_pallas_write_token
from .plugins_console_api import _list_plugins_dict

if TYPE_CHECKING:
    from .config import Config


class _SystemRestartBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workers_only: bool = False


_BOT_SESSION_CONNECTED_UNIX: dict[str, int] = {}
_BOT_SESSION_HOOKS_REGISTERED = False


def _ensure_bot_session_hooks() -> None:
    """进程内记录 Bot 接入时刻"""
    global _BOT_SESSION_HOOKS_REGISTERED
    if _BOT_SESSION_HOOKS_REGISTERED:
        return
    _BOT_SESSION_HOOKS_REGISTERED = True

    drv = get_driver()

    @drv.on_startup
    async def _prime_bot_session_times() -> None:
        try:
            for key in get_bots():
                _BOT_SESSION_CONNECTED_UNIX.setdefault(str(key), int(time.time()))
        except Exception:  # noqa: BLE001
            pass

    @drv.on_bot_connect
    async def _mark_bot_session(bot: BaseBot) -> None:
        try:
            for key, b in get_bots().items():
                if b is bot:
                    _BOT_SESSION_CONNECTED_UNIX[str(key)] = int(time.time())
                    return
            sid = getattr(bot, "self_id", None)
            if sid is None:
                return
            sids = str(sid)
            for key, b in get_bots().items():
                if str(getattr(b, "self_id", "")) == sids:
                    _BOT_SESSION_CONNECTED_UNIX[str(key)] = int(time.time())
                    return
        except Exception:  # noqa: BLE001
            pass


def _resolve_local_onebot_ws_port() -> int | None:
    """本进程 OneBot 反向 WS 监听端口（unified 的 PORT）。"""
    try:
        from pallas.core.platform.shard.worker_port import current_worker_port

        wp = current_worker_port()
        if wp is not None and 1 <= int(wp) <= 65535:
            return int(wp)
    except Exception:  # noqa: BLE001
        pass
    try:
        port = getattr(get_driver().config, "port", None)
        if port is not None:
            p = int(port)
            if 1 <= p <= 65535:
                return p
    except Exception:  # noqa: BLE001
        pass
    raw = (os.environ.get("PORT") or "").strip()
    if raw.isdigit():
        p = int(raw)
        if 1 <= p <= 65535:
            return p
    return None


def _list_bots_dict() -> list[dict[str, Any]]:
    ws_port = _resolve_local_onebot_ws_port()
    rows: list[dict[str, Any]] = []
    for key, bot in get_bots().items():
        self_id: str
        try:
            self_id = str(bot.self_id)  # type: ignore[union-attr]
        except Exception:  # noqa: BLE001
            self_id = "?"
        adapter = ""
        try:
            a = bot.adapter
            if a is not None and hasattr(a, "get_name"):
                adapter = str(a.get_name())
        except Exception:  # noqa: BLE001
            pass
        row: dict[str, Any] = {
            "connection_key": str(key),
            "self_id": self_id,
            "adapter": adapter,
            "connected_at_unix": _BOT_SESSION_CONNECTED_UNIX.get(str(key)),
            "ws_port": ws_port,
        }
        rows.append(row)
    return rows


def _gpu_metrics() -> dict[str, Any]:
    """GPU 监控：优先 NVML，未安装时返回 unavailable。"""
    fallback = {"available": False, "reason": "pynvml not installed", "devices": []}
    try:
        import pynvml  # type: ignore
    except Exception:  # noqa: BLE001
        return fallback

    try:
        pynvml.nvmlInit()
    except Exception as e:  # noqa: BLE001
        return {"available": False, "reason": str(e), "devices": []}

    devices: list[dict[str, Any]] = []
    try:
        count = int(pynvml.nvmlDeviceGetCount())
        for i in range(count):
            h = pynvml.nvmlDeviceGetHandleByIndex(i)
            mem = pynvml.nvmlDeviceGetMemoryInfo(h)
            util = pynvml.nvmlDeviceGetUtilizationRates(h)
            try:
                temp = int(pynvml.nvmlDeviceGetTemperature(h, pynvml.NVML_TEMPERATURE_GPU))
            except Exception:  # noqa: BLE001
                temp = None
            name_raw = pynvml.nvmlDeviceGetName(h)
            if isinstance(name_raw, (bytes, bytearray)):
                name = name_raw.decode("utf-8", errors="ignore")
            else:
                name = str(name_raw)
            devices.append({
                "index": i,
                "name": name,
                "memory_total": int(getattr(mem, "total", 0) or 0),
                "memory_used": int(getattr(mem, "used", 0) or 0),
                "memory_free": int(getattr(mem, "free", 0) or 0),
                "utilization_gpu": float(getattr(util, "gpu", 0) or 0),
                "utilization_memory": float(getattr(util, "memory", 0) or 0),
                "temperature": temp,
            })
    except Exception as e:  # noqa: BLE001
        return {"available": False, "reason": str(e), "devices": []}
    finally:
        try:
            pynvml.nvmlShutdown()
        except Exception:  # noqa: BLE001
            pass

    return {"available": True, "reason": "", "devices": devices}


def _home_overview_slice(result: Any, label: str) -> Any:
    if isinstance(result, BaseException):
        logger.warning("[WebUI] home/overview {} 失败: {}", label, format_exception_for_log(result))
        return None
    return result


def compact_home_instances(data: dict[str, Any]) -> dict[str, Any]:
    protocol = data.get("pallas_protocol") or data.get("napcat") or {}
    fields = ("id", "qq", "protocol_backend", "account_source", "external_adapter", "adapter")
    return {
        "nonebot_bots": data.get("nonebot_bots") or [],
        "bot_profiles": data.get("bot_profiles") or {},
        "db_bot_configs": [
            {"account": row["account"], "admins": row.get("admins", [])}
            for row in data.get("db_bot_configs") or []
            if "account" in row
        ],
        "pallas_protocol": {
            "accounts": [{k: row[k] for k in fields if k in row} for row in protocol.get("accounts") or []],
        },
    }


async def load_bots() -> list[dict[str, Any]]:
    from packages.pb_webui import extended_api as ext

    return await cached_read(
        key="bots",
        loader=lambda: asyncio.to_thread(ext._list_bots_dict),
        ttl_sec=0.9,
        stale_sec=15.0,
        copy_on_read=False,
    )


async def load_plugins(*, background: bool = False) -> list[dict[str, Any]]:
    from packages.pb_webui import extended_api as ext

    return await cached_read(
        key="plugins",
        loader=lambda: asyncio.to_thread(ext._list_plugins_dict),
        ttl_sec=1.6,
        stale_sec=120.0 if background else 25.0,
        swr=True,
        swr_immediate=True,
        copy_on_read=False,
    )


async def load_runtime_snapshot() -> dict[str, Any]:
    # Shared by dashboard clients and the full system response; only sample on demand.
    return await cached_read(
        key="system-runtime",
        loader=lambda: asyncio.to_thread(_runtime_metrics),
        ttl_sec=2.0,
        stale_sec=8.0,
        copy_on_read=False,
    )


async def build_system_snapshot(*, background: bool = False) -> dict[str, Any]:
    plugins, bots, runtime, gpu = await asyncio.gather(
        load_plugins(background=background),
        load_bots(),
        load_runtime_snapshot(),
        asyncio.to_thread(_gpu_metrics),
    )
    return await asyncio.to_thread(_system_dict, plugins, bots, {**runtime, "gpu": gpu})


async def _home_overview_payload(*, compact: bool = False, fresh: bool = False) -> dict[str, Any]:
    from packages.pb_webui import extended_api as ext

    from .api import read_current_health_payload

    async def load_system() -> dict[str, Any]:
        return await cached_read(
            key="system",
            loader=lambda: build_system_snapshot(background=compact and not fresh),
            ttl_sec=0.8,
            stale_sec=8.0,
            swr=True,
            swr_immediate=True,
            copy_on_read=False,
        )

    async def load_instances() -> dict[str, Any]:
        return await cached_read(
            key="instances",
            loader=ext._instances_payload,
            ttl_sec=15.0,
            stale_sec=120.0,
            swr=True,
            swr_immediate=True,
            persist_snapshot=True,
            copy_on_read=False,
        )

    async def load_message_stats() -> dict[str, Any]:
        return await cached_read(
            key="message-stats:all:hist:0",
            loader=lambda: ext._message_stats_overview(self_id=None, include_history=False),
            ttl_sec=2.0,
            stale_sec=10.0,
            swr=compact and not fresh,
            swr_immediate=True,
            copy_on_read=False,
        )

    async def load_plugin_run_stats() -> dict[str, Any]:
        return await cached_read(
            key="plugin-run-stats:home" if compact else "plugin-run-stats:all:logsrc:all:tbl:0:view:full:hist:0",
            loader=lambda: asyncio.to_thread(
                ext._plugin_run_stats_overview,
                self_id=None,
                log_source="all",
                tb_limit=0,
                include_log_errors=False,
                include_history=False,
                summary=compact,
            ),
            ttl_sec=2.0,
            stale_sec=10.0,
            copy_on_read=False,
        )

    async def load_community_stats() -> dict[str, Any] | None:
        if compact:
            return None
        from pallas.product.community_stats.public_stats import fetch_community_public_stats

        return await cached_read(
            key="community-stats",
            loader=fetch_community_public_stats,
            ttl_sec=30.0,
            stale_sec=120.0,
            swr=True,
            swr_immediate=True,
            persist_snapshot=True,
            copy_on_read=False,
        )

    (
        health_res,
        system_res,
        bots_res,
        instances_res,
        plugins_res,
        message_stats_res,
        plugin_run_stats_res,
        community_stats_res,
    ) = await asyncio.gather(
        read_current_health_payload(),
        load_system(),
        load_bots(),
        load_instances(),
        load_plugins(background=compact and not fresh),
        load_message_stats(),
        load_plugin_run_stats(),
        load_community_stats(),
        return_exceptions=True,
    )
    bots_data = _home_overview_slice(bots_res, "bots")
    plugins_data = _home_overview_slice(plugins_res, "plugins")
    instances = _home_overview_slice(instances_res, "instances")
    if compact:
        if instances:
            instances = compact_home_instances(instances)
        fields = ("loaded_in_process", "expected_in_catalog_process", "load_role")
        plugins_data = [{k: row[k] for k in fields if k in row} for row in plugins_data or []]
    return {
        **({"compact": True} if compact else {}),
        "health": _home_overview_slice(health_res, "health"),
        "system": _home_overview_slice(system_res, "system"),
        "bots": bots_data if isinstance(bots_data, list) else [],
        "instances": instances,
        "plugins": plugins_data if isinstance(plugins_data, list) else [],
        "message_stats": _home_overview_slice(message_stats_res, "message_stats"),
        "plugin_run_stats": _home_overview_slice(plugin_run_stats_res, "plugin_run_stats"),
        "community_stats": _home_overview_slice(community_stats_res, "community_stats"),
    }


def _system_dict(
    plugins: list[dict[str, Any]] | None = None,
    bots: list[dict[str, Any]] | None = None,
    runtime: dict[str, Any] | None = None,
) -> dict[str, Any]:
    d = get_driver().config
    sup = getattr(d, "superusers", None) or set()
    try:
        n_sup = len(sup)
    except TypeError:
        n_sup = 0
    host = getattr(d, "host", None)
    port = getattr(d, "port", None)
    # 统一为可序列化的 host 字符串
    host_s: str | None = None if host is None else str(host)
    port_s: int | None
    if port is None:
        port_s = None
    else:
        try:
            port_s = int(port)
        except (TypeError, ValueError):
            port_s = None
    console = get_console_meta()
    sr = str(console.get("static_root", "") or "").strip()
    static_path = Path(sr) if sr else None
    merge_console_version_from_disk(console, static_path)
    return {
        "nonebot2_driver": {
            "host": host_s,
            "port": port_s,
        },
        "superuser_count": n_sup,
        "server_time": time.time(),
        "plugin_count": sum(
            1 for r in (plugins if plugins is not None else _list_plugins_dict()) if r.get("help_visible")
        ),
        "bot_count": len(bots if bots is not None else _list_bots_dict()),
        "console": console,
        "runtime": runtime if runtime is not None else {**_runtime_metrics(), "gpu": _gpu_metrics()},
    }


def _runtime_metrics() -> dict[str, Any]:
    cpu_percent: float | None = None
    cpu_per_core: list[float] = []
    cpu_load_avg: list[float] | None = None
    mem: dict[str, Any] = {"total": None, "used": None, "percent": None}
    try:
        import psutil  # type: ignore

        percpu = psutil.cpu_percent(interval=0.2, percpu=True)
        if isinstance(percpu, (list, tuple)) and len(percpu) > 0:
            cpu_per_core = [round(float(min(100.0, max(0.0, float(x)))), 2) for x in percpu]
            cpu_percent = round(sum(cpu_per_core) / len(cpu_per_core), 2)
        else:
            cpu_percent = float(psutil.cpu_percent(interval=0.2))
        vm = psutil.virtual_memory()
        mem = {
            "total": int(getattr(vm, "total", 0) or 0),
            "used": int(getattr(vm, "used", 0) or 0),
            "percent": round(float(getattr(vm, "percent", 0.0) or 0.0), 2),
        }
        av = getattr(vm, "available", None)
        if isinstance(av, (int, float)):
            mem["available"] = int(av)
        fr = getattr(vm, "free", None)
        if isinstance(fr, (int, float)):
            mem["free"] = int(fr)
        for _k in ("buffers", "cached", "shared", "wired"):
            _v = getattr(vm, _k, None)
            if isinstance(_v, (int, float)) and int(_v) > 0:
                mem[_k] = int(_v)
    except Exception:  # noqa: BLE001
        pass

    try:
        import os as _os_load

        if hasattr(_os_load, "getloadavg"):
            tup = _os_load.getloadavg()
            if isinstance(tup, (list, tuple)) and len(tup) >= 3:
                cpu_load_avg = [
                    round(float(tup[0]), 2),
                    round(float(tup[1]), 2),
                    round(float(tup[2]), 2),
                ]
    except Exception:  # noqa: BLE001
        pass

    disk = {"total": None, "used": None, "free": None, "percent": None}
    try:
        du = shutil.disk_usage("/")
        used = int(du.total - du.free)
        pct = (used / du.total * 100.0) if du.total else 0.0
        disk = {
            "total": int(du.total),
            "used": used,
            "free": int(du.free),
            "percent": round(pct, 2),
        }
    except Exception:  # noqa: BLE001
        pass

    hostname_s = (platform.node() or "").strip()
    if not hostname_s:
        try:
            hostname_s = (socket.gethostname() or "").strip()
        except Exception:  # noqa: BLE001
            hostname_s = ""
    if not hostname_s:
        hostname_s = (os.environ.get("COMPUTERNAME") or os.environ.get("HOSTNAME") or "").strip()

    boot_time: float | None = None
    try:
        import psutil as _psutil_boot  # type: ignore

        boot_time = float(_psutil_boot.boot_time())
    except Exception as e:  # noqa: BLE001
        logger.debug("[WebUI] psutil.boot_time is unavailable; trying another method: [{}]", e)

    if boot_time is None and sys.platform == "win32":
        try:
            import ctypes

            ms = int(ctypes.windll.kernel32.GetTickCount64())
            boot_time = float(time.time() - ms / 1000.0)
        except Exception as e:  # noqa: BLE001
            logger.debug("[WebUI] Windows GetTickCount64 failed to estimate boot time: [{}]", e)

    return {
        "sampled_at": time.time(),
        "docker": docker_runtime_metrics(),
        "platform": platform.platform(),
        "python": platform.python_version(),
        "hostname": hostname_s or None,
        "boot_time": boot_time,
        "bot": {**bot_process_metrics(), "disk": bot_disk_metrics()},
        "cpu_model": cpu_model(),
        "cpu_percent": cpu_percent,
        "cpu_per_core": cpu_per_core,
        "cpu_load_avg": cpu_load_avg,
        "memory": mem,
        "disk": disk,
    }


def cpu_model() -> str | None:
    """Return the host CPU model when the operating system exposes one."""
    try:
        system_name = platform.system()
        if system_name == "Linux":
            fallback_model: str | None = None
            for line in Path("/proc/cpuinfo").read_text(encoding="utf-8", errors="replace").splitlines():
                key, sep, value = line.partition(":")
                if not sep:
                    continue
                model = " ".join(value.split())
                if not model:
                    continue
                key = key.strip()
                if key.lower() == "model name":
                    return model
                if key in {"Hardware", "Model"} and fallback_model is None:
                    fallback_model = model
            if fallback_model:
                return fallback_model
        elif system_name == "Darwin":
            model = subprocess.check_output(
                ["sysctl", "-n", "machdep.cpu.brand_string"],
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=1,
            )
            if model := " ".join(model.split()):
                return model
        elif system_name == "Windows":
            import winreg

            key_path = r"HARDWARE\DESCRIPTION\System\CentralProcessor\0"
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key_path) as key:
                model, _ = winreg.QueryValueEx(key, "ProcessorNameString")
            if model := " ".join(str(model).split()):
                return model
    except Exception:  # noqa: BLE001
        pass

    return " ".join(platform.processor().split()) or None


def recent_repeater_records(*, include_content: bool = False) -> list[dict[str, Any]]:
    from pallas.core.platform.ingress.repeater_timeline import records, snapshot, snapshot_trigger_previews
    from pallas.core.platform.multi_bot.group_online_cache import recent_local_group_bot_ids

    online = get_bots()
    visible = {}
    recent = []
    sent = 0
    for key in reversed(records):
        group, _, bot = key
        if str(bot) not in online:
            continue
        if group not in visible:
            visible[group] = recent_local_group_bot_ids(group)
        if bot not in visible[group] or not (row := snapshot(key)):
            continue
        success = row["outcome"] == "sent"
        if (success and sent >= 12) or (not success and len(recent) - sent >= 20):
            continue
        recent.append(row)
        sent += int(success)
        if len(recent) == 32:
            break
    if include_content:
        keys = [(row["group_id"], row["message_id"], row["bot_id"]) for row in recent]
        previews = snapshot_trigger_previews(keys)
        for key, row in zip(keys, recent, strict=True):
            row["trigger_preview"] = previews.get(key)
    return recent


def register_system_home_router(
    router: APIRouter,
    *,
    x: str,
    plugin_config: Config,
    router_pub: APIRouter | None = None,
) -> None:
    """Register console routes."""

    @router.get(f"{x}/system", include_in_schema=True)
    async def _system() -> JSONResponse:
        data = await cached_read(
            key="system",
            loader=build_system_snapshot,
            ttl_sec=0.8,
            stale_sec=8.0,
            swr=True,
            swr_immediate=True,
            copy_on_read=False,
        )
        return JSONResponse({"ok": True, "data": data})

    @router.get(
        f"{x}/system/runtime",
        include_in_schema=True,
        response_model=_ApiOkResponse[dict[str, Any]],
    )
    async def _system_runtime() -> dict[str, Any]:
        return {"ok": True, "data": await load_runtime_snapshot()}

    @router.get(f"{x}/home/overview", include_in_schema=True)
    async def _home_overview(compact: bool = False, fresh: bool = False) -> JSONResponse:
        async def _load() -> dict[str, Any]:
            return await _home_overview_payload(compact=compact, fresh=fresh)

        data = await cached_read(
            key="home-overview:compact" if compact else "home-overview",
            loader=_load,
            ttl_sec=0.6,
            stale_sec=6.0,
            swr=compact and not fresh,
            swr_immediate=True,
            copy_on_read=False,
        )
        return JSONResponse({"ok": True, "data": data})

    @router.post(f"{x}/system/restart", include_in_schema=True)
    async def _system_restart(
        body: _SystemRestartBody,
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_pallas_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.console.cli.bot_process import bot_lifecycle_available, schedule_bot_restart

        if not bot_lifecycle_available():
            raise HTTPException(
                status_code=503,
                detail="当前环境不支持通过控制台调度 Bot 重启",
            )

        workers_only = bool(body.workers_only)
        if workers_only:
            raise HTTPException(status_code=400, detail="当前仅支持重启 unified Bot")

        scheduled = schedule_bot_restart()
        if not scheduled:
            raise HTTPException(status_code=500, detail="重启调度失败")

        mode_label = "full-restart"
        logger.info("[WebUI] 已调度 Bot 全进程重启")
        return JSONResponse({
            "ok": True,
            "data": {
                "scheduled": True,
                "mode": mode_label,
                "workers_only": workers_only,
                "bot_runtime_mode": "unified",
                "message": "已安排重启，数秒后进程将重新拉起。",
            },
        })

    @router.get(
        f"{x}/system/restart-availability",
        include_in_schema=True,
        response_model=_ApiOkResponse[_SystemRestartAvailabilityData],
    )
    async def _system_restart_availability() -> dict[str, Any]:
        """壳层判断侧栏重启按钮；轻量、不含 GitHub 等网络请求。"""
        from pallas.console.cli.bot_process import bot_lifecycle_available

        from .manager import inspect_bot_deployment

        deploy = await asyncio.to_thread(inspect_bot_deployment)
        return {
            "ok": True,
            "data": {
                "restart_available": bot_lifecycle_available(),
                "deployment_mode": deploy.get("deployment_mode", ""),
            },
        }

    @router.get(f"{x}/shard-registry", include_in_schema=True)
    async def _shard_registry() -> JSONResponse:
        return JSONResponse({
            "ok": True,
            "data": {
                "runtime_mode": "unified",
                "active": False,
                "settings": None,
                "registry": None,
                "summary": None,
            },
        })

    @router.get(
        f"{x}/shard-observability",
        include_in_schema=True,
        response_model=_ApiOkResponse[_ShardObservabilityData],
    )
    async def _shard_observability() -> dict[str, Any]:
        from pallas.core.platform.shard.observability import aggregate_shard_observability

        async def _load() -> dict[str, Any]:
            return aggregate_shard_observability()

        data = await cached_read(key="shard-observability", loader=_load, ttl_sec=2.0, stale_sec=8.0)
        return {"ok": True, "data": data}

    @router.get(f"{x}/repeater-metrics", response_model=_ApiOkResponse[RepeaterMetricsData])
    async def repeater_metrics(response: Response, include_content: bool = Query(default=False)) -> dict[str, Any]:
        from pallas.core.platform.ingress import repeater_timeline
        from pallas.core.platform.ingress.dispatch_metrics import repeater_dispatch_snapshot
        from pallas.core.platform.ingress.hotpath_metrics import (
            LEARN_SKIP_COUNTERS,
            REPLY_COUNTERS,
            hotpath_metrics_snapshot,
        )
        from pallas.core.platform.shard.repeater_ingress_metrics import (
            REPEATER_GATE_COUNTERS,
            repeater_ingress_metrics_snapshot,
        )

        hot = hotpath_metrics_snapshot()
        gate = repeater_ingress_metrics_snapshot()
        keys = (*LEARN_SKIP_COUNTERS, *REPLY_COUNTERS, "learn_enqueued", "learn_enqueued_under_lane")
        counters = {key: hot[key] for key in keys}
        counters.update({
            key: gate[key] for key in (*REPEATER_GATE_COUNTERS, "reply_source_cross_group", "reply_total")
        })
        timings = {}
        for stage in ("bundle", "db_find", "sql_total", "select"):
            for pct in ("p50", "p95"):
                key = f"{stage}_ms_{pct}"
                if hot.get(key) is not None:
                    timings[key] = hot[key]
        response.headers["Cache-Control"] = "no-store"
        return {
            "ok": True,
            "data": {
                **repeater_dispatch_snapshot(),
                "counters": counters,
                "timings": timings,
                "recent": recent_repeater_records(include_content=include_content),
                "latency": repeater_timeline.percentiles(),
            },
        }

    @router.get(f"{x}/repeater-metrics/group", response_model=_ApiOkResponse[RepeaterGroupReport])
    async def repeater_group(
        response: Response, group_id: int = Query(gt=0, lt=2**63), replay: bool = False
    ) -> dict[str, Any]:
        from pallas.core.platform.ingress.repeater_groups import group_report

        response.headers["Cache-Control"] = "no-store"
        return {"ok": True, "data": await group_report(group_id, replay=replay)}

    @router.post(f"{x}/repeater-metrics/search", response_model=_ApiOkResponse[RepeaterArchiveSearchData])
    async def repeater_archive_search(body: RepeaterArchiveSearch, response: Response) -> dict[str, Any]:
        from pallas.core.foundation.repeater_archive import search_records

        response.headers["Cache-Control"] = "no-store"
        if body.message_id == 0:
            raise HTTPException(status_code=422, detail="消息 ID 不能为 0")
        if any(
            value is not None and not -(2**63) <= value < 2**63
            for value in (body.message_id, body.bot_id, body.group_id)
        ):
            raise HTTPException(status_code=422, detail="ID 超出范围")
        return {"ok": True, "data": await asyncio.to_thread(search_records, **body.model_dump())}

    @router.get(f"{x}/repeater-metrics/trace", response_model=_ApiOkResponse[RepeaterTraceData])
    async def repeater_trace(
        response: Response,
        group_id: int = Query(gt=0),
        bot_id: int = Query(gt=0),
        message_id: int = Query(),
        include_content: bool = Query(default=False),
    ) -> dict[str, Any]:
        from pallas.core.foundation.repeater_archive import read_record
        from pallas.core.platform.ingress.repeater_timeline import (
            message_preview_enabled,
            snapshot,
            snapshot_message_preview,
        )
        from pallas.core.platform.ingress.reply_coordination import decision_trace
        from pallas.core.platform.multi_bot.group_online_cache import recent_local_group_bot_ids

        response.headers["Cache-Control"] = "no-store"
        if not message_id:
            raise HTTPException(status_code=422, detail="消息 ID 不能为 0")
        if any(not -(2**63) <= value < 2**63 for value in (message_id, bot_id, group_id)):
            raise HTTPException(status_code=422, detail="ID 超出范围")
        stages = {}
        timeline = None
        preview = None
        if str(bot_id) in get_bots() and bot_id in recent_local_group_bot_ids(group_id):
            key = (group_id, message_id, bot_id)
            stages = decision_trace(group_id, message_id).get(bot_id, {})
            timeline = snapshot(key)
            if include_content and timeline is not None:
                preview = snapshot_message_preview(key)
        archived = False
        if timeline is None:
            record = await asyncio.to_thread(read_record, group_id, message_id, bot_id)
            if record is not None:
                timeline, archive_preview = record
                stages = timeline.pop("decision_stages", {})
                preview = archive_preview if include_content else None
                archived = True
        return {
            "ok": True,
            "data": {
                "archived": archived,
                "stages": stages,
                "timeline": timeline,
                "preview_enabled": message_preview_enabled(),
                "message_preview": preview,
            },
        }

    @router.get(f"{x}/repeater-metrics/history", include_in_schema=True)
    async def _repeater_metrics_history(limit: int = Query(default=168, ge=1, le=24 * 30)) -> JSONResponse:
        from .repeater_metrics_history import read_recent_repeater_metrics_history

        async def _load() -> list[dict[str, Any]]:
            return read_recent_repeater_metrics_history(limit=limit)

        data = await cached_read(
            key=f"repeater-metrics-history:{int(limit)}",
            loader=_load,
            ttl_sec=2.0,
            stale_sec=8.0,
        )
        return JSONResponse({"ok": True, "data": data})

    @router.get(
        f"{x}/ingress-dispatch",
        include_in_schema=True,
        response_model=_ApiOkResponse[_IngressDispatchData],
    )
    async def _ingress_dispatch_metrics() -> dict[str, Any]:
        from pallas.core.platform.shard.dispatch_observability import aggregate_ingress_dispatch

        async def _load() -> dict[str, Any]:
            return aggregate_ingress_dispatch()

        data = await cached_read(key="ingress-dispatch", loader=_load, ttl_sec=2.0, stale_sec=8.0)
        return {"ok": True, "data": data}

    @router.get(
        f"{x}/ingress-dispatch/history",
        include_in_schema=True,
        response_model=_ApiOkResponse[_IngressDispatchHistoryData],
    )
    async def _ingress_dispatch_history(
        window_sec: int = Query(default=3600, ge=15 * 60, le=7 * 24 * 60 * 60),
    ) -> dict[str, Any]:
        from .ingress_metrics_history import read_ingress_metrics_history

        bucket_sec = (
            15
            if window_sec <= 60 * 60
            else 60
            if window_sec <= 6 * 60 * 60
            else 300
            if window_sec <= 24 * 60 * 60
            else 1800
        )

        async def _load() -> dict[str, Any]:
            return await asyncio.to_thread(read_ingress_metrics_history, window_sec=window_sec, bucket_sec=bucket_sec)

        data = await cached_read(key=f"ingress-dispatch-history:{window_sec}", loader=_load, ttl_sec=2.0, stale_sec=8.0)
        return {"ok": True, "data": data}

    @router.get(f"{x}/bots", include_in_schema=True)
    async def _bots() -> JSONResponse:
        data = await load_bots()
        return JSONResponse({"ok": True, "data": data})

    @router.get(
        f"{x}/plugin-config-hint",
        include_in_schema=True,
    )
    async def _plugin_config_hint() -> JSONResponse:
        return JSONResponse({
            "ok": True,
            "data": {
                "message": "",
            },
        })

"""Pallas-Bot WebUI console API: AI extension routes."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from fastapi import APIRouter, Header, HTTPException, Query
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from packages.pb_webui.console_openapi_models import _ApiOkResponse
from pallas.console.cli.media_redis_install import MediaRedisPlan  # noqa: TC001 - Pydantic resolves at runtime
from pallas.console.cli.media_redis_runtime import MediaRedisError
from pallas.console.webui.ai_install_progress import InstallJobSnapshot
from pallas.console.webui.media_capability_prepare import MediaCapability  # noqa: TC001 - Pydantic resolves at runtime
from pallas.console.webui.media_install_preflight import DiskVolume  # noqa: TC001 - Pydantic resolves at runtime
from pallas.console.webui.media_readiness import MediaReadinessCheck, MediaReadinessData
from pallas.console.webui.media_redis_settings import RedisProbeResult, RedisSettingsSnapshot
from pallas.console.webui.media_token_sync import MediaTokenSyncResult

from .console_read_cache import cached_read, drop_read_cache
from .data_dir import pb_webui_data_dir
from .extended_common import (
    check_pallas_write_token,
)
from .manager import pallas_bot_repo_root

if TYPE_CHECKING:
    from pallas.console.webui.media_install_preflight import InstallPreflight

    from .config import Config


def _ai_extension_config_path():
    return pb_webui_data_dir() / "ai_extension.json"


def _ai_extension_log_roots() -> list[Path]:
    from pallas.console.web.ai_extension_logs import ai_extension_log_roots

    return ai_extension_log_roots(pallas_bot_repo_root())


def _is_allowed_log_path(path_s: str) -> bool:
    from pallas.console.web.ai_extension_logs import is_allowed_log_path

    return is_allowed_log_path(path_s, _ai_extension_log_roots())


def _normalize_ai_extension_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    d = raw or {}
    base_url = str(d.get("base_url", "")).strip() or "http://127.0.0.1:9099"
    api_prefix = str(d.get("api_prefix", "")).strip() or "/api"
    if not api_prefix.startswith("/"):
        api_prefix = "/" + api_prefix
    token = str(d.get("token", "")).strip()
    health_paths_raw = d.get("health_paths", ["/health"])
    if isinstance(health_paths_raw, list):
        health_paths = [str(x).strip() for x in health_paths_raw if str(x).strip()]
    else:
        health_paths = ["/health"]
    if not health_paths:
        health_paths = ["/health"]
    from pallas.console.web.ai_extension_logs import normalize_ai_extension_log_paths

    root = pallas_bot_repo_root()
    log_paths = normalize_ai_extension_log_paths(d, bot_repo_root=root)
    uvicorn_log_file = log_paths["uvicorn_log_file"]
    celery_log_file = log_paths["celery_log_file"]
    celery_media_log_file = log_paths["celery_media_log_file"]
    timeout_sec = d.get("timeout_sec", 8)
    try:
        timeout_i = int(timeout_sec)
    except (TypeError, ValueError):
        timeout_i = 8
    timeout_i = max(2, min(timeout_i, 30))
    return {
        "base_url": base_url.rstrip("/"),
        "api_prefix": api_prefix,
        "token": token,
        "health_paths": health_paths,
        "uvicorn_log_file": uvicorn_log_file,
        "celery_log_file": celery_log_file,
        "celery_media_log_file": celery_media_log_file,
        "celery_fast_log_file": log_paths["celery_fast_log_file"],
        "timeout_sec": timeout_i,
    }


def load_raw_ai_extension_config() -> dict[str, Any]:
    path = _ai_extension_config_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _load_ai_extension_config() -> dict[str, Any]:
    return _normalize_ai_extension_config(load_raw_ai_extension_config())


def _save_ai_extension_config(data: dict[str, Any], *, supplied: set[str] | None = None) -> dict[str, Any]:
    from pallas.console.web.ai_extension_logs import LOG_FIELDS

    old = load_raw_ai_extension_config()
    old_normalized = _normalize_ai_extension_config(old)
    clean = _normalize_ai_extension_config(data)
    for field in LOG_FIELDS.values():
        old_explicit = str(old.get(field, "")).strip()
        value = str(data.get(field, "")).strip()
        if supplied is not None and field not in supplied:
            value = old_explicit
        elif not old_explicit and value == old_normalized[field]:
            # UI 会原样提交 GET 中的默认探测值；不要将其冻结为显式配置。
            value = ""
        clean[field] = value
    path = _ai_extension_config_path()
    path.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
    return _normalize_ai_extension_config(clean)


def _same_origin(url_a: str, url_b: str) -> bool:
    import urllib.parse

    a = urllib.parse.urlparse(url_a)
    b = urllib.parse.urlparse(url_b)
    return (a.scheme, a.hostname, a.port) == (b.scheme, b.hostname, b.port)


def build_same_origin_opener(base_url: str):
    """禁止跨 origin 重定向（避免 Authorization 随重定向泄漏到其它主机）。"""
    import urllib.parse
    import urllib.request

    class _SameOriginRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, N802
            if not _same_origin(req.full_url, newurl):
                return None
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    handlers: list[Any] = [_SameOriginRedirect()]
    host = urllib.parse.urlparse(base_url).hostname or ""
    if host in {"127.0.0.1", "::1", "localhost"}:
        handlers.append(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(*handlers)


async def ai_extension_http_json(
    *,
    method: Literal["GET", "POST"],
    path: str,
    body: dict[str, Any] | None = None,
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    import urllib.error
    import urllib.request

    if cfg is None:
        cfg = _load_ai_extension_config()
    base = str(cfg["base_url"]).rstrip("/")
    api_prefix = str(cfg.get("api_prefix", "/api")).strip() or "/api"
    if not api_prefix.startswith("/"):
        api_prefix = "/" + api_prefix
    merged_path = f"{api_prefix.rstrip('/')}/{path.lstrip('/')}"
    p = merged_path if merged_path.startswith("/") else f"/{merged_path}"
    url = f"{base}{p}"
    headers = {"Content-Type": "application/json"}
    if cfg.get("token"):
        headers["Authorization"] = f"Bearer {cfg['token']}"
    data_b = json.dumps(body or {}).encode("utf-8") if method == "POST" else None
    req = urllib.request.Request(url, method=method, headers=headers, data=data_b)

    def _do() -> tuple[int, str]:
        with build_same_origin_opener(base).open(req, timeout=float(cfg["timeout_sec"])) as resp:
            status_code = int(getattr(resp, "status", 200) or 200)
            if path.startswith("ops/logs?"):
                # AI 端日志尾部最多 256 KiB；JSON 可能转义控制字符。
                raw = resp.read(2 * 1024 * 1024 + 1)
                if len(raw) > 2 * 1024 * 1024:
                    raise ValueError("AI log response too large")
            else:
                raw = resp.read()
            return status_code, raw.decode("utf-8", errors="ignore")

    try:
        status_code, txt = await asyncio.to_thread(_do)
        try:
            data = json.loads(txt) if txt else {}
        except Exception:  # noqa: BLE001
            data = {"raw": txt}
        return {"ok": 200 <= status_code < 300, "status_code": status_code, "url": url, "data": data, "error": None}
    except urllib.error.HTTPError as e:
        return {
            "ok": False,
            "status_code": int(getattr(e, "code", 0) or 0),
            "url": url,
            "data": {},
            "error": str(e),
        }
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "status_code": None, "url": url, "data": {}, "error": str(e)}


class _AiExtensionConfigBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_url: str = Field(min_length=7, max_length=200)
    api_prefix: str = Field(default="/api", min_length=1, max_length=50)
    token: str = Field(
        default="",
        max_length=300,
        description="Bearer Token；须与 AI 侧 PALLAS_AI_API_TOKEN 一致，供 /api/ops/logs 等 HTTP 回退鉴权",
    )
    health_paths: list[str] = Field(default_factory=lambda: ["/health"], max_length=8)
    uvicorn_log_file: str = Field(default="", max_length=500)
    celery_log_file: str = Field(default="", max_length=500)
    celery_media_log_file: str = Field(default="", max_length=500)
    celery_fast_log_file: str = Field(default="", max_length=500)
    timeout_sec: int = Field(default=8, ge=2, le=30)


class AiExtensionLogData(BaseModel):
    kind: Literal["uvicorn", "celery", "celery-media", "celery-fast"]
    path: str
    lines: list[str]
    error: str | None
    source: Literal["local", "remote", "none"]
    code: (
        Literal[
            "auth_failed",
            "unsupported_source",
            "remote_unavailable",
            "log_missing",
            "path_denied",
            "log_unreadable",
        ]
        | None
    ) = None
    retryable: bool | None = None


class _AiNcmSendSmsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    phone: str = Field(min_length=5, max_length=32)
    ctcode: int = Field(default=86, ge=1, le=999)


class _AiNcmVerifySmsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    phone: str = Field(min_length=5, max_length=32)
    captcha: str = Field(min_length=2, max_length=16)
    ctcode: int = Field(default=86, ge=1, le=999)


class _AiDirectoryBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["browse", "register", "manage", "unmanage"]
    path: str = Field(max_length=4096)
    expected: str = ""
    installed: bool | None = None
    confirm: bool = False


class _AiInstallBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["clone", "bootstrap", "clone_and_bootstrap", "update"] = "clone_and_bootstrap"
    no_start: bool = False
    # 兼容旧客户端；bootstrap 已固定媒体栈，以下两项忽略
    remote_only: bool = False
    with_media: bool = True
    use_gpu: bool = False
    prepare_media_token: bool = False
    prepare_capabilities: list[MediaCapability] = Field(default_factory=list, max_length=4)
    plan_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")


class _AiReadinessProbeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    capabilities: list[MediaCapability] = Field(min_length=1, max_length=4)


class _AiInstallPlanData(BaseModel):
    plan_id: str
    expires_at: float
    steps: list[str]
    preflight: list[MediaReadinessCheck]
    blocked_reasons: list[str]
    disk_bytes: int | None = None
    download_bytes: int | None = None
    starts_runtime: bool
    warnings: list[str] = Field(default_factory=list)
    disk_volumes: list[DiskVolume] = Field(default_factory=list)
    manifest_version: str | None = None
    target_version: str | None = None
    selected_capabilities: list[MediaCapability] = Field(default_factory=list)
    device: Literal["cpu", "gpu"] = "cpu"
    extension_action: Literal["none", "prepare"] = "none"
    restart_scope: Literal["none", "runtime"] = "none"
    redis: MediaRedisPlan | None = None


class _MediaRedisTestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str | None = Field(default=None, min_length=1, max_length=4096)
    revision: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class _MediaRedisSaveBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(min_length=1, max_length=4096)
    revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    confirmed: Literal[True]


_MEDIA_REDIS_BAD_INPUT = {"redis_config_invalid", "redis_target_forbidden", "redis_special_connection"}
_MEDIA_REDIS_CONFLICT = {
    "redis_revision_stale",
    "redis_settings_readonly",
    "redis_deployment_managed",
    "redis_target_untrusted",
    "redis_external_required",
    "redis_operation_busy",
    "redis_runtime_unknown",
    "redis_runtime_running",
    "redis_recovery_pending",
    "redis_environment_maintained",
    "redis_managed_maintained",
    "redis_remote_maintained",
    "redis_configuration_conflict",
    "redis_drain_unknown",
    "redis_tasks_pending",
    "redis_clients_active",
    "redis_gpu_lock_active",
    "redis_write_recheck",
}


def _media_redis_error(exc: Exception) -> HTTPException:
    code = str(exc) if isinstance(exc, MediaRedisError) else ""
    if code in _MEDIA_REDIS_BAD_INPUT:
        status = 422
    elif code in _MEDIA_REDIS_CONFLICT:
        status = 409
    elif code == "redis_connection_failed":
        status = 400
    else:
        status, code = 503, "redis_settings_unavailable"
    return HTTPException(status_code=status, detail={"code": code, "message": "媒体 Redis 操作未完成；请核对设置"})


def _install_signature(body: _AiInstallBody) -> str:
    options = body.model_dump(exclude={"plan_id"})
    options["prepare_capabilities"] = sorted(set(body.prepare_capabilities))
    return json.dumps(options, sort_keys=True, separators=(",", ":"))


def _install_config_revision() -> tuple[Any, ...]:
    import os

    from pallas.console.cli.ai_ops import management_path, resolve_ai_repo_root
    from pallas.console.cli.ai_supervisor import resolve_configured_ai_endpoint
    from pallas.console.webui.ai_install_writeback import ai_extension_config_path
    from pallas.core.foundation.config.repo_settings import repo_settings_disk_revision

    root = resolve_ai_repo_root()
    paths = [
        management_path(),
        ai_extension_config_path(read_only=True),
        *((root / ".env",) if root is not None else ()),
    ]
    stamps = []
    for path in paths:
        try:
            st = path.stat()
            stamps.append((st.st_ino, st.st_mtime_ns, st.st_size, hashlib.sha256(path.read_bytes()).digest()))
        except FileNotFoundError:
            stamps.append(None)
    return (
        str(root),
        resolve_configured_ai_endpoint(read_only=True),
        repo_settings_disk_revision(),
        tuple(stamps),
        hashlib.sha256(json.dumps(dict(os.environ), sort_keys=True).encode()).digest(),
    )


def _install_preflight(body: _AiInstallBody) -> tuple[InstallPreflight, tuple[Any, ...]]:
    from pallas.console.webui.media_install_preflight import install_preflight

    before = _install_config_revision()
    result = install_preflight(
        action=body.action,
        use_gpu=body.use_gpu,
        no_start=body.no_start,
        prepare_capabilities=body.prepare_capabilities,
        prepare_media_token=body.prepare_media_token,
    )
    if before != _install_config_revision():
        raise HTTPException(
            status_code=409, detail={"code": "plan_stale", "message": "配置正在变化，请重新预览安装计划"}
        )
    return result, (before, result.revision)


def _validate_install_options(body: _AiInstallBody) -> None:
    init_actions = ("bootstrap", "clone_and_bootstrap")
    if body.prepare_media_token and body.action not in init_actions:
        raise HTTPException(status_code=422, detail="仅初始化安装支持同时对齐媒体凭据；其它情况请使用显式修复")
    if body.prepare_capabilities and (body.action not in init_actions or body.no_start or not body.prepare_media_token):
        raise HTTPException(status_code=422, detail="准备能力仅支持同时对齐凭据并启动受控本机服务")


class _AiRuntimeControlBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # 兼容旧客户端；启动固定 media + api
    with_media: bool = True


class _AiRuntimeCallbackBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    host: str | None = None
    port: int | None = Field(default=None, ge=1, le=65535)
    align: bool = False
    restart_media: bool = True


class _AiExtensionTestData(BaseModel):
    ok: bool
    status_code: int | None = None
    health_url: str = ""
    tried_urls: list[str] = Field(default_factory=list)
    error: str | None = None
    media_tasks: dict[str, Any] | None = None
    llm_detail: str | None = None
    image_circuit: dict[str, Any] | None = None
    llm_health: dict[str, Any] | None = None
    tts_health: dict[str, Any] | None = None


def register_ai_extension_router(
    router: APIRouter,
    *,
    x: str,
    plugin_config: Config,
    router_pub: APIRouter | None = None,
) -> None:
    """Register console routes."""

    install_mutation_lock = asyncio.Lock()
    # Previews are not jobs or durable approval. A restart invalidates them.
    install_plans: dict[str, tuple[float, str, tuple[Any, ...], bool]] = {}
    active_install_request: tuple[str, str] | None = None
    executed_plans: dict[str, tuple[str, str, str]] = {}

    async def ensure_no_pending_install_recovery() -> None:
        from pallas.console.webui.ai_install_progress import get_latest_ai_install_job
        from pallas.console.webui.media_token_sync import media_token_recovery_status

        latest = get_latest_ai_install_job()
        recovery_id = latest.job_id if latest else ""
        status = await asyncio.to_thread(media_token_recovery_status, recovery_id=recovery_id)
        if status["pending"]:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "config_pending",
                    "message": "存在未完成的配置恢复任务；请先复检或回退配置",
                    "job_id": recovery_id or None,
                },
            )

    @router.get(f"{x}/ai-extension/config", include_in_schema=True)
    async def _ai_extension_get() -> JSONResponse:
        from packages.pb_webui import extended_api as ext

        return JSONResponse({"ok": True, "data": ext._load_ai_extension_config()})

    @router.put(f"{x}/ai-extension/config", include_in_schema=True)
    async def _ai_extension_put(
        body: _AiExtensionConfigBody,
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_pallas_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.console.webui.ai_install_writeback import (
            sync_ai_server_from_extension_base_url,
            sync_tts_token_from_extension_token,
        )
        from pallas.console.webui.media_token_sync import media_token_config_lock

        with media_token_config_lock():
            clean = _save_ai_extension_config(body.model_dump(), supplied=body.model_fields_set)
            synced = sync_ai_server_from_extension_base_url(str(clean.get("base_url") or ""))
            synced_token = sync_tts_token_from_extension_token(str(clean.get("token") or ""))
        drop_read_cache(("ai_extension_readiness",))
        return JSONResponse({
            "ok": True,
            "data": clean,
            "synced_ai_server": synced,
            "synced_tts_token": synced_token,
        })

    @router.post(
        f"{x}/ai-extension/test",
        include_in_schema=True,
        response_model=_ApiOkResponse[_AiExtensionTestData],
    )
    async def _ai_extension_test() -> dict[str, Any]:
        import json
        import urllib.error
        import urllib.request

        from packages.pb_webui import extended_api as ext

        cfg = ext._load_ai_extension_config()
        tried_urls: list[str] = []
        headers: dict[str, str] = {}
        if cfg.get("token"):
            headers["Authorization"] = f"Bearer {cfg['token']}"
        base = str(cfg["base_url"]).rstrip("/")
        paths = [str(x) for x in cfg.get("health_paths", []) if str(x).strip()]
        last_error = "未命中可用健康检查地址"
        last_status: int | None = None
        last_url = ""
        last_media_tasks: dict[str, int] | None = None
        last_llm_detail: str | None = None
        last_image_circuit: dict[str, object] | None = None
        last_llm_health: dict[str, object] | None = None
        last_tts_health: dict[str, object] | None = None
        health_opener = build_same_origin_opener(base)

        def parse_health_payload(
            payload: object,
        ) -> tuple[
            dict[str, Any] | None,
            str | None,
            dict[str, object] | None,
            dict[str, object] | None,
            dict[str, object] | None,
        ]:
            from pallas.product.llm.ai_health_parse import (
                image_health_circuit,
                llm_health_runtime_detail,
                llm_health_summary,
                parse_media_tasks,
                tts_health_summary,
            )

            media_tasks = parse_media_tasks(payload)
            llm_detail = llm_health_runtime_detail(payload)
            image_circuit = image_health_circuit(payload)
            llm_health = llm_health_summary(payload)
            tts_health = tts_health_summary(payload)
            return media_tasks, llm_detail, image_circuit, llm_health, tts_health

        for p in paths:
            pp = p if p.startswith("/") else f"/{p}"
            health_url = f"{base}{pp}"
            tried_urls.append(health_url)
            req = urllib.request.Request(health_url, method="GET", headers=headers)

            def _do_request(
                _req=req,
            ) -> tuple[
                int,
                dict[str, Any] | None,
                str | None,
                dict[str, object] | None,
                dict[str, object] | None,
                dict[str, object] | None,
            ]:
                with health_opener.open(_req, timeout=float(cfg["timeout_sec"])) as resp:
                    status_code = int(getattr(resp, "status", 200) or 200)
                    media_tasks = None
                    llm_detail = None
                    image_circuit = None
                    llm_health = None
                    tts_health = None
                    try:
                        body_text = resp.read().decode("utf-8", errors="replace")
                        (
                            media_tasks,
                            llm_detail,
                            image_circuit,
                            llm_health,
                            tts_health,
                        ) = parse_health_payload(json.loads(body_text))
                    except (json.JSONDecodeError, UnicodeError, ValueError, TypeError):
                        pass
                    return status_code, media_tasks, llm_detail, image_circuit, llm_health, tts_health

            try:
                (
                    status_code,
                    media_tasks,
                    llm_detail,
                    image_circuit,
                    llm_health,
                    tts_health,
                ) = await asyncio.to_thread(_do_request)
                if 200 <= status_code < 300:
                    return {
                        "ok": True,
                        "data": {
                            "ok": True,
                            "status_code": status_code,
                            "health_url": health_url,
                            "tried_urls": tried_urls,
                            "error": None,
                            "media_tasks": media_tasks,
                            "llm_detail": llm_detail,
                            "image_circuit": image_circuit,
                            "llm_health": llm_health,
                            "tts_health": tts_health,
                        },
                    }
                last_status = status_code
                last_error = f"HTTP {status_code}"
                last_url = health_url
                last_media_tasks = media_tasks
                last_llm_detail = llm_detail
                last_image_circuit = image_circuit
                last_llm_health = llm_health
                last_tts_health = tts_health
            except urllib.error.HTTPError as e:
                last_status = int(getattr(e, "code", 0) or 0)
                last_error = str(e)
                # 失败时保留首次尝试地址，避免末尾兼容路径（如 /api/health）掩盖规范 /health
                if not last_url:
                    last_url = health_url
                try:
                    body_text = e.read().decode("utf-8", errors="replace")
                    (
                        last_media_tasks,
                        last_llm_detail,
                        last_image_circuit,
                        last_llm_health,
                        last_tts_health,
                    ) = parse_health_payload(json.loads(body_text))
                except (json.JSONDecodeError, UnicodeError, ValueError, TypeError):
                    last_media_tasks = None
                    last_llm_detail = None
                    last_image_circuit = None
                    last_llm_health = None
                    last_tts_health = None
            except Exception as e:  # noqa: BLE001
                last_status = None
                last_error = str(e)
                if not last_url:
                    last_url = health_url
        if not last_url and tried_urls:
            last_url = tried_urls[0]
        return {
            "ok": True,
            "data": {
                "ok": False,
                "status_code": last_status,
                "health_url": last_url,
                "tried_urls": tried_urls,
                "error": last_error,
                "media_tasks": last_media_tasks,
                "llm_detail": last_llm_detail,
                "image_circuit": last_image_circuit,
                "llm_health": last_llm_health,
                "tts_health": last_tts_health,
            },
        }

    async def _ai_extension_http_json(
        *,
        method: Literal["GET", "POST"],
        path: str,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        import urllib.error
        import urllib.request

        from packages.pb_webui import extended_api as ext

        cfg = ext._load_ai_extension_config()
        base = str(cfg["base_url"]).rstrip("/")
        api_prefix = str(cfg.get("api_prefix", "/api")).strip() or "/api"
        if not api_prefix.startswith("/"):
            api_prefix = "/" + api_prefix
        merged_path = f"{api_prefix.rstrip('/')}/{path.lstrip('/')}"
        p = merged_path if merged_path.startswith("/") else f"/{merged_path}"
        url = f"{base}{p}"
        headers = {"Content-Type": "application/json"}
        if cfg.get("token"):
            headers["Authorization"] = f"Bearer {cfg['token']}"
        data_b = json.dumps(body or {}).encode("utf-8") if method == "POST" else None
        req = urllib.request.Request(url, method=method, headers=headers, data=data_b)

        def _do() -> tuple[int, str]:
            with build_same_origin_opener(base).open(req, timeout=float(cfg["timeout_sec"])) as resp:
                status_code = int(getattr(resp, "status", 200) or 200)
                txt = resp.read().decode("utf-8", errors="ignore")
                return status_code, txt

        try:
            status_code, txt = await asyncio.to_thread(_do)
            try:
                data = json.loads(txt) if txt else {}
            except Exception:  # noqa: BLE001
                data = {"raw": txt}
            return {"ok": 200 <= status_code < 300, "status_code": status_code, "url": url, "data": data, "error": None}
        except urllib.error.HTTPError as e:
            return {
                "ok": False,
                "status_code": int(getattr(e, "code", 0) or 0),
                "url": url,
                "data": {},
                "error": str(e),
            }
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "status_code": None, "url": url, "data": {}, "error": str(e)}

    @router.get(
        f"{x}/ai-extension/logs",
        include_in_schema=True,
        response_model=_ApiOkResponse[AiExtensionLogData],
    )
    async def _ai_extension_logs(
        kind: Literal["uvicorn", "celery", "celery-media", "celery-fast"] = Query(default="uvicorn"),
        n: int = Query(default=200, ge=1, le=2000),
    ) -> JSONResponse:
        from packages.pb_webui import extended_api as ext
        from pallas.console.web.ai_extension_log_read import read_ai_extension_logs_payload

        cfg = ext._load_ai_extension_config()
        data = await read_ai_extension_logs_payload(
            cfg,
            kind,
            n,
            http_json=partial(ai_extension_http_json, cfg=cfg),
            is_allowed_log_path=_is_allowed_log_path,
        )
        return JSONResponse({"ok": True, "data": data})

    @router.get(f"{x}/ai-extension/logs/stream", include_in_schema=True)
    async def _ai_extension_logs_stream(
        kind: Literal["uvicorn", "celery", "celery-media", "celery-fast"] = Query(default="uvicorn"),
        last_event_id: int | None = Query(
            default=None,
            description="断点续传：仅发送字节偏移大于该值的新行",
        ),
        last_event_id_header: int | None = Header(default=None, alias="Last-Event-ID"),
    ) -> StreamingResponse:
        from packages.pb_webui import extended_api as ext
        from pallas.console.web.ai_extension_log_remote import iter_remote_ai_extension_logs_sse, log_error
        from pallas.console.web.ai_extension_logs import (
            reselect_empty_local_api_log,
            resolve_log_path_for_kind,
        )
        from pallas.console.web.ai_log_sse import _sse_data, iter_ai_log_file_sse, log_path_present

        cfg = ext._load_ai_extension_config()
        path_s = resolve_log_path_for_kind(cfg, kind)
        resume_id = last_event_id if last_event_id is not None else last_event_id_header
        if path_s and not _is_allowed_log_path(path_s):

            async def _denied() -> Any:
                error = log_error(kind, path_s, "local", "path_denied")
                yield _sse_data({"type": "error", **{k: v for k, v in error.items() if k != "lines"}})

            stream = _denied()
        elif path_s and await asyncio.to_thread(log_path_present, Path(path_s)):
            stream = iter_ai_log_file_sse(
                Path(path_s),
                kind=kind,
                last_event_id=resume_id,
                allowed=_is_allowed_log_path,
                reselect_empty=(lambda: reselect_empty_local_api_log(cfg, path_s, _ai_extension_log_roots()))
                if kind == "uvicorn"
                else None,
            )
        else:
            stream = iter_remote_ai_extension_logs_sse(
                cfg,
                kind,
                http_json=partial(ai_extension_http_json, cfg=cfg),
            )
        return StreamingResponse(
            stream,
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @router.get(
        f"{x}/ai-extension/readiness",
        include_in_schema=True,
        response_model=_ApiOkResponse[MediaReadinessData],
    )
    async def _ai_extension_readiness() -> dict[str, Any]:
        from pallas.console.webui.media_readiness import media_readiness

        data = await cached_read(key="ai_extension_readiness", loader=media_readiness, ttl_sec=5.0, stale_sec=0.0)
        return {"ok": True, "data": data}

    readiness_probe_lock = asyncio.Lock()

    @router.post(
        f"{x}/ai-extension/readiness/probe", include_in_schema=True, response_model=_ApiOkResponse[MediaReadinessData]
    )
    async def _ai_extension_readiness_probe(
        body: _AiReadinessProbeBody,
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> dict[str, Any]:
        check_pallas_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.console.webui.media_probe_client import fetch_probe
        from pallas.console.webui.media_readiness import media_readiness

        if readiness_probe_lock.locked():
            raise HTTPException(status_code=409, detail={"code": "probe_busy", "message": "已有能力探测正在运行"})
        async with readiness_probe_lock:
            evidence = await fetch_probe(selected=body.capabilities, explicit=True)
            data = await media_readiness(probe_data=evidence)
        drop_read_cache(("ai_extension_readiness",))
        return {"ok": True, "data": data}

    redis_probe_lock = asyncio.Lock()
    last_redis_probe = -10.0

    @router.get(f"{x}/ai-extension/redis", response_model=_ApiOkResponse[RedisSettingsSnapshot])
    async def _ai_extension_redis() -> dict[str, Any]:
        from pallas.console.webui.ai_install_progress import get_active_ai_install_job
        from pallas.console.webui.media_probe_client import fetch_probe
        from pallas.console.webui.media_redis_settings import read_settings

        async def load() -> RedisSettingsSnapshot:
            return (await asyncio.to_thread(read_settings, probe=True)).snapshot

        data = await cached_read(key="ai_extension_redis", loader=load, ttl_sec=5, stale_sec=0)
        if install_mutation_lock.locked() or get_active_ai_install_job() is not None:
            data = data.model_copy(update={"editable": False, "readonly_reason": "redis_operation_busy"})
        if data.running:
            proof = await fetch_probe()
            observed = [row.get("queue_consumer") for row in proof.get("capabilities", {}).values()]
            confirmed = (
                False
                if "failed" in observed
                else True
                if observed and all(status == "passed" for status in observed)
                else None
            )
            data = data.model_copy(update={"consumers_ok": confirmed})
        return {"ok": True, "data": data}

    @router.post(f"{x}/ai-extension/redis/test", response_model=_ApiOkResponse[RedisProbeResult])
    async def _ai_extension_redis_test(
        body: _MediaRedisTestBody,
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> dict[str, Any]:
        nonlocal last_redis_probe
        check_pallas_write_token(plugin_config, x_pallas_token=x_pallas_token, token=None)
        from pallas.console.webui.media_redis_settings import candidate_probe

        if redis_probe_lock.locked() or time.monotonic() - last_redis_probe < 1:
            raise HTTPException(status_code=429, detail={"code": "redis_probe_busy", "message": "请稍后再测试连接"})
        async with redis_probe_lock:
            last_redis_probe = time.monotonic()
            try:
                result = await asyncio.to_thread(candidate_probe, body.url, body.revision)
            except Exception as exc:
                raise _media_redis_error(exc) from None
        if body.url is None:
            drop_read_cache(("ai_extension_readiness", "ai_extension_redis"))
        return {"ok": True, "data": result}

    @router.put(f"{x}/ai-extension/redis", response_model=_ApiOkResponse[RedisSettingsSnapshot])
    async def _ai_extension_redis_put(
        body: _MediaRedisSaveBody,
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> dict[str, Any]:
        check_pallas_write_token(plugin_config, x_pallas_token=x_pallas_token, token=None)
        from pallas.console.webui.ai_install_progress import get_active_ai_install_job
        from pallas.console.webui.media_redis_settings import save_connection

        if install_mutation_lock.locked() or readiness_probe_lock.locked() or redis_probe_lock.locked():
            raise _media_redis_error(MediaRedisError("redis_operation_busy"))
        async with install_mutation_lock, redis_probe_lock:
            try:
                if get_active_ai_install_job() is not None:
                    raise MediaRedisError("redis_operation_busy")
                await ensure_no_pending_install_recovery()
                data = await asyncio.to_thread(save_connection, body.url, body.revision)
            except HTTPException:
                raise
            except Exception as exc:
                raise _media_redis_error(exc) from None
            install_plans.clear()
            drop_read_cache(("ai_extension_readiness", "ai_extension_redis"))
        return {"ok": True, "data": data}

    @router.post(f"{x}/ai-extension/directory")
    async def _ai_directory(
        body: _AiDirectoryBody,
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> dict[str, Any]:
        check_pallas_write_token(plugin_config, x_pallas_token=x_pallas_token, token=None)
        from pallas.console.cli.ai_install import forbid_ai_clone
        from pallas.console.cli.ai_management import browse_roots, change_management, register_root

        if forbid_ai_clone(read_only=True):
            raise HTTPException(status_code=403, detail="仅本机源码部署支持选择目录")
        try:
            if body.action == "browse":
                return {"ok": True, "data": await asyncio.to_thread(browse_roots, body.path)}
            if not Path(body.path).is_absolute():
                raise ValueError("请填写服务器绝对路径")
            if body.action == "register":
                return {"ok": True, "data": await asyncio.to_thread(register_root, Path(body.path))}
            if not body.confirm or body.installed is None:
                raise ValueError("请核对目录并确认变更")
            if install_mutation_lock.locked() or readiness_probe_lock.locked() or redis_probe_lock.locked():
                raise HTTPException(status_code=409, detail="媒体服务正在执行操作，请稍后重试")
            async with install_mutation_lock, redis_probe_lock, readiness_probe_lock:
                await ensure_no_pending_install_recovery()
                await asyncio.to_thread(
                    change_management, body.path, body.action == "manage", body.expected, installed=body.installed
                )
                install_plans.clear()
                drop_read_cache(("ai_extension_readiness", "ai_extension_redis"))
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        except (OSError, MediaRedisError):
            raise HTTPException(status_code=409, detail="目录无法访问或媒体服务正忙") from None
        return {"ok": True, "data": {"path": body.path}}

    @router.get(f"{x}/ai-extension/install/status", include_in_schema=True)
    async def _ai_extension_install_status() -> JSONResponse:
        from pallas.console.cli.ai_install import ai_install_status

        data = await asyncio.to_thread(ai_install_status)
        return JSONResponse({"ok": True, "data": data})

    @router.post(
        f"{x}/ai-extension/install/plan",
        include_in_schema=True,
        response_model=_ApiOkResponse[_AiInstallPlanData],
    )
    async def _ai_extension_install_plan(
        body: _AiInstallBody,
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> dict[str, Any]:
        check_pallas_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        _validate_install_options(body)
        result, revision = await asyncio.to_thread(_install_preflight, body)
        checks, reasons = result.checks, result.blockers
        steps = ["preflight"]
        if body.action in ("clone", "clone_and_bootstrap", "update"):
            steps.append("update" if body.action == "update" else "clone")
        if body.action != "clone" and result.redis and result.redis.source in {"external", "managed", "will_create"}:
            steps.append("redis")
        if body.prepare_media_token:
            steps.append("token")
        if body.action != "clone":
            steps.extend(("bootstrap", "writeback"))
        starts_runtime = body.action != "clone" and not body.no_start
        if starts_runtime:
            steps.extend(("start", "verify"))
        if body.prepare_capabilities:
            steps.append("capabilities")
        plan_id = uuid.uuid4().hex
        async with install_mutation_lock:
            now = time.monotonic()
            for key in list(install_plans):
                if install_plans[key][0] <= now:
                    del install_plans[key]
            if len(install_plans) >= 64:
                del install_plans[next(iter(install_plans))]
            install_plans[plan_id] = (now + 300, _install_signature(body), revision, bool(reasons))
        return {
            "ok": True,
            "data": _AiInstallPlanData(
                plan_id=plan_id,
                expires_at=time.time() + 300,
                steps=steps,
                preflight=checks,
                blocked_reasons=reasons,
                starts_runtime=starts_runtime,
                warnings=result.warnings,
                disk_bytes=result.disk_bytes,
                download_bytes=result.download_bytes,
                disk_volumes=result.disk_volumes,
                manifest_version=result.manifest_version,
                target_version=result.target_version,
                selected_capabilities=sorted(set(body.prepare_capabilities)),
                device="gpu" if body.use_gpu else "cpu",
                extension_action="prepare" if body.prepare_capabilities else "none",
                restart_scope="runtime" if starts_runtime else "none",
                redis=result.redis,
            ),
        }

    @router.post(f"{x}/ai-extension/install", include_in_schema=True)
    async def _ai_extension_install(
        body: _AiInstallBody,
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_pallas_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.console.cli.ai_install import (
            clone_ai_repo,
            run_ai_bootstrap_captured,
            update_ai_repo,
        )
        from pallas.console.cli.ai_ops import resolve_ai_repo_root
        from pallas.console.cli.ai_release_archive import (
            install_ai_release_archive,
            managed_release,
            update_ai_release_archive,
        )
        from pallas.console.webui.ai_install_progress import (
            PCT_BOOTSTRAP,
            PCT_CLONE,
            PCT_CLONE_DONE,
            PCT_UPDATE,
            PCT_UPDATE_DONE,
            PCT_WRITEBACK,
            InstallJournalError,
            bootstrap_line_progress,
            create_ai_install_job,
            get_active_ai_install_job,
            run_ai_install_job,
        )
        from pallas.console.webui.media_install_preflight import git_read, verified_source

        nonlocal active_install_request
        _validate_install_options(body)
        signature = _install_signature(body)
        async with install_mutation_lock:
            if body.plan_id and (previous := executed_plans.get(body.plan_id)):
                if previous[1] == signature:
                    return JSONResponse({"ok": True, "data": {"job_id": previous[0], "action": previous[2]}})
                raise HTTPException(
                    status_code=409, detail={"code": "plan_stale", "message": "安装选项已改变，请重新预览"}
                )
            active_job = get_active_ai_install_job()
            if active_job is not None:
                if active_install_request == (active_job.job_id, signature):
                    return JSONResponse({
                        "ok": True,
                        "data": {"job_id": active_job.job_id, "action": active_job.action},
                    })
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "install_conflict",
                        "message": "已有不同的媒体服务安装任务正在执行",
                        "job_id": active_job.job_id,
                    },
                )
            await ensure_no_pending_install_recovery()
            if body.plan_id is not None:
                plan = install_plans.get(body.plan_id)
                if plan is None or plan[0] <= time.monotonic() or plan[1] != signature:
                    raise HTTPException(
                        status_code=409,
                        detail={"code": "plan_stale", "message": "安装计划已过期或选项已改变，请重新预览"},
                    )
            result, current_revision = await asyncio.to_thread(_install_preflight, body)
            if result.blockers:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "preflight_blocked",
                        "message": "安装预检未通过，请检查前置条件",
                        "blocked_reasons": result.blockers,
                    },
                )
            if body.action != "clone" and result.redis and result.redis.source == "will_create" and not body.plan_id:
                raise HTTPException(
                    status_code=409, detail={"code": "plan_stale", "message": "创建专用 Redis 需先确认安装计划"}
                )
            if body.plan_id is not None:
                if plan[2] != current_revision or plan[3]:
                    raise HTTPException(
                        status_code=409, detail={"code": "plan_stale", "message": "安装环境或配置已改变，请重新预览"}
                    )
                del install_plans[body.plan_id]
            from pallas.console.webui.media_install_recovery import install_input_digest

            options = body.model_dump(exclude={"plan_id"})
            try:
                job = create_ai_install_job(
                    body.action,
                    input_digest=install_input_digest(
                        Path(result.revision[0]),
                        body.action,
                        options,
                        release_tag=result.archive.tag if result.archive else None,
                    ),
                    target_version=result.target_version,
                    requested_options=options,
                )
            except InstallJournalError:
                raise HTTPException(
                    status_code=409, detail={"code": "install_recheck", "message": "安装恢复记录需要核对后才能继续"}
                ) from None
            active_install_request = (job.job_id, signature)
            if body.plan_id:
                if len(executed_plans) >= 64:
                    del executed_plans[next(iter(executed_plans))]
                executed_plans[body.plan_id] = (job.job_id, signature, body.action)

        def _runner(j: Any) -> None:
            recovery_pending = False
            ai_root = None
            root_replaced = False
            prepared_redis = None
            from contextlib import ExitStack

            redis_coordination = ExitStack()
            from pallas.console.cli.media_redis_install import (
                local_media_redis,
                media_redis_coordination,
                prepare_install_redis,
                same_selection,
            )
            from pallas.console.cli.media_redis_runtime import MediaRedisError
            from pallas.console.webui.media_token_sync import (
                MediaTokenSyncError,
                align_managed_media_token,
                finish_media_token_sync,
                recover_media_token_sync,
            )

            try:
                if result.redis_decision is not None:
                    # The asynchronous job may start after another process changed
                    # config. The preview and execution recheck are not ownership.
                    if current_revision[0] != _install_config_revision():
                        j.push("failed", error="安装配置在确认后发生变化；请重新预览")
                        return
                    j.redis_plan = result.redis.model_dump() if result.redis is not None else None
                j.push("running", "已核对安装前置条件", progress_percent=5, step="preflight")
                j.result = {"preflight": [item.model_dump() for item in result.checks]}
                j.record_step_evidence(evidence={"passed": True})
                archive = result.archive
                target = Path(result.revision[0])
                if archive and managed_release(target) != result.installed_archive:
                    j.push("failed", error="受管归档在确认后发生变化，请重新预览")
                    return
                update_meta: dict[str, Any] = {}
                if body.action == "update":
                    j.push("running", "正在更新 AI Runtime…", progress_percent=PCT_UPDATE, step="update")
                    if archive:
                        update_meta = update_ai_release_archive(target, archive)
                        root_replaced = True
                    else:
                        update_meta = update_ai_repo(expected_ref=result.target_version)
                    ai_root = Path(str(update_meta["ai_root"]))
                    if result.target_version and (
                        update_meta.get("after") != result.target_version
                        or archive
                        and verified_source(ai_root, archive=archive) != result.target_version
                    ):
                        j.push("failed", error="目标版本在确认后发生变化；请重新预览", result=j.result)
                        return
                    changed = bool(update_meta.get("changed"))
                    msg = f"已更新至 {update_meta.get('after', '')[:12]}" if changed else "已是最新版本"
                    j.push("running", msg, progress_percent=PCT_UPDATE_DONE, line=msg)
                    if update_meta.get("submodule_ok") is False:
                        j.push("running", "子模块更新失败；请核对更新状态", progress_percent=PCT_UPDATE_DONE)
                    j.record_step_evidence(
                        evidence={"passed": True}, artifact_ids=[result.target_version] if result.target_version else []
                    )
                if body.action in ("clone", "clone_and_bootstrap"):
                    j.push("running", "正在获取 Pallas-Bot-AI…", progress_percent=PCT_CLONE, step="clone")
                    existing = resolve_ai_repo_root()
                    if existing is not None:
                        if body.action == "clone":
                            j.result = {**j.result, "ai_root": str(existing), "skipped_clone": True}
                            j.push(
                                "done",
                                "已检测到 AI 仓，跳过克隆",
                                progress_percent=100,
                                result=j.result,
                            )
                            return
                        j.push(
                            "running",
                            "已检测到 AI 仓，跳过克隆",
                            progress_percent=PCT_CLONE_DONE,
                        )
                        ai_root = existing
                    else:
                        ai_root = install_ai_release_archive(archive) if archive else clone_ai_repo()
                        root_replaced = True
                        if result.target_version:
                            actual = (
                                verified_source(ai_root, archive=archive)
                                if archive
                                else git_read(ai_root, "rev-parse", "HEAD")
                            )
                            if actual != result.target_version:
                                j.push("failed", error="目标版本在确认后发生变化；请重新预览", result=j.result)
                                return
                        j.push(
                            "running",
                            f"克隆完成: {ai_root}",
                            progress_percent=PCT_CLONE_DONE,
                        )
                if body.action in ("bootstrap", "clone_and_bootstrap", "update"):
                    ai_root = ai_root or resolve_ai_repo_root()
                    if ai_root is None:
                        j.push("failed", error="未找到 Pallas-Bot-AI，请先克隆")
                        return
                    if result.redis_decision is not None and result.redis_decision.ready:
                        try:
                            live = local_media_redis(ai_root)
                            if live.public.source in {"managed", "will_create"}:
                                from pallas.console.cli.ai_ops import supports_managed_bootstrap_config

                                if (
                                    not supports_managed_bootstrap_config(ai_root)
                                    or not result.target_version
                                    or verified_source(ai_root, archive=archive) != result.target_version
                                ):
                                    raise MediaRedisError("redis_not_confirmed")
                            if not same_selection(result.redis_decision, live, just_cloned=root_replaced):
                                raise MediaRedisError("redis_plan_stale")
                            j.push("running", "核对媒体 Redis 来源…", progress_percent=41, step="redis")
                            redis_coordination.enter_context(media_redis_coordination(ai_root, live))
                            prepared_redis = prepare_install_redis(
                                ai_root,
                                expected=live,
                                confirmed_creation=bool(body.plan_id),
                                allow_start=not body.no_start,
                                coordinator_locked=True,
                            )
                            j.redis_plan = prepared_redis.decision.model_dump()
                            j.result["redis"] = j.redis_plan
                            j.record_step_evidence(evidence={"redis_verified": True})
                        except MediaRedisError:
                            j.redis_plan = MediaRedisPlan(
                                source="needs_recheck",
                                reason_code="redis_managed_recheck",
                                package_version=result.redis.package_version if result.redis else None,
                            ).model_dump()
                            j.result["redis"] = j.redis_plan
                            j.push("failed", error="媒体 Redis 无法安全准备；请重新预检", result=j.result)
                            return
                    if body.prepare_media_token:
                        j.push("running", "核对媒体鉴权配置…", progress_percent=42, step="token")
                        try:
                            aligned = align_managed_media_token(
                                ai_root=ai_root,
                                recovery_id=j.job_id,
                                prepare_bootstrap_config=True,
                                redis_url=prepared_redis.connection.url if prepared_redis is not None else None,
                            )
                        except MediaTokenSyncError:
                            j.push(
                                "failed",
                                error="无法安全准备受管媒体凭据与启动配置；请核对配置及 AI 版本",
                                result=j.result,
                            )
                            return
                        recovery_pending = True
                        j.result["token_alignment"] = aligned.model_dump()
                        j.record_step_evidence(evidence={"passed": True})
                    j.push(
                        "running",
                        "正在安装 AI 运行时…",
                        progress_percent=PCT_BOOTSTRAP,
                        step="bootstrap",
                    )
                    line_idx = 0

                    def _on_line(line: str) -> None:
                        nonlocal line_idx
                        line_idx += 1
                        del line
                        j.push("running", "安装依赖与运行时…", progress_percent=bootstrap_line_progress(line_idx))

                    if archive and (
                        ai_root != target or verified_source(ai_root, archive=archive) != result.target_version
                    ):
                        j.push("failed", error="目标归档在确认后发生变化，请重新预览")
                        return
                    code, _output = run_ai_bootstrap_captured(
                        ai_root=ai_root,
                        no_start=body.no_start,
                        remote_only=body.remote_only,
                        with_media=body.with_media,
                        use_gpu=body.use_gpu,
                        on_output_line=_on_line,
                        on_process_started=j.mark_child_process,
                        managed_config_prepared=body.prepare_media_token
                        or (prepared_redis is not None and prepared_redis.connection.source == "managed"),
                        redis_connection=prepared_redis.connection if prepared_redis is not None else None,
                    )
                    j.clear_child_process()
                    j.record_step_evidence(evidence={"script_completed": code == 0, "exit_code": code})
                    j.result = {
                        **j.result,
                        "ai_root": str(ai_root),
                        "exit_code": code,
                        **(
                            {
                                "update": {
                                    key: update_meta.get(key) for key in ("before", "after", "changed", "submodule_ok")
                                }
                            }
                            if update_meta
                            else {}
                        ),
                    }
                    if code != 0:
                        j.push(
                            "failed",
                            error=f"bootstrap 退出码 {code}",
                            result=j.result,
                        )
                        return
                    j.push(
                        "running",
                        "写入默认连接配置…",
                        progress_percent=PCT_WRITEBACK,
                        step="writeback",
                    )
                    from pallas.console.webui.ai_install_writeback import (
                        apply_ai_install_connection_writeback,
                    )

                    if not body.prepare_media_token:
                        apply_ai_install_connection_writeback()
                    from pallas.console.cli.ai_supervisor import ai_runtime_status

                    j.push("running", "核对运行状态…", progress_percent=96, step="verify")
                    runtime = ai_runtime_status(ai_root=ai_root)
                    runtime_ok = bool(runtime.get("running")) and bool((runtime.get("health") or {}).get("ok"))
                    j.result = {
                        **j.result,
                        "runtime": {
                            "running": bool(runtime.get("running")),
                            "health": {"ok": bool((runtime.get("health") or {}).get("ok"))},
                        },
                        "runtime_verified": runtime_ok,
                        # Capability readiness also needs weights, plugins, token and callback.
                        "capability_verified": False,
                    }
                    if not body.no_start and not runtime_ok:
                        j.push("failed", error="安装脚本已结束，但媒体服务未通过运行检查", result=j.result)
                        return
                    j.record_step_evidence(evidence={"runtime_verified": runtime_ok})
                    if recovery_pending and not body.no_start:
                        from pallas.console.webui.media_capability_prepare import managed_endpoint_verified
                        from pallas.product.llm.media_assets import ai_media_assets_base, fetch_media_assets_status

                        if not managed_endpoint_verified(ai_root, ai_media_assets_base()):
                            j.push("failed", error="启动后无法核验媒体监听归属；请先复检配置", result=j.result)
                            return
                        auth_status = asyncio.run(fetch_media_assets_status(timeout_sec=3))
                        if auth_status.get("ok") is not True:
                            j.push("failed", error="媒体接口鉴权未通过；请先复检配置", result=j.result)
                            return
                    if prepared_redis is not None:
                        observed = local_media_redis(ai_root)
                        if not observed.ready or observed.connection != prepared_redis.connection:
                            j.push("failed", error="启动后媒体 Redis 连接无法核验，请复检", result=j.result)
                            return
                    if (
                        prepared_redis is not None
                        and prepared_redis.connection.source == "managed"
                        and not body.no_start
                    ):
                        from pallas.console.webui.media_probe_client import fetch_probe

                        selected = sorted(set(body.prepare_capabilities)) or ["tts", "play"]
                        proof = asyncio.run(fetch_probe(selected=selected, explicit=True))
                        rows = proof.get("capabilities") or {}
                        if (
                            not isinstance(proof.get("expires_at"), (int, float))
                            or proof["expires_at"] <= time.time()
                            or not all(
                                (rows.get(cap) or {}).get("queue_consumer") == "passed"
                                and (rows.get(cap) or {}).get("callback") == "passed"
                                and (rows.get(cap) or {}).get("api_auth") == "passed"
                                for cap in selected
                            )
                        ):
                            j.push("failed", error="专用 Redis 已启动，但媒体队列或回调尚未验证", result=j.result)
                            return
                    if recovery_pending:
                        finish_media_token_sync(ai_root=ai_root, recovery_id=j.job_id)
                        recovery_pending = False
                    j.message = (
                        "更新脚本已完成；请核对能力就绪清单"
                        if body.action == "update"
                        else "安装脚本已完成；请核对能力就绪清单"
                    )
                elif body.action == "clone":
                    j.result = {**j.result, "ai_root": str(ai_root)}
                    j.message = "克隆完成"
            except InstallJournalError:
                raise
            except Exception:  # noqa: BLE001
                j.push("failed", error="安装失败，请核对运行状态及恢复记录", result=j.result)
            finally:
                try:
                    if recovery_pending and ai_root is not None:
                        try:
                            restored = recover_media_token_sync(ai_root=ai_root, recovery_id=j.job_id)
                            j.result = {**(j.result or {}), "token_recovery": "restored" if restored else "unchanged"}
                        except MediaTokenSyncError:
                            j.result = {**(j.result or {}), "token_recovery": "requires_recheck"}
                    if (
                        ai_root is not None
                        and prepared_redis is not None
                        and prepared_redis.created
                        and j.phase == "failed"
                    ):
                        from pallas.console.cli.media_redis_supervisor import rollback_created_redis

                        stopped = rollback_created_redis(ai_root, prepared_redis.connection, coordinator_locked=True)
                        j.redis_plan = MediaRedisPlan(
                            source="needs_recheck",
                            reason_code="redis_managed_recheck",
                            package_version=prepared_redis.decision.package_version,
                        ).model_dump()
                        j.result = {**(j.result or {}), "redis": j.redis_plan, "redis_rollback_stopped": stopped}
                        try:
                            j.record_step_evidence(evidence={"redis_rollback_stopped": stopped})
                        except InstallJournalError:
                            j.recovery_state = "requires_recheck"

                finally:
                    redis_coordination.close()

        async def _run_and_refresh() -> None:
            try:
                if body.prepare_capabilities:
                    from pallas.console.webui.media_capability_prepare import prepare_media_capabilities

                    async def _prepare(j: Any) -> None:
                        try:
                            await prepare_media_capabilities(
                                j,
                                body.prepare_capabilities,
                                confirmed_manifest_version=result.manifest_version if body.plan_id else None,
                                confirmed_manifest_digest=result.manifest_digest if body.plan_id else None,
                            )
                            j.record_step_evidence(
                                evidence={"capability_verified": bool(j.result.get("capability_verified"))}
                            )
                        except Exception:
                            j.push("failed", error="能力准备未完成；请核对能力清单后重试", result=j.result)

                    await run_ai_install_job(job, _runner, after_runner=_prepare)
                else:
                    await run_ai_install_job(job, _runner)
            finally:
                drop_read_cache(("ai_extension_readiness", "plugins-official-extensions", "plugins"))

        asyncio.create_task(_run_and_refresh())
        return JSONResponse({"ok": True, "data": {"job_id": job.job_id, "action": job.action}})

    @router.get(f"{x}/ai-extension/install/jobs/active", include_in_schema=True)
    async def _ai_extension_install_job_active() -> JSONResponse:
        from pallas.console.webui.ai_install_progress import get_active_ai_install_job

        job = get_active_ai_install_job()
        return JSONResponse({"ok": True, "data": job.as_dict() if job else None})

    async def install_job_public_snapshot(job: Any) -> dict[str, Any]:
        from pallas.console.webui.ai_install_progress import process_identity_alive
        from pallas.console.webui.media_token_sync import media_token_recovery_status

        result = job.as_dict()
        if job.phase != "failed":
            return result
        if process_identity_alive(job.child_process):
            result["recovery_blocked"] = "process_active"
            result["allowed_actions"] = []
            return result
        status = await asyncio.to_thread(media_token_recovery_status, recovery_id=job.job_id)
        result["allowed_actions"] = ["recheck"]
        result["recovery_blocked"] = "config_pending" if status["pending"] else None
        if status["can_rollback"]:
            result["allowed_actions"].append("recover_config")
        return result

    @router.get(
        f"{x}/ai-extension/install/jobs/latest",
        include_in_schema=True,
        response_model=_ApiOkResponse[InstallJobSnapshot | None],
    )
    async def _ai_extension_install_job_latest() -> dict[str, Any]:
        from pallas.console.webui.ai_install_progress import (
            InstallJournalError,
            get_latest_ai_install_job,
            read_install_snapshot,
        )

        try:
            await asyncio.to_thread(read_install_snapshot, strict=True)
        except InstallJournalError:
            raise HTTPException(
                status_code=503,
                detail={"code": "install_recovery_unavailable", "message": "安装恢复记录无法读取，请先核对"},
            ) from None
        job = get_latest_ai_install_job()
        return {"ok": True, "data": await install_job_public_snapshot(job) if job else None}

    @router.post(
        f"{x}/ai-extension/install/jobs/{{job_id}}/recheck",
        include_in_schema=True,
        response_model=_ApiOkResponse[InstallJobSnapshot],
    )
    async def _ai_extension_install_job_recheck(
        job_id: str,
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> dict[str, Any]:
        check_pallas_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.console.webui.ai_install_progress import (
            InstallJournalError,
            get_active_ai_install_job,
            get_latest_ai_install_job,
            save_install_recheck,
        )
        from pallas.console.webui.media_install_recovery import inspect_install_recovery
        from pallas.console.webui.media_token_sync import MediaTokenSyncError, finish_media_token_sync

        async with install_mutation_lock:
            job = get_latest_ai_install_job()
            if job is None or job.job_id != job_id:
                raise HTTPException(status_code=404, detail="job_not_found")
            if job.phase != "failed" or get_active_ai_install_job() is not None or readiness_probe_lock.locked():
                raise HTTPException(
                    status_code=409, detail={"code": "install_conflict", "message": "当前安装任务仍在执行或无需复检"}
                )
            async with readiness_probe_lock:
                inspected = await inspect_install_recovery(job)
            try:

                def finish_verified_config() -> None:
                    from pallas.console.cli.media_redis_install import media_redis_operation_lock

                    with media_redis_operation_lock():
                        finish_media_token_sync(recovery_id=job.job_id)

                finalize = finish_verified_config if inspected.verified and inspected.config_pending else None
                checked = await asyncio.to_thread(
                    save_install_recheck,
                    job.job_id,
                    job.updated_at,
                    code=inspected.code,
                    verified=inspected.verified,
                    recovery_allowed=inspected.config_rollback_allowed,
                    recovery_pending=inspected.config_pending and not inspected.verified,
                    redis_plan=inspected.redis_plan,
                    finalize=finalize,
                )
            except (InstallJournalError, MediaRedisError, MediaTokenSyncError):
                raise HTTPException(
                    status_code=409,
                    detail={"code": "install_recovery_unavailable", "message": "安装配置或任务状态已改变；请重新核对"},
                ) from None
        drop_read_cache(("ai_extension_readiness",))
        return {"ok": True, "data": await install_job_public_snapshot(checked)}

    @router.post(
        f"{x}/ai-extension/install/jobs/{{job_id}}/recover-config",
        include_in_schema=True,
        response_model=_ApiOkResponse[InstallJobSnapshot],
    )
    async def _ai_extension_install_job_recover_config(
        job_id: str,
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> dict[str, Any]:
        check_pallas_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.console.webui.ai_install_progress import (
            InstallJournalError,
            get_active_ai_install_job,
            get_latest_ai_install_job,
            save_install_recheck,
        )
        from pallas.console.webui.media_token_sync import (
            MediaTokenSyncError,
            media_token_recovery_status,
            recover_media_token_sync,
        )

        async with install_mutation_lock:
            job = get_latest_ai_install_job()
            if job is None or job.job_id != job_id:
                raise HTTPException(status_code=404, detail="job_not_found")
            if job.phase != "failed" or get_active_ai_install_job() is not None:
                raise HTTPException(
                    status_code=409, detail={"code": "install_conflict", "message": "安装仍在执行或无需回退"}
                )
            state = await asyncio.to_thread(media_token_recovery_status, recovery_id=job.job_id)
            if not state["can_rollback"]:
                raise HTTPException(
                    status_code=409,
                    detail={"code": "config_pending", "message": "当前配置或进程不符合本次回退条件；未修改配置"},
                )
            try:

                def restore_verified_config() -> None:
                    from pallas.console.cli.media_redis_install import media_redis_operation_lock

                    with media_redis_operation_lock():
                        recover_media_token_sync(recovery_id=job.job_id)

                checked = await asyncio.to_thread(
                    save_install_recheck,
                    job.job_id,
                    job.updated_at,
                    code="config_recovered",
                    verified=False,
                    finalize=restore_verified_config,
                )
            except (InstallJournalError, MediaRedisError, MediaTokenSyncError):
                raise HTTPException(
                    status_code=409, detail={"code": "config_pending", "message": "无法安全回退本次配置；请先核对"}
                ) from None
        drop_read_cache(("ai_extension_readiness",))
        return {"ok": True, "data": await install_job_public_snapshot(checked)}

    @router.get(f"{x}/ai-extension/install/jobs/{{job_id}}", include_in_schema=True)
    async def _ai_extension_install_job_get(job_id: str) -> JSONResponse:
        from pallas.console.webui.ai_install_progress import get_ai_install_job

        job = get_ai_install_job(job_id.strip())
        if job is None:
            raise HTTPException(status_code=404, detail="job_not_found")
        return JSONResponse({"ok": True, "data": await install_job_public_snapshot(job)})

    @router.get(f"{x}/ai-extension/install/jobs/{{job_id}}/stream", include_in_schema=True)
    async def _ai_extension_install_job_stream(job_id: str) -> StreamingResponse:
        from pallas.console.webui.ai_install_progress import iter_ai_install_job_sse

        return StreamingResponse(
            iter_ai_install_job_sse(job_id.strip()),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @router.post(
        f"{x}/ai-extension/runtime/token/align",
        include_in_schema=True,
        response_model=_ApiOkResponse[MediaTokenSyncResult],
    )
    async def _ai_extension_token_align(
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> dict[str, Any]:
        check_pallas_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.console.webui.ai_install_progress import get_active_ai_install_job
        from pallas.console.webui.media_token_sync import MediaTokenSyncError, align_managed_media_token

        async with install_mutation_lock:
            if get_active_ai_install_job() is not None:
                raise HTTPException(status_code=409, detail="已有媒体服务安装任务正在执行")
            try:
                data = await asyncio.to_thread(align_managed_media_token)
            except MediaTokenSyncError as exc:
                raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None
            finally:
                drop_read_cache(("ai_extension_readiness",))
        return {"ok": True, "data": data}

    @router.get(f"{x}/ai-extension/runtime/status", include_in_schema=True)
    async def _ai_extension_runtime_status() -> JSONResponse:
        from pallas.console.cli.ai_supervisor import ai_runtime_status

        data = await asyncio.to_thread(ai_runtime_status)
        return JSONResponse({"ok": True, "data": data})

    @router.post(f"{x}/ai-extension/runtime/start", include_in_schema=True)
    async def _ai_extension_runtime_start(
        body: _AiRuntimeControlBody,
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_pallas_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.console.cli.ai_supervisor import start_ai_runtime
        from pallas.console.webui.ai_install_progress import get_active_ai_install_job

        async with install_mutation_lock:
            if get_active_ai_install_job() is not None:
                raise HTTPException(status_code=409, detail="已有媒体服务安装任务正在执行")
            await ensure_no_pending_install_recovery()
            data = await asyncio.to_thread(start_ai_runtime, with_media=body.with_media)
        status = 200 if data.get("ok") else 400
        return JSONResponse({"ok": bool(data.get("ok")), "data": data}, status_code=status)

    @router.post(f"{x}/ai-extension/runtime/stop", include_in_schema=True)
    async def _ai_extension_runtime_stop(
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_pallas_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.console.cli.ai_supervisor import stop_ai_runtime
        from pallas.console.webui.ai_install_progress import get_active_ai_install_job

        async with install_mutation_lock:
            if get_active_ai_install_job() is not None:
                raise HTTPException(status_code=409, detail="已有媒体服务安装任务正在执行")
            await ensure_no_pending_install_recovery()
            data = await asyncio.to_thread(stop_ai_runtime)
        status = 200 if data.get("ok") else 400
        return JSONResponse({"ok": bool(data.get("ok")), "data": data}, status_code=status)

    @router.put(f"{x}/ai-extension/runtime/callback", include_in_schema=True)
    async def _ai_extension_runtime_callback_put(
        body: _AiRuntimeCallbackBody,
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_pallas_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        from pallas.console.cli.ai_callback_settings import apply_callback_settings

        if not body.align and body.host is None and body.port is None:
            return JSONResponse(
                {"ok": False, "error": "请提供 host/port，或设置 align=true"},
                status_code=400,
            )
        data = await asyncio.to_thread(
            apply_callback_settings,
            host=body.host,
            port=body.port,
            align=body.align,
            restart_media=body.restart_media,
        )
        status = 200 if data.get("ok") else 400
        return JSONResponse({"ok": bool(data.get("ok")), "data": data}, status_code=status)

    @router.get(f"{x}/ai-extension/ncm/status", include_in_schema=True)
    async def _ai_extension_ncm_status() -> JSONResponse:
        async def _load() -> dict[str, Any]:
            return await _ai_extension_http_json(method="GET", path="/ncm/login/status")

        d = await cached_read(key="ai_extension_ncm_status", loader=_load, ttl_sec=3.0, stale_sec=30.0)
        return JSONResponse({"ok": True, "data": d})

    @router.post(f"{x}/ai-extension/ncm/send-sms", include_in_schema=True)
    async def _ai_extension_ncm_send_sms(
        body: _AiNcmSendSmsBody,
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_pallas_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        d = await _ai_extension_http_json(
            method="POST",
            path="/ncm/login/cellphone/send-sms",
            body=body.model_dump(),
        )
        drop_read_cache(("ai_extension_ncm_status",))
        return JSONResponse({"ok": True, "data": d})

    @router.post(f"{x}/ai-extension/ncm/verify-sms", include_in_schema=True)
    async def _ai_extension_ncm_verify_sms(
        body: _AiNcmVerifySmsBody,
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_pallas_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        d = await _ai_extension_http_json(
            method="POST",
            path="/ncm/login/cellphone/verify-sms",
            body=body.model_dump(),
        )
        drop_read_cache(("ai_extension_ncm_status",))
        return JSONResponse({"ok": True, "data": d})

    @router.post(f"{x}/ai-extension/ncm/logout", include_in_schema=True)
    async def _ai_extension_ncm_logout(
        token: str | None = Query(default=None),
        x_pallas_token: str | None = Header(default=None, alias="X-Pallas-Token"),
    ) -> JSONResponse:
        check_pallas_write_token(plugin_config, x_pallas_token=x_pallas_token, token=token)
        d = await _ai_extension_http_json(method="POST", path="/ncm/login/logout", body={})
        drop_read_cache(("ai_extension_ncm_status",))
        return JSONResponse({"ok": True, "data": d})

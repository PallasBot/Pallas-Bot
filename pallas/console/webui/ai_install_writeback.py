"""AI Runtime 连接写回，以及 extension ↔ AI_SERVER_* 双向同步。"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse, urlunparse

if TYPE_CHECKING:
    from pathlib import Path

DEFAULT_AI_EXTENSION_BASE_URL = "http://127.0.0.1:9099"
DEFAULT_AI_SERVER_HOST = "127.0.0.1"
DEFAULT_AI_SERVER_PORT = "9099"


def default_ai_extension_base_url() -> str:
    """优先用已配置的 AI_SERVER_*（compose 注入 pallasbot-ai），否则本机默认。"""
    from pallas.core.foundation.config.repo_settings import repo_env_raw_value

    host = (repo_env_raw_value("AI_SERVER_HOST") or "").strip() or DEFAULT_AI_SERVER_HOST
    port_raw = (repo_env_raw_value("AI_SERVER_PORT") or "").strip() or DEFAULT_AI_SERVER_PORT
    try:
        port = int(port_raw)
    except ValueError:
        port = int(DEFAULT_AI_SERVER_PORT)
    if not 1 <= port <= 65535:
        port = int(DEFAULT_AI_SERVER_PORT)
    return f"http://{host}:{port}"


def default_ai_server_host_port() -> tuple[str, str]:
    from pallas.core.foundation.config.repo_settings import repo_env_raw_value

    host = (repo_env_raw_value("AI_SERVER_HOST") or "").strip()
    port = (repo_env_raw_value("AI_SERVER_PORT") or "").strip()
    if host and port:
        return host, port
    if host:
        return host, DEFAULT_AI_SERVER_PORT
    return DEFAULT_AI_SERVER_HOST, DEFAULT_AI_SERVER_PORT


def ai_extension_config_path(*, read_only: bool = False) -> Path:
    if read_only:
        from pallas.core.foundation.paths import plugin_data_dir

        current = plugin_data_dir("pb_webui", create=False)
        legacy = plugin_data_dir("pallas_webui", create=False)
        return (legacy if not current.exists() and legacy.is_dir() else current) / "ai_extension.json"
    from pallas.console.webui.data_dir import pb_webui_data_dir

    return pb_webui_data_dir() / "ai_extension.json"


def parse_ai_server_from_base_url(base_url: str) -> tuple[str, str] | None:
    """从 extension base_url 解析 (host, port)。无显式端口时 HTTP 默认 9099（AI 习惯端口）。"""
    raw = (base_url or "").strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = f"http://{raw}"
    parsed = urlparse(raw)
    host = (parsed.hostname or "").strip()
    if not host:
        return None
    if parsed.port is not None:
        port = str(parsed.port)
    elif (parsed.scheme or "http").lower() == "https":
        port = "443"
    else:
        port = DEFAULT_AI_SERVER_PORT
    return host, port


def sync_ai_server_from_extension_base_url(base_url: str) -> bool:
    """把 extension 的 base_url 同步写入 AI_SERVER_HOST/PORT，并清 LLM 配置缓存。"""
    parsed = parse_ai_server_from_base_url(base_url)
    if parsed is None:
        return False
    host, port = parsed
    from pallas.core.foundation.config.repo_settings import upsert_repo_settings_items

    upsert_repo_settings_items({
        "AI_SERVER_HOST": host,
        "AI_SERVER_PORT": port,
    })
    try:
        from pallas.product.llm.config import clear_llm_config_cache

        clear_llm_config_cache()
    except Exception:  # noqa: BLE001
        pass
    return True


def sync_tts_token_from_extension_token(token: str) -> bool:
    """把 extension Bearer 同步写入 TTS_API_TOKEN（供 TTS 插件 /v1 鉴权）。"""
    from pallas.core.foundation.config.repo_settings import (
        repo_env_raw_value,
        upsert_repo_settings_items,
    )

    value = (token or "").strip()
    current = (repo_env_raw_value("TTS_API_TOKEN") or "").strip()
    if current == value:
        return False
    upsert_repo_settings_items({"TTS_API_TOKEN": value})
    import os

    if value:
        os.environ["TTS_API_TOKEN"] = value
    else:
        os.environ.pop("TTS_API_TOKEN", None)
    return True


def sync_extension_base_url_from_ai_server(
    host: str,
    port: str | int,
    *,
    path: Path | None = None,
) -> bool:
    """按 AI_SERVER_* 更新 extension base_url 的 host:port，保留 scheme / token / 日志等。"""
    from pallas.console.webui.media_token_sync import media_token_config_lock

    cfg_path = path or ai_extension_config_path()
    with media_token_config_lock(cfg_path):
        return sync_extension_base_url_locked(host, port, path=cfg_path)


def sync_extension_base_url_locked(host: str, port: str | int, *, path: Path) -> bool:
    h = (host or "").strip()
    if not h:
        return False
    try:
        p = int(str(port).strip())
    except (TypeError, ValueError):
        return False
    if not 1 <= p <= 65535:
        return False

    cfg_path = path or ai_extension_config_path()
    raw: dict[str, Any] = {}
    if cfg_path.is_file():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            loaded = {}
        if isinstance(loaded, dict):
            raw = loaded

    existing = str(raw.get("base_url", "")).strip() or default_ai_extension_base_url()
    if "://" not in existing:
        existing = f"http://{existing}"
    parsed = urlparse(existing)
    scheme = (parsed.scheme or "http").lower()
    if scheme not in ("http", "https"):
        scheme = "http"
    netloc = f"{h}:{p}"
    new_url = urlunparse((scheme, netloc, "", "", "", "")).rstrip("/")
    if existing.rstrip("/") == new_url:
        return False

    raw["base_url"] = new_url
    # 复用空写回路径的规范化：经 normalize 式字段整理
    api_prefix = str(raw.get("api_prefix", "")).strip() or "/api"
    if not api_prefix.startswith("/"):
        api_prefix = "/" + api_prefix
    health_paths_raw = raw.get("health_paths", ["/health"])
    if isinstance(health_paths_raw, list):
        health_paths = [str(x).strip() for x in health_paths_raw if str(x).strip()]
    else:
        health_paths = ["/health"]
    if not health_paths:
        health_paths = ["/health"]
    timeout_sec = raw.get("timeout_sec", 8)
    try:
        timeout_i = max(2, min(int(timeout_sec), 30))
    except (TypeError, ValueError):
        timeout_i = 8
    clean: dict[str, Any] = {
        "base_url": new_url,
        "api_prefix": api_prefix,
        "token": str(raw.get("token", "")).strip(),
        "health_paths": health_paths,
        "timeout_sec": timeout_i,
    }
    for key in ("uvicorn_log_file", "celery_log_file", "celery_media_log_file", "celery_fast_log_file"):
        val = str(raw.get(key, "")).strip()
        if val:
            clean[key] = val
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(clean, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return True


def writeback_ai_extension_if_empty(*, path: Path | None = None) -> bool:
    """文件不存在或 base_url 为空时写入默认连接；已有非空 base_url 不覆盖。"""
    from pallas.console.webui.media_token_sync import media_token_config_lock

    cfg_path = path or ai_extension_config_path()
    with media_token_config_lock(cfg_path):
        return writeback_ai_extension_if_empty_locked(cfg_path)


def writeback_ai_extension_if_empty_locked(cfg_path: Path) -> bool:
    raw: dict[str, Any] = {}
    if cfg_path.is_file():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            loaded = {}
        if isinstance(loaded, dict):
            raw = loaded
        existing = str(raw.get("base_url", "")).strip()
        if existing:
            return False

    base_url = str(raw.get("base_url", "")).strip() or default_ai_extension_base_url()
    api_prefix = str(raw.get("api_prefix", "")).strip() or "/api"
    if not api_prefix.startswith("/"):
        api_prefix = "/" + api_prefix
    health_paths_raw = raw.get("health_paths", ["/health"])
    if isinstance(health_paths_raw, list):
        health_paths = [str(x).strip() for x in health_paths_raw if str(x).strip()]
    else:
        health_paths = ["/health"]
    if not health_paths:
        health_paths = ["/health"]
    timeout_sec = raw.get("timeout_sec", 8)
    try:
        timeout_i = max(2, min(int(timeout_sec), 30))
    except (TypeError, ValueError):
        timeout_i = 8

    clean: dict[str, Any] = {
        "base_url": base_url.rstrip("/"),
        "api_prefix": api_prefix,
        "token": str(raw.get("token", "")).strip(),
        "health_paths": health_paths,
        "timeout_sec": timeout_i,
    }
    for key in ("uvicorn_log_file", "celery_log_file", "celery_media_log_file", "celery_fast_log_file"):
        val = str(raw.get(key, "")).strip()
        if val:
            clean[key] = val

    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(clean, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return True


def writeback_ai_server_if_missing() -> bool:
    """webui.json.env 中 AI_SERVER_HOST/PORT 均缺失时写入默认值；任一已存在则不覆盖。"""
    from pallas.core.foundation.config.repo_settings import upsert_repo_settings_items_if_missing

    host, port = default_ai_server_host_port()
    # 若进程环境已有非本机（如 compose），落盘与之一致
    import os

    env_host = (os.environ.get("AI_SERVER_HOST") or "").strip()
    env_port = (os.environ.get("AI_SERVER_PORT") or "").strip()
    if env_host:
        host = env_host
    if env_port:
        port = env_port
    return upsert_repo_settings_items_if_missing(
        {"AI_SERVER_HOST": host, "AI_SERVER_PORT": port},
        ("AI_SERVER_HOST", "AI_SERVER_PORT"),
    )


def apply_ai_install_connection_writeback(*, extension_path: Path | None = None) -> dict[str, bool]:
    """bootstrap 成功后写回连接配置；返回 wrote_* 标志。"""
    wrote_ai_extension = writeback_ai_extension_if_empty(path=extension_path)
    wrote_ai_server = writeback_ai_server_if_missing()
    return {
        "wrote_ai_extension": wrote_ai_extension,
        "wrote_ai_server": wrote_ai_server,
    }

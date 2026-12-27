"""出站代理仅用于 Bot / WebUI 更新，不改变进程环境。"""

from __future__ import annotations

import json
import os
import ssl
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from pallas.core.foundation.config.repo_settings import (
    _atomic_write_text,
    repo_webui_settings_lock,
    repo_webui_settings_path,
)


def update_github_token(settings: dict[str, str] | None = None) -> str:
    if settings is None:
        from pallas.core.foundation.config.repo_settings import merged_repo_settings_upper

        settings = merged_repo_settings_upper()
    return (settings.get("PALLAS_PROTOCOL_GITHUB_TOKEN") or "").strip()


def normalize_update_network(mode: str, proxy_url: str = "") -> dict[str, str]:
    if mode not in {"environment", "direct", "custom"}:
        raise ValueError("未知的更新代理模式")
    if mode != "custom":
        return {"mode": mode, "proxy_url": ""}
    url = proxy_url.strip()
    try:
        parsed = urlsplit(url)
        valid = (
            parsed.scheme in {"http", "https", "socks5", "socks5h"}
            and parsed.hostname
            and parsed.port
            and parsed.username is None
            and parsed.password is None
            and parsed.path in {"", "/"}
            and not parsed.query
            and not parsed.fragment
            and not any(char.isspace() or char == "\\" for char in url)
            and "?" not in url
            and "#" not in url
        )
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("请输入含端口的 HTTP(S) 或 SOCKS5 代理地址，暂不支持账号密码")
    return {"mode": mode, "proxy_url": url.rstrip("/")}


def load_update_network() -> dict[str, str]:
    path = repo_webui_settings_path()
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return normalize_update_network("environment")
    section = doc.get("update_network") if isinstance(doc, dict) else None
    if not isinstance(section, dict):
        return normalize_update_network("environment")
    return normalize_update_network(str(section.get("mode")), str(section.get("proxy_url") or ""))


def save_update_network(mode: str, proxy_url: str = "") -> dict[str, str]:
    config = normalize_update_network(mode, proxy_url)
    path = repo_webui_settings_path()
    with repo_webui_settings_lock(path):
        doc: dict[str, Any] = {"env": {}}
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("配置文件无效")
            doc = data
        doc["update_network"] = config
        _atomic_write_text(path, json.dumps(doc, ensure_ascii=False, indent=2) + "\n")
    return config


def update_httpx_options(config: dict[str, str] | None = None) -> dict[str, Any]:
    config = config if config is not None else load_update_network()
    if config["mode"] == "environment":
        return {}
    kwargs: dict[str, Any] = {"trust_env": False}
    if config["mode"] == "custom":
        kwargs["proxy"] = config["proxy_url"]
    cert_file = os.environ.get("SSL_CERT_FILE", "")
    cert_dir = os.environ.get("SSL_CERT_DIR", "")
    if cert_file and Path(cert_file).is_file():
        kwargs["verify"] = ssl.create_default_context(cafile=cert_file)
    elif cert_dir and Path(cert_dir).is_dir():
        kwargs["verify"] = ssl.create_default_context(capath=cert_dir)
    return kwargs


def update_git_options(env: dict[str, str]) -> tuple[list[str], dict[str, str]]:
    config = load_update_network()
    if config["mode"] == "environment":
        return [], env
    scoped_env = {
        key: value
        for key, value in env.items()
        if key.lower() not in {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}
    }
    proxy = config["proxy_url"]
    return ["-c", f"http.proxy={proxy}", "-c", f"remote.origin.proxy={proxy}"], scoped_env


def probe_details(response: httpx.Response, token: str) -> dict[str, Any]:
    details: dict[str, Any] = {"auth_mode": "token" if token.strip() else "anonymous"}
    for field, header in (("rate_limit", "limit"), ("remaining", "remaining"), ("reset_at", "reset")):
        value = response.headers.get(f"x-ratelimit-{header}", "")
        if value.isascii() and value.isdigit() and len(value) <= 12:
            details[field] = int(value)
    return details


async def probe_update_network(config: dict[str, str], *, token: str = "") -> dict[str, Any]:
    from pallas.core.shared.utils.github_release import github_auth_headers

    start = time.monotonic()
    try:
        async with httpx.AsyncClient(
            **update_httpx_options(config),
            timeout=httpx.Timeout(15.0, connect=8.0),
            headers={"User-Agent": "Pallas-Bot", **github_auth_headers(token)},
        ) as client:
            response = await client.get("https://api.github.com/repos/PallasBot/Pallas-Bot-WebUI/releases/latest")
            response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        limited = status == 429 or (
            status == 403
            and (exc.response.headers.get("x-ratelimit-remaining") == "0" or "retry-after" in exc.response.headers)
        )
        return {
            **probe_details(exc.response, token),
            "ok": False,
            "elapsed_ms": round((time.monotonic() - start) * 1000),
            "failure_kind": "rate_limited" if limited else "http_error",
            "http_status": status,
            "error": f"GitHub API 限流（HTTP {status}）"
            if limited
            else f"收到 HTTP {status} 响应，GitHub API 请求未通过",
        }
    except (httpx.HTTPError, OSError, ImportError) as exc:
        return {
            "ok": False,
            "elapsed_ms": round((time.monotonic() - start) * 1000),
            "failure_kind": "network_error",
            "error": f"GitHub 请求连接异常（{type(exc).__name__}）",
        }
    return {"ok": True, "elapsed_ms": round((time.monotonic() - start) * 1000), **probe_details(response, token)}

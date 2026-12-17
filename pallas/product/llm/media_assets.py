"""代理 Pallas-Bot-AI 媒体权重 status / download / delete。"""

from __future__ import annotations

from typing import Any

import httpx

from pallas.core.platform.ai_callback.ai_bearer import ai_bearer_headers
from pallas.product.llm.config import LlmConfig, get_llm_config, llm_server_base_url


def ai_media_assets_base(cfg: LlmConfig | None = None) -> str:
    return f"{llm_server_base_url(cfg or get_llm_config()).rstrip('/')}/api/media/assets"


async def media_asset_request(
    method: str,
    url: str,
    *,
    timeout_sec: float,
    body: dict[str, Any] | None = None,
) -> httpx.Response:
    """Use the same Bot/AI Bearer as callbacks. Do not replay writes or follow redirects."""
    async with httpx.AsyncClient(follow_redirects=False, trust_env=False) as client:
        return await client.request(
            method,
            url,
            headers=ai_bearer_headers(),
            json=body,
            timeout=timeout_sec,
        )


async def fetch_media_assets_status(*, cfg: LlmConfig | None = None, timeout_sec: float = 12.0) -> dict[str, Any]:
    url = f"{ai_media_assets_base(cfg)}/status"
    try:
        response = await media_asset_request("GET", url, timeout_sec=timeout_sec)
    except Exception:
        return {
            "ok": False,
            "error": "媒体服务无法连接",
            "status_code": None,
            "deploy_mode": "unknown",
            "assets": {},
            "media_packages_enabled": {},
            "all_media_assets_ready": False,
            "download_allowed": False,
            "delete_allowed": False,
            "hints": ["ai_unreachable"],
        }
    if response is None or response.status_code != 200:
        code = response.status_code if response is not None else None
        return {
            "ok": False,
            "error": f"读取媒体权重状态失败 HTTP {code}",
            "status_code": code,
            "deploy_mode": "unknown",
            "assets": {},
            "media_packages_enabled": {},
            "all_media_assets_ready": False,
            "download_allowed": False,
            "delete_allowed": False,
            "hints": ["ai_status_http_error"],
        }
    try:
        payload = response.json()
    except Exception:
        return {
            "ok": False,
            "error": "媒体权重状态响应无效",
            "deploy_mode": "unknown",
            "assets": {},
            "media_packages_enabled": {},
            "all_media_assets_ready": False,
            "download_allowed": False,
            "delete_allowed": False,
            "hints": ["ai_status_invalid"],
        }
    if not isinstance(payload, dict):
        return {
            "ok": False,
            "error": "媒体权重状态格式无效",
            "deploy_mode": "unknown",
            "assets": {},
            "media_packages_enabled": {},
            "all_media_assets_ready": False,
            "download_allowed": False,
            "delete_allowed": False,
            "hints": ["ai_status_invalid"],
        }
    return {**payload, "ok": True, "error": "", "status_code": response.status_code}


async def start_media_assets_download(
    *,
    assets: list[str] | None = None,
    cfg: LlmConfig | None = None,
    timeout_sec: float = 30.0,
) -> dict[str, Any]:
    url = f"{ai_media_assets_base(cfg)}/download"
    body: dict[str, Any] = {}
    if assets is not None:
        body["assets"] = assets
    try:
        response = await media_asset_request("POST", url, body=body, timeout_sec=timeout_sec)
    except Exception as exc:
        raise RuntimeError(str(exc)) from exc
    if response is None:
        raise RuntimeError("AI 服务无响应")
    if response.status_code == 409:
        detail = ""
        try:
            body_json = response.json()
            detail = str(body_json.get("detail") or body_json)
        except Exception:
            detail = response.text or "当前部署不允许下载"
        raise PermissionError(detail)
    if response.status_code == 400:
        detail = ""
        try:
            body_json = response.json()
            detail = str(body_json.get("detail") or body_json)
        except Exception:
            detail = response.text or "参数无效"
        raise ValueError(detail)
    if response.status_code != 200:
        raise RuntimeError(f"启动下载失败 HTTP {response.status_code}")
    try:
        payload = response.json()
    except Exception as exc:
        raise RuntimeError("下载任务响应无效") from exc
    if not isinstance(payload, dict):
        raise RuntimeError("下载任务响应格式无效")
    return payload


async def delete_media_assets(
    *,
    assets: list[str],
    cfg: LlmConfig | None = None,
    timeout_sec: float = 30.0,
) -> dict[str, Any]:
    url = f"{ai_media_assets_base(cfg)}/delete"
    try:
        response = await media_asset_request("POST", url, body={"assets": assets}, timeout_sec=timeout_sec)
    except Exception as exc:
        raise RuntimeError(str(exc)) from exc
    if response is None:
        raise RuntimeError("AI 服务无响应")
    if response.status_code == 409:
        detail = ""
        try:
            body_json = response.json()
            detail = str(body_json.get("detail") or body_json)
        except Exception:
            detail = response.text or "当前部署不允许删除"
        raise PermissionError(detail)
    if response.status_code == 400:
        detail = ""
        try:
            body_json = response.json()
            detail = str(body_json.get("detail") or body_json)
        except Exception:
            detail = response.text or "参数无效"
        raise ValueError(detail)
    if response.status_code != 200:
        raise RuntimeError(f"删除失败 HTTP {response.status_code}")
    payload = response.json()
    if not isinstance(payload, dict):
        raise RuntimeError("删除响应格式无效")
    return payload


async def fetch_media_assets_download_job(
    job_id: str, *, cfg: LlmConfig | None = None, timeout_sec: float = 12.0
) -> dict[str, Any]:
    url = f"{ai_media_assets_base(cfg)}/download/jobs/{job_id.strip()}"
    try:
        response = await media_asset_request("GET", url, timeout_sec=timeout_sec)
    except Exception as exc:
        raise RuntimeError(str(exc)) from exc
    if response is None or response.status_code == 404:
        raise FileNotFoundError("任务不存在")
    if response.status_code != 200:
        raise RuntimeError(f"读取下载任务失败 HTTP {response.status_code}")
    payload = response.json()
    if not isinstance(payload, dict):
        raise RuntimeError("下载任务响应格式无效")
    return payload


async def fetch_media_assets_download_active(
    *, cfg: LlmConfig | None = None, timeout_sec: float = 12.0
) -> dict[str, Any] | None:
    url = f"{ai_media_assets_base(cfg)}/download/jobs/active"
    try:
        response = await media_asset_request("GET", url, timeout_sec=timeout_sec)
    except Exception as exc:
        raise RuntimeError(str(exc)) from exc
    if response is None or response.status_code != 200:
        code = response.status_code if response is not None else None
        raise RuntimeError(f"读取进行中下载任务失败 HTTP {code}")
    payload = response.json()
    if not isinstance(payload, dict):
        raise RuntimeError("下载任务响应格式无效")
    job_id = str(payload.get("job_id") or "").strip()
    state = str(payload.get("state") or "").strip().lower()
    if not job_id or state in {"", "idle", "none"}:
        return None
    return payload

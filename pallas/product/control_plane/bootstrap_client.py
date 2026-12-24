"""GET /v1/bootstrap：拉取并落盘 federate_id 与协调 Redis。"""

from __future__ import annotations

import asyncio
import time
from urllib.parse import urlsplit

import httpx
from nonebot import logger

from pallas.product.community_stats.config import get_community_stats_config
from pallas.product.community_stats.endpoints import heartbeat_urls_for_config, normalize_heartbeat_url
from pallas.product.community_stats.store import load_community_stats_state, load_or_create_deployment_id
from pallas.product.control_plane.config import (
    INSTANCE_SECRET_ENV_KEY,
    ControlPlaneConfig,
    clear_control_plane_config_cache,
    control_plane_wanted,
    get_control_plane_config,
    should_run_bootstrap_refresh,
)
from pallas.product.control_plane.store import bootstrap_renewal_due, bootstrap_state_valid, save_bootstrap_payload
from pallas.product.message_scrub.quiet_http_loggers import scrub_http_log_noise

_HTTP_TIMEOUT_SEC = 15.0
_REFRESH_LOCK = asyncio.Lock()
_INITIAL_RETRY_SEC = 300
_next_initial_retry_at = 0.0


def bootstrap_url_from_heartbeat(heartbeat_url: str) -> str:
    url = normalize_heartbeat_url(heartbeat_url)
    if url.endswith("/heartbeat"):
        return f"{url[: -len('/heartbeat')]}/bootstrap"
    return f"{url}/bootstrap"


def bootstrap_urls(cfg: ControlPlaneConfig | None = None) -> list[str]:
    cfg = cfg or get_control_plane_config()
    manual = (cfg.bootstrap_url or "").strip().rstrip("/")
    if manual:
        return [manual]
    cs_cfg = get_community_stats_config()
    return [bootstrap_url_from_heartbeat(u) for u in heartbeat_urls_for_config(cs_cfg)]


def bootstrap_headers(cfg: ControlPlaneConfig | None = None) -> dict[str, str]:
    cfg = cfg or get_control_plane_config()
    headers = {
        "Content-Type": "application/json",
        "X-Deployment-Id": load_or_create_deployment_id(),
    }
    secret = (cfg.instance_secret or "").strip()
    if secret:
        headers["Authorization"] = f"Bearer {secret}"
    token = (get_community_stats_config().token or "").strip()
    if not secret and token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def clear_bootstrap_runtime_caches() -> None:
    from pallas.core.platform.federate.config import clear_federate_config_cache

    clear_federate_config_cache()


async def maybe_autofill_instance_secret_from_onboarding() -> bool:
    """控制面已开且未填入池密钥时，从公开 onboarding 写入密钥（社区池口令，非私密）。"""
    cfg = get_control_plane_config()
    if not control_plane_wanted(cfg):
        return False
    if (cfg.instance_secret or "").strip():
        return False
    try:
        from pallas.product.community_stats.federation_onboarding import fetch_federation_onboarding

        body = await fetch_federation_onboarding()
    except Exception as e:
        logger.debug("control_plane autofill secret: onboarding failed: {}", e)
        return False
    secret = str((body or {}).get("instance_secret") or "").strip()
    if not secret:
        return False
    if get_control_plane_config() != cfg:
        return False
    try:
        from pallas.core.foundation.config.repo_settings import upsert_repo_settings_items

        upsert_repo_settings_items({INSTANCE_SECRET_ENV_KEY: secret})
    except Exception as e:
        logger.warning("control_plane autofill secret: persist failed: {}", e)
        return False
    clear_control_plane_config_cache()
    logger.info("control_plane autofill secret: wrote instance secret from community onboarding")
    return True


def validate_bootstrap_payload(data: object, deployment_id: str) -> dict:
    """仅接收已知协议、当前部署且尚未过期的响应，不猜测缺失租期。"""
    if not isinstance(data, dict):
        raise ValueError("invalid body")
    if type(data.get("schema_version")) is not int or data["schema_version"] != 1:
        raise ValueError("unsupported schema")
    if data.get("deployment_id") != deployment_id:
        raise ValueError("deployment mismatch")
    expires_at = data.get("expires_at")
    if type(expires_at) is not int or not time.time() < expires_at <= time.time() + 86400 * 30 + 300:
        raise ValueError("invalid expiry")
    federate_id = data.get("federate_id")
    if not isinstance(federate_id, str) or not federate_id.strip():
        raise ValueError("missing federation")
    coord = data.get("coord")
    if coord is not None:
        if not isinstance(coord, dict):
            raise ValueError("invalid coordinator")
        url = coord.get("redis_url")
        prefix = coord.get("redis_prefix", "")
        ttl = coord.get("claim_ttl_sec", 86400)
        if (
            not isinstance(url, str)
            or not isinstance(prefix, str)
            or type(ttl) is not int
            or not 60 <= ttl <= 86400 * 7
        ):
            raise ValueError("invalid coordinator")
        parsed = urlsplit(url)
        if any(c.isspace() for c in url) or not (
            (parsed.scheme in ("redis", "rediss") and parsed.hostname and parsed.port != 0)
            or (parsed.scheme == "unix" and parsed.path.startswith("/"))
        ):
            raise ValueError("invalid coordinator URL")
        coord = {"redis_url": url, "redis_prefix": prefix.strip(), "claim_ttl_sec": ttl}
    corpus = data.get("corpus_community")
    if corpus is not None:
        if not isinstance(corpus, dict) or not isinstance(corpus.get("api_base"), str):
            raise ValueError("invalid corpus configuration")
        if not corpus["api_base"].strip() or any(type(corpus.get(key)) is not bool for key in ("readable", "writable")):
            raise ValueError("invalid corpus configuration")
        corpus = {
            "api_base": corpus["api_base"].strip().rstrip("/"),
            "readable": corpus["readable"],
            "writable": corpus["writable"],
        }
    return {
        "federate_id": federate_id.strip(),
        "coord": coord,
        "corpus_community": corpus,
        "expires_at": expires_at,
    }


def bootstrap_route(federate_id: str, coord: dict | None) -> tuple:
    coord = coord or {}
    try:
        ttl = max(60, int(coord.get("claim_ttl_sec") or 86400))
    except (TypeError, ValueError):
        ttl = 86400
    return (
        str(federate_id).strip(),
        str(coord.get("redis_url") or "").strip(),
        str(coord.get("redis_prefix") or "").strip().rstrip(":"),
        ttl,
    )


async def refresh_control_plane_bootstrap(*, force: bool = False, renewal: bool = False) -> bool:
    """自动续期不切池、不重置仍在工作的 Redis 客户端。"""
    global _next_initial_retry_at
    async with _REFRESH_LOCK:
        if not load_community_stats_state().get("control_plane_bootstrap"):
            _next_initial_retry_at = time.monotonic() + _INITIAL_RETRY_SEC
        return await fetch_control_plane_bootstrap(force=force, renewal=renewal)


async def fetch_control_plane_bootstrap(*, force: bool, renewal: bool) -> bool:
    if not renewal:
        await maybe_autofill_instance_secret_from_onboarding()
    if not should_run_bootstrap_refresh() and not force:
        return bootstrap_state_valid()

    cfg = get_control_plane_config()
    headers = bootstrap_headers(cfg)
    if "Authorization" not in headers:
        logger.warning("control_plane bootstrap: no instance secret (autofill unavailable)")
        return bootstrap_state_valid()

    urls = bootstrap_urls(cfg)
    if not urls:
        logger.warning("control_plane bootstrap: no URL configured")
        return bootstrap_state_valid()

    try:
        async with scrub_http_log_noise():
            async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_SEC) as client:
                for endpoint in urls:
                    try:
                        resp = await client.get(endpoint, headers=headers)
                        if resp.status_code != 200:
                            logger.warning("Control-plane bootstrap returned HTTP [{}]", resp.status_code)
                            continue
                        payload = validate_bootstrap_payload(resp.json(), headers["X-Deployment-Id"])
                    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as e:
                        # Do not include URLs, Redis credentials or response bodies in logs.
                        logger.warning("Control-plane bootstrap rejected response [{}]", type(e).__name__)
                        continue
                    if (
                        cfg != get_control_plane_config()
                        or headers != bootstrap_headers(cfg)
                        or urls != bootstrap_urls(cfg)
                    ):
                        logger.debug("Control-plane bootstrap: configuration changed during request")
                        return bootstrap_state_valid()

                    state = load_community_stats_state()
                    entry = state.get("control_plane_bootstrap")
                    if not isinstance(entry, dict):
                        entry = {}
                    old_coord = entry.get("coord")
                    if not isinstance(old_coord, dict):
                        old_coord = None
                    old_route = bootstrap_route(state.get("federate_id") or "", old_coord)
                    new_route = bootstrap_route(payload["federate_id"], payload["coord"])
                    # Never silently discard a working coordinator, even on an explicit refresh.
                    if old_coord and not payload["coord"]:
                        logger.warning("Control-plane bootstrap: incomplete coordinator response")
                        continue
                    if entry and state.get("federate_id") and old_route != new_route and not force:
                        logger.warning("Control-plane bootstrap: route changed; explicit refresh required")
                        continue
                    # Older optional corpus data should not be erased by a server which omits it.
                    payload["corpus_community"] = payload["corpus_community"] or entry.get("corpus_community")
                    save_bootstrap_payload(**payload)
                    if old_route != new_route:
                        clear_bootstrap_runtime_caches()
                    logger.info("Control-plane bootstrap succeeded for federate ID [{}]", payload["federate_id"])
                    return True
    except Exception as e:
        logger.warning("Control-plane bootstrap failed with error type [{}]", type(e).__name__)
    return bootstrap_state_valid()


async def ensure_control_plane_bootstrap(*, force: bool = False) -> bool:
    if not force and bootstrap_state_valid() and not bootstrap_renewal_due():
        await maybe_autofill_instance_secret_from_onboarding()
        return True
    return await refresh_control_plane_bootstrap(force=force)


async def renew_control_plane_bootstrap_if_due() -> None:
    if not should_run_bootstrap_refresh():
        return
    if not load_community_stats_state().get("control_plane_bootstrap"):
        if time.monotonic() >= _next_initial_retry_at:
            await refresh_control_plane_bootstrap()
    elif bootstrap_renewal_due():
        await refresh_control_plane_bootstrap(renewal=True)

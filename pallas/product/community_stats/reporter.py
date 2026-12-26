"""组装心跳负载并 POST 至社区统计中心。"""

from __future__ import annotations

import time

import httpx
from nonebot import logger

from pallas.core.foundation.bot_version import get_pallas_bot_version_for_reporting
from pallas.core.platform.multi_bot.fleet import get_catalog_bot_ids
from pallas.product.community_stats.config import CommunityStatsConfig, get_community_stats_config
from pallas.product.community_stats.endpoints import (
    heartbeat_urls_for_config,
    is_auto_endpoint_mode,
)
from pallas.product.community_stats.store import (
    load_or_create_deployment_id,
    save_heartbeat_endpoint,
    touch_corpus_hot_snapshot_unix,
    touch_last_heartbeat_ok_unix,
    touch_primary_probe_unix,
)
from pallas.product.message_scrub.quiet_http_loggers import scrub_http_log_noise

_HTTP_TIMEOUT_SEC = 15.0
_pending_snapshot: tuple[str, str, int, dict[str, object]] | None = None


def clear_pending_snapshot() -> None:
    global _pending_snapshot
    _pending_snapshot = None


def should_run_community_stats_reporter() -> bool:
    return get_community_stats_config().enabled


def build_heartbeat_payload(*, show_qq_by_account: dict[int, bool] | None = None) -> dict[str, object]:
    from pallas.core.platform.shard.presence import count_connected_bots_for_reporting

    cfg = get_community_stats_config()
    online_bots = count_connected_bots_for_reporting()
    catalog_bots = len(get_catalog_bot_ids())
    payload: dict[str, object] = {
        "deployment_id": load_or_create_deployment_id(),
        "ts": int(time.time()),
        "version": get_pallas_bot_version_for_reporting(),
        "online_bots": online_bots,
        "catalog_bots": catalog_bots,
        "sharded": False,
        "shard_workers": None,
    }
    if cfg.roster_public:
        from pallas.product.community_stats.roster import build_public_roster_entries

        payload["roster_public"] = True
        payload["roster_show_qq"] = cfg.roster_public_qq
        payload["roster_show_profile"] = cfg.roster_public_profile
        payload["roster"] = build_public_roster_entries(show_qq_by_account=show_qq_by_account)
    else:
        payload["roster_public"] = False
    return payload


async def maybe_build_corpus_hot_snapshot(
    cfg: CommunityStatsConfig, endpoint: str, deployment: str
) -> dict[str, object] | None:
    global _pending_snapshot
    from pallas.product.community_stats.store import load_community_stats_state
    from pallas.product.corpus.config import community_contribute_enabled
    from pallas.product.corpus.local_hot import build_corpus_hot_snapshot_items

    if not community_contribute_enabled():
        clear_pending_snapshot()
        return None
    now = int(time.time())
    interval = max(300, int(cfg.corpus_hot_snapshot_interval_sec))
    if _pending_snapshot:
        target, owner, sampled, snapshot = _pending_snapshot
        if (target, owner) == (endpoint, deployment) and 0 <= now - sampled < interval:
            return snapshot
        clear_pending_snapshot()
    state = load_community_stats_state()
    last = int(state.get("corpus_hot_snapshot_unix") or 0)
    if state.get("corpus_hot_snapshot_endpoint", endpoint) == endpoint and 0 <= now - last < interval:
        return None
    try:
        items = await build_corpus_hot_snapshot_items()
    except Exception as e:
        logger.debug("community_stats: corpus hot snapshot build failed: {}", e)
        return None
    if not items:
        return None
    snapshot = {"as_of": now, "items": items[:40]}
    _pending_snapshot = endpoint, deployment, now, snapshot
    return snapshot


def _headers(cfg: CommunityStatsConfig) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    token = (cfg.token or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


async def _post_heartbeat(
    client: httpx.AsyncClient,
    endpoint: str,
    *,
    payload: dict[str, object],
    cfg: CommunityStatsConfig,
    timeout_sec: float,
) -> bool:
    resp = await client.post(endpoint, json=payload, headers=_headers(cfg), timeout=timeout_sec)
    if resp.status_code == 200:
        if "corpus_hot_snapshot" in payload:
            try:
                body = resp.json()
            except ValueError:
                body = None
            if isinstance(body, dict) and body.get("ok", True) is True:
                if body.get("snapshot_accepted", True) is True:
                    touch_corpus_hot_snapshot_unix(int(time.time()), endpoint)
                clear_pending_snapshot()
        save_heartbeat_endpoint(endpoint)
        touch_last_heartbeat_ok_unix()
        logger.debug(
            "Community statistics heartbeat succeeded for deployment [{}]",
            payload["deployment_id"],
        )
        return True
    if resp.status_code == 429:
        logger.warning("Community statistics heartbeat was rate limited")
    else:
        logger.warning(
            "Community statistics heartbeat returned HTTP [{}], response bytes [{}]",
            resp.status_code,
            len(resp.content),
        )
    return False


async def send_community_stats_heartbeat() -> bool:
    cfg = get_community_stats_config()
    urls = heartbeat_urls_for_config(cfg)
    if not urls:
        logger.warning("community_stats: no endpoint configured, skip heartbeat")
        return False
    if is_auto_endpoint_mode(cfg):
        touch_primary_probe_unix()
    show_qq_by_account: dict[int, bool] | None = None
    if cfg.roster_public:
        from pallas.core.foundation.db.pallas_console_data import bot_community_roster_show_qq_by_accounts
        from pallas.core.platform.multi_bot.fleet import get_catalog_bot_ids

        inventory = get_catalog_bot_ids()
        if inventory:
            show_qq_by_account = await bot_community_roster_show_qq_by_accounts(list(inventory))
    payload = build_heartbeat_payload(show_qq_by_account=show_qq_by_account)
    snapshot = await maybe_build_corpus_hot_snapshot(cfg, urls[0], str(payload["deployment_id"]))
    if snapshot is not None:
        payload["corpus_hot_snapshot"] = snapshot
    try:
        async with scrub_http_log_noise():
            async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_SEC) as client:
                for endpoint in urls:
                    try:
                        if await _post_heartbeat(
                            client,
                            endpoint,
                            payload=payload,
                            cfg=cfg,
                            timeout_sec=_HTTP_TIMEOUT_SEC,
                        ):
                            return True
                    except httpx.HTTPError as e:
                        logger.warning("Community statistics heartbeat failed for endpoint [{}]: [{}]", endpoint, e)
    except httpx.HTTPError as e:
        logger.warning(f"community_stats: heartbeat failed: {e}")
    return False

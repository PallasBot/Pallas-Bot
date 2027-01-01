"""Bounded read-only reconciliation; remote execution never authorizes delivery."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from urllib.parse import quote

import httpx

from pallas.core.platform.ai_callback.media_origin import media_submit_origin
from pallas.core.platform.ai_callback.media_task_ledger import (
    expire_stale_media_tasks,
    note_reconciliation_attempt,
    reconciliation_candidates,
    record_remote_media_failure,
)

_MAX_BODY_BYTES = 65_536
_TOTAL_TIMEOUT_SEC = 20


async def _fetch_execution(
    client: httpx.AsyncClient,
    base: str,
    request_id: str,
    headers: dict[str, str],
) -> dict | None:
    url = f"{base}/v1/media/tasks/{quote(request_id, safe='')}"
    try:
        async with client.stream("GET", url, headers=headers) as response:
            if response.status_code != 200:
                return None
            content = bytearray()
            async for chunk in response.aiter_bytes():
                if len(content) + len(chunk) > _MAX_BODY_BYTES:
                    return None
                content.extend(chunk)
        payload = json.loads(content)
        return payload if isinstance(payload, dict) else None
    except (httpx.HTTPError, ValueError):
        return None


def _loaded_config_module(plugin_id: str):
    """Do not import/enable plugin just for a read-only probe."""
    from pallas.core.platform.plugin_runtime.resolve import loaded_plugin_module_prefix, plugin_identity

    prefix = loaded_plugin_module_prefix(plugin_id) or plugin_identity(plugin_id).pip_module_prefix
    return sys.modules.get(f"{prefix}.config") if prefix else None


def _configured_connection(local: dict) -> tuple[str, dict[str, str]] | None:
    """Resolve the same effective service base and auth as the submitting path.

    A historical binding without a trusted origin digest is intentionally skipped.
    Merely deriving current LLM host for a custom media plugin could misattribute its task.
    """
    from pallas.core.platform.ai_callback.task_types import CHAT_DRUNK_TASK_TYPE

    capability = local["capability"]
    if capability == "tts" and local.get("details", {}).get("parent_task_type") == CHAT_DRUNK_TASK_TYPE:
        from pallas.product.llm.config import llm_server_base_url
        from pallas.product.llm.drunk_tts import _media_auth_headers

        base = llm_server_base_url()
        headers = _media_auth_headers()
    else:
        tts = _loaded_config_module("tts")
        if tts is None:
            return None
        if capability == "tts":
            base = tts.tts_server_url()
        else:
            sing = _loaded_config_module("sing")
            if sing is None:
                return None
            base = sing.sing_server_url()
        headers = tts.tts_auth_headers()
    if not headers.get("Authorization") or media_submit_origin(base) != local.get("media_submit_origin"):
        return None
    return base.rstrip("/"), headers


async def reconcile_media_tasks_once() -> None:
    # Hard registry and delivery cutoffs cannot be deferred while remote is down.
    # Give local soft-silence candidates a chance to be checked before closing them.
    await asyncio.to_thread(expire_stale_media_tasks, soft=False)
    try:
        if os.environ.get("PALLAS_MEDIA_TASK_RECONCILE", "").strip().lower() not in {"1", "true", "yes"}:
            return
        active = await asyncio.to_thread(reconciliation_candidates, limit=16)
        async with httpx.AsyncClient(timeout=3, trust_env=False, follow_redirects=False) as client:
            async with asyncio.timeout(_TOTAL_TIMEOUT_SEC):
                for local in active:
                    request_id = local["request_id"]
                    origin = local["media_submit_origin"]
                    # Advance only the candidate actually being visited, including
                    # unavailable config or failure. Timeout does not skip the tail.
                    if not await asyncio.to_thread(
                        note_reconciliation_attempt,
                        request_id,
                        origin,
                        expected_last_reconciled_at=local["last_reconciled_at"],
                    ):
                        continue
                    try:
                        connection = await asyncio.to_thread(_configured_connection, local)
                        if connection is None:
                            continue
                        base, headers = connection
                        remote = await _fetch_execution(client, base, request_id, headers)
                        if (
                            remote
                            and remote.get("data_source") == "redis"
                            and remote.get("request_id") == request_id
                            and remote.get("capability") == f"media.{local['capability']}"
                            and remote.get("state") in {"failed", "cancelled", "timeout"}
                        ):
                            await asyncio.to_thread(
                                record_remote_media_failure,
                                request_id,
                                local["capability"],
                                remote["state"],
                                remote.get("failure_class"),
                                origin=origin,
                                stages=remote.get("stages"),
                            )
                    except Exception as exc:  # noqa: BLE001 - one bad candidate cannot stall the cycle
                        from nonebot import logger

                        from pallas.core.foundation.logging.throttle import log_rate_limited

                        log_rate_limited(
                            logger,
                            "debug",
                            "media_reconcile.candidate",
                            "Media reconciliation skipped [{}]",
                            type(exc).__name__,
                        )
    finally:
        await asyncio.to_thread(expire_stale_media_tasks)


async def reconcile_media_tasks_periodically() -> None:
    while True:
        try:
            await reconcile_media_tasks_once()
        except Exception as exc:  # noqa: BLE001 - observability must not interrupt Bot startup or callbacks
            from nonebot import logger

            logger.debug("Media reconciliation deferred [{}]", type(exc).__name__)
        await asyncio.sleep(60)

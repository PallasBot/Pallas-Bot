"""Bounded read-only reconciliation; remote execution never authorizes delivery."""

from __future__ import annotations

import asyncio
import os
import re
from urllib.parse import quote

import httpx

from pallas.core.platform.ai_callback.ai_bearer import resolve_ai_bearer_token
from pallas.core.platform.ai_callback.media_task_ledger import (
    expire_stale_media_tasks,
    list_media_tasks,
    record_remote_media_failure,
)

_MAX_BODY_BYTES = 65_536


async def _fetch_execution(client: httpx.AsyncClient, base: str, request_id: str, token: str) -> dict | None:
    url = f"{base}/v1/media/tasks/{quote(request_id, safe='')}"
    try:
        async with client.stream("GET", url, headers={"Authorization": f"Bearer {token}"}) as response:
            if response.status_code != 200:
                return None
            content = bytearray()
            async for chunk in response.aiter_bytes():
                if len(content) + len(chunk) > _MAX_BODY_BYTES:
                    return None
                content.extend(chunk)
        import json

        payload = json.loads(content)
        return payload if isinstance(payload, dict) else None
    except (httpx.HTTPError, ValueError):
        return None


async def reconcile_media_tasks_once() -> None:
    await asyncio.to_thread(expire_stale_media_tasks)
    if os.environ.get("PALLAS_MEDIA_TASK_RECONCILE", "").strip().lower() not in {"1", "true", "yes"}:
        return
    token = await asyncio.to_thread(resolve_ai_bearer_token)
    if not token:
        return
    from pallas.product.llm.config import llm_server_base_url

    base = (await asyncio.to_thread(llm_server_base_url)).rstrip("/")
    active = await asyncio.to_thread(list_media_tasks, state="active", limit=16)
    async with httpx.AsyncClient(timeout=3, trust_env=False, follow_redirects=False) as client:
        async with asyncio.timeout(20):
            for local in active["items"]:
                request_id = local["request_id"]
                if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", request_id):
                    continue
                remote = await _fetch_execution(client, base, request_id, token)
                if (
                    remote
                    and remote.get("data_source") == "redis"
                    and remote.get("request_id") == request_id
                    and remote.get("capability") == f"media.{local['capability']}"
                    and remote.get("state") in {"failed", "cancelled"}
                ):
                    await asyncio.to_thread(
                        record_remote_media_failure,
                        request_id,
                        local["capability"],
                        remote["state"],
                        remote.get("failure_class"),
                    )


async def reconcile_media_tasks_periodically() -> None:
    while True:
        try:
            await reconcile_media_tasks_once()
        except Exception as exc:  # noqa: BLE001 - observability must not interrupt Bot startup or callbacks
            from nonebot import logger

            logger.debug("Media reconciliation deferred [{}]", type(exc).__name__)
        await asyncio.sleep(60)

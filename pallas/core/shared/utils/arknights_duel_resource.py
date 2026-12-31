"""决斗泰拉资源：缺表/缺头像时自动拉取。"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path  # noqa: TC003
from tempfile import TemporaryDirectory

import httpx
from nonebot import logger

from pallas.core.domain.arknights.duel_sync import (
    MIN_AVATAR_BYTES,
    avatar_install_path,
    avatar_local_path,
    count_valid_avatars,
    download_avatar_sync,
    is_avatar_file_valid,
    load_operators_payload,
    operator_ids_from_payload,
)
from pallas.core.domain.arknights.sources import AVATAR_URL_TEMPLATE

_json_lock = asyncio.Lock()
_bulk_avatar_lock = asyncio.Lock()
_avatar_locks: dict[str, asyncio.Lock] = {}


def _avatar_lock(char_id: str) -> asyncio.Lock:
    if char_id not in _avatar_locks:
        _avatar_locks[char_id] = asyncio.Lock()
    return _avatar_locks[char_id]


async def _download_avatar_async(client: httpx.AsyncClient, char_id: str, dest: Path) -> bool:
    url = AVATAR_URL_TEMPLATE.format(char_id=char_id)
    try:
        resp = await client.get(url)
        resp.raise_for_status()
        data = resp.content
    except (httpx.HTTPError, OSError) as err:
        logger.debug(f"ark avatar download fail {char_id}: {err}")
        return False
    if len(data) < MIN_AVATAR_BYTES:
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=dest.parent) as folder:
        tmp = Path(folder) / "avatar.png"
        await asyncio.to_thread(tmp.write_bytes, data)
        if not is_avatar_file_valid(tmp):
            return False
        tmp.replace(dest)
    return True


async def sync_operators_json_async() -> bool:
    from pallas.product.arknights_kb.packs import manager

    return await manager.prepare("arknights_operators")


def operators_json_ready() -> bool:
    payload = load_operators_payload()
    if not payload:
        return False
    return int(payload.get("count") or 0) > 0 and bool(operator_ids_from_payload(payload))


async def ensure_operators_json() -> bool:
    if operators_json_ready():
        return True
    async with _json_lock:
        if operators_json_ready():
            return True
        try:
            return await sync_operators_json_async()
        except Exception as err:
            logger.error(f"arknights duel: sync operators json failed: {err}")
            return False


async def sync_missing_avatars_async(
    operator_ids: list[str],
    *,
    missing_only: bool = True,
    concurrency: int = 8,
) -> tuple[int, int]:
    pending = [cid for cid in operator_ids if not (missing_only and is_avatar_file_valid(avatar_local_path(cid)))]
    if not pending:
        return 0, 0

    sem = asyncio.Semaphore(max(1, concurrency))
    ok = 0

    async def one(cid: str) -> bool:
        async with sem:
            dest = avatar_install_path(cid)
            timeout = httpx.Timeout(60.0)
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
                return await _download_avatar_async(client, cid, dest)

    results = await asyncio.gather(*(one(cid) for cid in pending), return_exceptions=True)
    for item in results:
        if item is True:
            ok += 1
    return ok, len(pending)


async def ensure_duel_avatars_bulk(
    *,
    min_ratio: float = 0.85,
) -> bool:
    """批量补全缺失头像。"""
    payload = load_operators_payload()
    if not payload:
        return False
    ids = operator_ids_from_payload(payload)
    if not ids:
        return False
    have = count_valid_avatars(ids)
    if have >= len(ids) * min_ratio:
        return True

    async with _bulk_avatar_lock:
        have = count_valid_avatars(ids)
        if have >= len(ids) * min_ratio:
            return True
        logger.info("决斗资源：头像 {}/{} 补全中", have, len(ids))
        ok, tried = await sync_missing_avatars_async(ids, missing_only=True)
        logger.info("Arknights duel avatar sync completed with [{}] successes from [{}] attempts.", ok, tried)
        return (have + ok) >= len(ids) * min_ratio


async def ensure_duel_avatar(char_id: str, *, allow_download: bool = True) -> Path | None:
    """返回本地头像路径；允许时按需下载单张。"""
    cid = (char_id or "").strip()
    if not re.fullmatch(r"char_[a-zA-Z0-9_]+", cid):
        return None
    dest = avatar_local_path(cid)
    if is_avatar_file_valid(dest):
        return dest
    if not allow_download:
        return None

    async with _avatar_lock(cid):
        if is_avatar_file_valid(dest):
            return dest
        timeout = httpx.Timeout(60.0)
        try:
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
                ok = await _download_avatar_async(client, cid, dest)
        except Exception as err:
            logger.warning(f"arknights duel: avatar {cid} download error: {err}")
            ok = False
        if not ok:
            ok = await asyncio.to_thread(download_avatar_sync, cid, dest)
        return dest if ok and is_avatar_file_valid(dest) else None


async def ensure_arknights_duel_resources(
    *,
    sync_json: bool = True,
    bulk_avatars: bool = False,
) -> bool:
    """缺 JSON 则拉表；bulk_avatars 为 True 时批量补头像。"""
    json_ok = True
    if sync_json:
        json_ok = await ensure_operators_json()
    if bulk_avatars and json_ok:
        await ensure_duel_avatars_bulk()
    return json_ok


def needs_background_arknights_sync(*, sync_json: bool, bulk_avatars: bool) -> bool:
    """是否需要在启动后后台拉取。"""
    if bulk_avatars:
        return True
    return sync_json and not operators_json_ready()


def schedule_arknights_duel_resource_sync(*, sync_json: bool = True, bulk_avatars: bool = False) -> None:
    from pallas.product.arknights_kb.packs import manager

    if sync_json and not operators_json_ready():
        manager.schedule("arknights_operators", automatic=True)
    if bulk_avatars:
        manager.legacy_enabled.add("duel_avatars")
        manager.schedule("duel_avatars", automatic=True)

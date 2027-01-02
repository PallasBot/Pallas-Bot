"""find_by_keywords 进程内 TTL 缓存，减轻复读热路径远程 HTTP。"""

from __future__ import annotations

import asyncio
import time
from heapq import nsmallest
from typing import TYPE_CHECKING, Literal

from nonebot import logger

from pallas.core.foundation.db.pool_budget import is_pg_pool_timeout_error
from pallas.core.platform.ingress.hotpath_metrics import record_reply_decision
from pallas.product.corpus.reply_perf_config import find_cache_max_entries, find_cache_ttl_sec

if TYPE_CHECKING:
    from pallas.core.foundation.db.modules import Context

_find_cache: dict[str, tuple[float, Context | None]] = {}
_reply_find_cache: dict[str, tuple[float, Context | None]] = {}
_find_inflight: dict[str, asyncio.Task[Context | None]] = {}
_reply_find_inflight: dict[str, asyncio.Task[Context | None]] = {}
_find_lock = asyncio.Lock()
_REPLY_DB_FAIL_TTL_SEC = 2.0
_reply_db_fail_until: dict[str, float] = {}
_reply_started: dict[asyncio.Task, float] = {}
_last_find_sweep: dict[int, float] = {}


def prune_find_cache(cache: dict[str, tuple[float, Context | None]], now: float, ttl: float) -> None:
    capacity = find_cache_max_entries()
    cache_id = id(cache)
    if len(cache) <= capacity and now - _last_find_sweep.get(cache_id, float("-inf")) < max(5.0, ttl):
        return
    _last_find_sweep[cache_id] = now
    for key in [key for key, (expiry, _) in cache.items() if expiry <= now]:
        cache.pop(key)
    overflow = len(cache) - capacity
    if overflow > 0:
        for key in nsmallest(overflow, cache, key=lambda key: cache[key][0]):
            cache.pop(key)


def reply_inflight_metrics() -> dict[str, int]:
    starts = _reply_started.copy()
    now = time.monotonic()
    return {
        "corpus_inflight": len(starts),
        "corpus_oldest_ms": int((now - min(starts.values(), default=now)) * 1000),
    }


def finish_find(
    task: asyncio.Task[Context | None],
    *,
    key: str,
    cache: dict[str, tuple[float, Context | None]],
    inflight: dict[str, asyncio.Task[Context | None]],
) -> None:
    # 回调与字典读写在同一事件循环内执行，中间没有 await。
    _reply_started.pop(task, None)
    error = None if task.cancelled() else task.exception()
    if inflight.get(key) is not task:
        return
    inflight.pop(key)
    if task.cancelled():
        return
    if error is not None:
        if is_pg_pool_timeout_error(error):
            mark_reply_db_fail(key)
        return
    if not reply_db_fail_active(key):
        now = time.monotonic()
        ttl = find_cache_ttl_sec()
        cache[key] = (now + ttl, task.result())
        prune_find_cache(cache, now, ttl)


def _reply_db_fail_active(key: str, *, now: float | None = None) -> bool:
    exp = _reply_db_fail_until.get(key)
    if exp is None:
        return False
    cur = time.monotonic() if now is None else now
    if cur < exp:
        return True
    _reply_db_fail_until.pop(key, None)
    return False


def mark_reply_db_fail(keywords: str) -> None:
    key = (keywords or "").strip()
    if key:
        now = time.monotonic()
        if len(_reply_db_fail_until) >= 1024:
            for stale in [k for k, expiry in _reply_db_fail_until.items() if expiry <= now]:
                _reply_db_fail_until.pop(stale, None)
        _reply_db_fail_until[key] = now + _REPLY_DB_FAIL_TTL_SEC


def reply_db_fail_active(keywords: str) -> bool:
    key = (keywords or "").strip()
    if not key:
        return False
    return _reply_db_fail_active(key)


async def _cached_find(
    cache: dict[str, tuple[float, Context | None]],
    inflight: dict[str, asyncio.Task[Context | None]],
    keywords: str,
    loader,
    *,
    for_reply: bool = False,
) -> Context | None:
    key = (keywords or "").strip()
    if not key:
        return None
    now = time.monotonic()
    if _reply_db_fail_active(key, now=now):
        if for_reply:
            record_reply_decision("corpus_cooldown")
            logger.debug(
                "Corpus find reply was skipped during reply database failure cooldown for keyword length [{}]",
                len(key),
            )
        return None
    task: asyncio.Task[Context | None] | None = None
    async with _find_lock:
        hit = cache.get(key)
        if hit is not None and now >= hit[0]:
            cache.pop(key, None)
            hit = None
            if for_reply:
                record_reply_decision("corpus_expired")
        prune_find_cache(cache, now, find_cache_ttl_sec())
        if hit is not None:
            _, val = hit
            if for_reply:
                record_reply_decision("corpus_hit" if val is not None else "corpus_negative_hit")
            return val
        task = inflight.get(key)
        if task is None:
            task = asyncio.create_task(loader(key))
            inflight[key] = task
            task.add_done_callback(lambda done: finish_find(done, key=key, cache=cache, inflight=inflight))
            if for_reply:
                _reply_started[task] = now
                record_reply_decision("corpus_miss")
        elif for_reply:
            record_reply_decision("corpus_coalesced")

    try:
        return await asyncio.shield(task)
    except Exception as exc:
        if is_pg_pool_timeout_error(exc):
            if for_reply:
                logger.debug(
                    "Corpus find reply was skipped after database timeout for keyword length [{}]",
                    len(key),
                )
            return None
        raise


async def cached_find_by_keywords(
    keywords: str,
    loader,
) -> Context | None:
    return await _cached_find(_find_cache, _find_inflight, keywords, loader)


async def cached_find_by_keywords_for_reply(
    keywords: str,
    loader,
) -> Context | None:
    return await _cached_find(_reply_find_cache, _reply_find_inflight, keywords, loader, for_reply=True)


async def invalidate_find_cache(
    keywords: str | None = None, *, reason: Literal["learn", "prefetch", "other"] = "other"
) -> None:
    async with _find_lock:
        if keywords is None:
            record_reply_decision("corpus_clear")
            _find_cache.clear()
            _reply_find_cache.clear()
            _find_inflight.clear()
            _reply_find_inflight.clear()
            _reply_db_fail_until.clear()
            _last_find_sweep.clear()
            return
        key = keywords.strip()
        if key:
            if key in _reply_find_cache or key in _reply_find_inflight:
                record_reply_decision("corpus_invalidated")
                record_reply_decision(f"corpus_invalidated_{reason}")
            _find_cache.pop(key, None)
            _reply_find_cache.pop(key, None)
            _find_inflight.pop(key, None)
            _reply_find_inflight.pop(key, None)
            _reply_db_fail_until.pop(key, None)


async def reset_find_cache_for_tests() -> None:
    await invalidate_find_cache(None)

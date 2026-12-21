"""find_by_keywords 进程内 TTL 缓存，减轻复读热路径远程 HTTP。"""

from __future__ import annotations

import asyncio
import time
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
        cache[key] = (time.monotonic() + find_cache_ttl_sec(), task.result())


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
        if hit is not None:
            exp, val = hit
            if now < exp:
                if for_reply:
                    record_reply_decision("corpus_hit" if val is not None else "corpus_negative_hit")
                return val
            cache.pop(key, None)
            if for_reply:
                record_reply_decision("corpus_expired")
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
        cache_max = find_cache_max_entries()
        if len(cache) > cache_max:
            stale = [k for k, (e, _) in cache.items() if now >= e]
            for k in stale:
                cache.pop(k, None)
            if len(cache) > cache_max:
                if for_reply:
                    record_reply_decision("corpus_capacity_clear")
                cache.clear()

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

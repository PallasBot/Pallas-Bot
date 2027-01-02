"""复读 context_exists_by_keywords 的进程内 TTL 门禁，减轻每条群消息的学习路径 DB 压力。"""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from pallas.core.foundation.db.context_repo_access import context_repo

if TYPE_CHECKING:
    from collections.abc import Iterable

_CONTEXT_EXISTS_CACHE_TTL_SEC = 45.0
_CONTEXT_EXISTS_CACHE_MAX = 100_000
_exists_cache: OrderedDict[str, tuple[float, bool]] = OrderedDict()
_exists_lock = asyncio.Lock()
_last_exists_sweep = float("-inf")


@dataclass
class ExistsGeneration:
    token: object = field(default_factory=object)
    readers: int = 0


_exists_generation: dict[str, ExistsGeneration] = {}
_fetch_tasks: dict[object, asyncio.Task[bool]] = {}


def put_context_exists_locked(keywords: str, exists: bool) -> None:
    global _last_exists_sweep
    now = time.monotonic()
    if now - _last_exists_sweep >= _CONTEXT_EXISTS_CACHE_TTL_SEC:
        for key in [key for key, (expiry, _) in _exists_cache.items() if expiry <= now]:
            _exists_cache.pop(key)
        _last_exists_sweep = now
    _exists_cache[keywords] = (now + _CONTEXT_EXISTS_CACHE_TTL_SEC, exists)
    _exists_cache.move_to_end(keywords)
    if len(_exists_cache) > _CONTEXT_EXISTS_CACHE_MAX:
        _exists_cache.popitem(last=False)


async def invalidate_context_exists_cache(keywords: str | Iterable[str] | None = None) -> None:
    """写入或清理语料后使存在性缓存失效；不传参则清空全部。"""
    global _last_exists_sweep
    async with _exists_lock:
        if keywords is None:
            for task in _fetch_tasks.values():
                task.cancel()
            _fetch_tasks.clear()
            _exists_cache.clear()
            _exists_generation.clear()
            _last_exists_sweep = float("-inf")
            return

        keys = [keywords] if isinstance(keywords, str) else keywords
        for kw in keys:
            key = str(kw)
            _exists_cache.pop(key, None)
            generation = _exists_generation.get(key)
            if generation is not None:
                generation.token = object()


async def reset_context_exists_cache() -> None:
    await invalidate_context_exists_cache(None)


async def note_context_exists(keywords: str) -> None:
    """本地刚写入/确认存在后标记，避免紧接着再次查库。"""
    if not keywords:
        return
    async with _exists_lock:
        put_context_exists_locked(keywords, True)


async def _fetch_exists_db(keywords: str) -> bool:
    repo = context_repo
    local_exists = getattr(repo, "local_context_exists_by_keywords", None)
    if callable(local_exists):
        return await local_exists(keywords)
    return await repo.context_exists_by_keywords(keywords)


async def context_exists_for_learn(keywords: str) -> bool:
    """带 TTL 与并发去重的 context 存在性查询。"""
    if not keywords:
        return False

    while True:
        async with _exists_lock:
            hit = _exists_cache.get(keywords)
            if hit is not None and time.monotonic() < hit[0]:
                return hit[1]
            _exists_cache.pop(keywords, None)

            generation = _exists_generation.get(keywords)
            if generation is None:
                generation = _exists_generation[keywords] = ExistsGeneration()
            generation.readers += 1
            token = generation.token
            task = _fetch_tasks.get(token)
            if task is None:
                task = _fetch_tasks[token] = asyncio.create_task(_fetch_exists_db(keywords))

        try:
            exists = await task
            async with _exists_lock:
                if _exists_generation.get(keywords) is generation and generation.token is token:
                    put_context_exists_locked(keywords, exists)
                    return exists
        finally:
            async with _exists_lock:
                if task.done() and _fetch_tasks.get(token) is task:
                    _fetch_tasks.pop(token)
                generation.readers -= 1
                if generation.readers == 0 and _exists_generation.get(keywords) is generation:
                    _exists_generation.pop(keywords)

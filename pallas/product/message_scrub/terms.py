"""Shared Bot/group inbound scrub term edits (no matcher registration)."""

from __future__ import annotations

import asyncio
from collections import defaultdict

from .group_extra import (
    MAX_GROUP_SCRUB_EXTRA_WORDS,
    apply_bot_scrub_extra_local,
    apply_group_scrub_extra_local,
    normalize_group_scrub_extra,
)

_group_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
_bot_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)


def group_scrub_lock(group_id: int) -> asyncio.Lock:
    """同一群的读写序列化锁，避免并发 RMW 丢词（仅同进程）。"""
    return _group_locks[int(group_id)]


def bot_scrub_lock(bot_id: int) -> asyncio.Lock:
    """同一 Bot 的读写序列化锁，避免并发 RMW 丢词（仅同进程）。"""
    return _bot_locks[int(bot_id)]


async def _load_group_words(group_id: int) -> list[str]:
    from pallas.core.foundation.db import make_group_config_repository

    repo = make_group_config_repository()
    row = await repo.get(int(group_id), ignore_cache=True)
    raw = getattr(row, "message_scrub_extra", None) if row is not None else None
    return list(raw or [])


async def _save_group_words(group_id: int, words: list[str]) -> None:
    from pallas.core.foundation.db import make_group_config_repository

    repo = make_group_config_repository()
    await repo.upsert_field(int(group_id), "message_scrub_extra", list(words))
    apply_group_scrub_extra_local(int(group_id), list(words))


async def _load_bot_words(bot_id: int) -> list[str]:
    from pallas.core.foundation.db import make_bot_config_repository

    repo = make_bot_config_repository()
    row = await repo.get(int(bot_id), ignore_cache=True)
    raw = getattr(row, "message_scrub_extra", None) if row is not None else None
    return list(raw or [])


async def _save_bot_words(bot_id: int, words: list[str]) -> None:
    from pallas.core.foundation.db import make_bot_config_repository

    repo = make_bot_config_repository()
    await repo.upsert_field(int(bot_id), "message_scrub_extra", list(words))
    apply_bot_scrub_extra_local(int(bot_id), list(words))


async def list_group_scrub_words(group_id: int) -> list[str]:
    return normalize_group_scrub_extra(await _load_group_words(group_id))


async def add_group_scrub_word(group_id: int, word: str) -> tuple[bool, int]:
    """追加一个词；返回 (是否有变更, 变更后词数)。大小写不敏感去重。

    先规范单词再与 current 查重：满 200 词时重复添加为 no-op，真正新词才拒绝。
    """
    async with group_scrub_lock(group_id):
        current = normalize_group_scrub_extra(await _load_group_words(group_id))
        normalized = normalize_group_scrub_extra([word])
        if not normalized:
            return False, len(current)
        new_word = normalized[0]
        if new_word.lower() in {existing.lower() for existing in current}:
            return False, len(current)
        merged = [*current, new_word]
        if len(merged) > MAX_GROUP_SCRUB_EXTRA_WORDS:
            raise ValueError(f"message_scrub_extra 最多 {MAX_GROUP_SCRUB_EXTRA_WORDS} 个词")
        await _save_group_words(group_id, merged)
        return True, len(merged)


async def remove_group_scrub_word(group_id: int, word: str) -> tuple[bool, int]:
    """移除一个词；返回 (是否有变更, 变更后词数)。只删群追加词，按 lower 等价匹配。"""
    target = word.strip().lower()
    async with group_scrub_lock(group_id):
        current = normalize_group_scrub_extra(await _load_group_words(group_id))
        remaining = [w for w in current if w.lower() != target]
        if len(remaining) == len(current):
            return False, len(current)
        await _save_group_words(group_id, remaining)
        return True, len(remaining)


async def list_bot_scrub_words(bot_id: int) -> list[str]:
    return normalize_group_scrub_extra(await _load_bot_words(bot_id))


async def add_bot_scrub_word(bot_id: int, word: str) -> tuple[bool, int]:
    """为当前 Bot 追加一个词；返回 (是否有变更, 变更后词数)。大小写不敏感去重。"""
    async with bot_scrub_lock(bot_id):
        current = normalize_group_scrub_extra(await _load_bot_words(bot_id))
        normalized = normalize_group_scrub_extra([word])
        if not normalized:
            return False, len(current)
        new_word = normalized[0]
        if new_word.lower() in {existing.lower() for existing in current}:
            return False, len(current)
        merged = [*current, new_word]
        if len(merged) > MAX_GROUP_SCRUB_EXTRA_WORDS:
            raise ValueError(f"message_scrub_extra 最多 {MAX_GROUP_SCRUB_EXTRA_WORDS} 个词")
        await _save_bot_words(bot_id, merged)
        return True, len(merged)


async def remove_bot_scrub_word(bot_id: int, word: str) -> tuple[bool, int]:
    """移除当前 Bot 的一个词；返回 (是否有变更, 变更后词数)。只删 Bot 追加词，按 lower 等价匹配。"""
    target = word.strip().lower()
    async with bot_scrub_lock(bot_id):
        current = normalize_group_scrub_extra(await _load_bot_words(bot_id))
        remaining = [w for w in current if w.lower() != target]
        if len(remaining) == len(current):
            return False, len(current)
        await _save_bot_words(bot_id, remaining)
        return True, len(remaining)

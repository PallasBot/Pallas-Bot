"""复读候选短缓存：命中结果 + 空结果（负缓存），降低热群重复查库。

候选受账号屏蔽词、近期回复和性格影响，正负结果均按群和账号隔离。
"""

from __future__ import annotations

import hashlib
import time
from typing import Any

from pallas.core.foundation.config.repo_settings import repo_env_raw_value

_CACHE: dict[str, tuple[float, Any]] = {}
_NEGATIVE = object()
_DEFAULT_HIT_TTL_SEC = 8.0
_DEFAULT_NEGATIVE_TTL_SEC = 20.0
_MAX_ENTRIES = 8192


def repeater_bundle_cache_ttl_sec() -> float:
    """正命中 TTL；``0`` 关闭正缓存。"""
    raw = repo_env_raw_value("PALLAS_REPEATER_BUNDLE_CACHE_SEC")
    if raw is None:
        return _DEFAULT_HIT_TTL_SEC
    try:
        return max(0.0, float(str(raw).strip()))
    except ValueError:
        return _DEFAULT_HIT_TTL_SEC


def repeater_bundle_negative_cache_ttl_sec() -> float:
    """空结果 / 跳过查库的负缓存 TTL；``0`` 关闭负缓存。"""
    raw = repo_env_raw_value("PALLAS_REPEATER_BUNDLE_NEGATIVE_CACHE_SEC")
    if raw is None:
        return _DEFAULT_NEGATIVE_TTL_SEC
    try:
        return max(0.0, float(str(raw).strip()))
    except ValueError:
        return _DEFAULT_NEGATIVE_TTL_SEC


def clear_repeater_bundle_cache() -> None:
    _CACHE.clear()


clear_repeater_bundle_cache_for_tests = clear_repeater_bundle_cache


def reply_bundle_cache_key(
    group_id: int, bot_id: int, raw_message: str, keywords: str, scope: tuple[int, ...] | None = None
) -> str:
    return hashlib.blake2b(
        repr((int(group_id), int(bot_id), raw_message, keywords, scope)).encode(),
        digest_size=16,
    ).hexdigest()


def _prune_if_needed() -> None:
    if len(_CACHE) < _MAX_ENTRIES:
        return
    now = time.monotonic()
    stale = [k for k, (exp, _) in _CACHE.items() if exp <= now]
    for k in stale[: _MAX_ENTRIES // 2]:
        _CACHE.pop(k, None)
    if len(_CACHE) >= _MAX_ENTRIES:
        for k in list(_CACHE.keys())[: _MAX_ENTRIES // 4]:
            _CACHE.pop(k, None)


def _read_entry(key: str) -> tuple[bool, Any | None] | None:
    """Return None if absent/expired; else (is_negative, bundle_or_none)."""
    hit = _CACHE.get(key)
    if hit is None:
        return None
    exp, value = hit
    if time.monotonic() >= exp:
        _CACHE.pop(key, None)
        return None
    if value is _NEGATIVE:
        return True, None
    return False, value


def lookup_cached_reply_bundle(
    group_id: int,
    bot_id: int,
    raw_message: str,
    keywords: str,
    scope: tuple[int, ...] | None = None,
) -> tuple[bool, bool, Any | None]:
    """查缓存。

    Returns:
        (hit, negative, bundle)
        - hit=False: 未命中，需查库
        - hit=True, negative=True, bundle=None: 负缓存（已确认无候选）
        - hit=True, negative=False, bundle=...: 正命中
    """
    bot_key = reply_bundle_cache_key(group_id, bot_id, raw_message, keywords, scope)
    got = _read_entry(bot_key)
    if got is None:
        return False, False, None
    is_neg, bundle = got
    ttl = repeater_bundle_negative_cache_ttl_sec() if is_neg else repeater_bundle_cache_ttl_sec()
    if ttl <= 0:
        _CACHE.pop(bot_key, None)
        return False, False, None
    return True, is_neg, bundle


def get_cached_reply_bundle(group_id: int, bot_id: int, raw_message: str, keywords: str) -> Any | None:
    """兼容旧调用：仅返回正命中的 bundle；负缓存视为未命中。"""
    from .responder import corpus_scope

    hit, negative, bundle = lookup_cached_reply_bundle(group_id, bot_id, raw_message, keywords, corpus_scope(group_id))
    if hit and not negative:
        return bundle
    return None


def store_cached_reply_bundle(
    group_id: int,
    bot_id: int,
    raw_message: str,
    keywords: str,
    bundle: Any,
    scope: tuple[int, ...] | None = None,
) -> None:
    """写入正命中；``bundle is None`` 时请改用 ``store_cached_reply_miss``。"""
    ttl = repeater_bundle_cache_ttl_sec()
    if ttl <= 0 or bundle is None:
        return
    _prune_if_needed()
    key = reply_bundle_cache_key(group_id, bot_id, raw_message, keywords, scope)
    _CACHE[key] = (time.monotonic() + ttl, bundle)


def store_cached_reply_miss(
    group_id: int,
    bot_id: int,
    raw_message: str,
    keywords: str,
    scope: tuple[int, ...] | None = None,
) -> None:
    """仅缓存当前账号的空结果。"""
    ttl = repeater_bundle_negative_cache_ttl_sec()
    if ttl <= 0:
        return
    _prune_if_needed()
    bot_key = reply_bundle_cache_key(group_id, bot_id, raw_message, keywords, scope)
    _CACHE[bot_key] = (time.monotonic() + ttl, _NEGATIVE)

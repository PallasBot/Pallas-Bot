"""复读候选查找的限时包装，避免热群拖垮事件循环。"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any

from nonebot import logger

from pallas.core.foundation.config.repo_settings import repo_env_raw_value
from pallas.core.foundation.db.pool_budget import is_pg_pool_timeout_error
from pallas.core.platform.ingress.hotpath_metrics import record_bundle_lookup, record_reply_decision
from pallas.product.corpus.find_cache import reply_db_fail_active

from .bundle_cache import (
    lookup_cached_reply_bundle,
    reply_bundle_cache_key,
    store_cached_reply_bundle,
    store_cached_reply_miss,
)

if TYPE_CHECKING:
    from .model import Chat


_inflight_bundle_lookups: dict[str, asyncio.Task[Any]] = {}


def repeater_bundle_timeout_sec() -> float:
    """查库上限秒数；``0`` 表示不限时。默认 0.8s。"""
    raw = repo_env_raw_value("PALLAS_REPEATER_BUNDLE_TIMEOUT_SEC")
    if raw is None:
        return 0.8
    try:
        return max(0.0, float(str(raw).strip()))
    except ValueError:
        return 0.8


async def find_reply_bundle_bounded(chat: Chat) -> Any | None:
    from pallas.core.platform.ingress.repeater_timeline import mark

    data = chat.chat_data
    group_id = int(data.group_id)
    bot_id = int(data.bot_id)
    raw_message = str(data.raw_message or "")
    keywords = str(getattr(data, "keywords", "") or "")
    mark(data, "keywords")
    started = time.perf_counter()

    repeat_decision = getattr(chat, "repeat_decision", None)
    if callable(repeat_decision):
        repeat_hit, repeat_bundle = repeat_decision()
        if repeat_hit:
            mark(data, "repeat")
            record_reply_decision("bundle_repeat_bypass")
            return repeat_bundle

    from .responder import corpus_scope, plugin_config

    if not plugin_config.for_group(group_id).repeater_answer_enabled:
        mark(data, "lookup", "answer_disabled")
        return None
    scope = corpus_scope(group_id)
    key = (group_id, bot_id, raw_message, keywords)
    hit, negative, cached = lookup_cached_reply_bundle(*key, scope=scope)
    mark(data, "cache", "negative" if negative else "hit" if hit else "miss")
    if hit:
        record_bundle_lookup(
            duration_ms=(time.perf_counter() - started) * 1000.0,
            cache_hit=True,
            found=not negative,
            negative_hit=negative,
        )
        return None if negative else cached

    timeout = repeater_bundle_timeout_sec()
    lookup_key = f"{id(plugin_config)}:{reply_bundle_cache_key(*key, scope=scope)}"
    task = _inflight_bundle_lookups.get(lookup_key)
    shared = task is not None
    if task is None:
        task = asyncio.create_task(
            _find_reply_bundle(chat, limit_sec=timeout),
            name=f"repeater_bundle_lookup:{group_id}:{bot_id}",
        )
        _inflight_bundle_lookups[lookup_key] = task
        task.add_done_callback(lambda completed: _discard_inflight_bundle_lookup(lookup_key, completed))
    else:
        record_reply_decision("bundle_coalesced")
    try:
        bundle, unavailable = await asyncio.shield(task)
    except TimeoutError:
        mark(data, "lookup", "timeout")
        record_bundle_lookup(
            duration_ms=(time.perf_counter() - started) * 1000.0,
            cache_hit=False,
            error="timeout",
        )
        record_reply_decision("bundle_transient_skip")
        logger.debug(
            "repeater.find_reply_bundle timeout bot={} group={} limit_sec={}",
            bot_id,
            group_id,
            timeout,
        )
        return None
    except Exception as exc:
        error = "db_timeout" if is_pg_pool_timeout_error(exc) else "other"
        mark(data, "lookup", error)
        record_bundle_lookup(
            duration_ms=(time.perf_counter() - started) * 1000.0,
            cache_hit=False,
            error=error,
        )
        if is_pg_pool_timeout_error(exc):
            record_reply_decision("bundle_transient_skip")
            logger.debug(
                "repeater.find_reply_bundle db_timeout bot={} group={}",
                bot_id,
                group_id,
            )
        else:
            logger.debug(
                "repeater.find_reply_bundle failed bot={} group={}: {}",
                bot_id,
                group_id,
                exc,
            )
        return None

    if shared:
        mark(data, "shared")
    from . import responder

    if plugin_config is not responder.plugin_config or scope != corpus_scope(group_id):
        mark(data, "lookup", "scope_changed")
        record_reply_decision("reply_skip_scope")
        record_bundle_lookup(duration_ms=(time.perf_counter() - started) * 1000.0, cache_hit=False, found=False)
        return None
    found = bundle is not None
    record_bundle_lookup(
        duration_ms=(time.perf_counter() - started) * 1000.0,
        cache_hit=False,
        found=found,
    )
    if found:
        store_cached_reply_bundle(*key, bundle, scope=scope)
    elif unavailable or reply_db_fail_active(keywords):
        record_reply_decision("bundle_transient_skip")
    else:
        store_cached_reply_miss(*key, scope=scope)
    return bundle


async def _find_reply_bundle(chat: Chat, *, limit_sec: float) -> tuple[Any | None, bool]:
    if limit_sec <= 0:
        bundle = await chat.find_reply_bundle()
    else:
        bundle = await asyncio.wait_for(chat.find_reply_bundle(), timeout=limit_sec)
    return bundle, getattr(chat.chat_data, "reply_query_unavailable", False)


def _discard_inflight_bundle_lookup(lookup_key: str, completed: asyncio.Task[Any]) -> None:
    if not completed.cancelled():
        completed.exception()
    if _inflight_bundle_lookups.get(lookup_key) is completed:
        _inflight_bundle_lookups.pop(lookup_key, None)

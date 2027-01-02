from __future__ import annotations

import asyncio
from collections import OrderedDict, defaultdict
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


@pytest.fixture
def message_store(monkeypatch):
    from packages.repeater import message_store

    store = message_store.MessageStore
    monkeypatch.setattr(store, "_message_dict", defaultdict(list))
    monkeypatch.setattr(store, "_synced_prefix_counts", {})
    monkeypatch.setattr(store, "_late_save_time", 0)
    monkeypatch.setattr(store, "SAVE_RESERVED_SIZE", 2)
    monkeypatch.setattr(store, "SAVE_COUNT_THRESHOLD", 100)
    monkeypatch.setattr(store, "SAVE_TIME_THRESHOLD", 100)
    return store, monkeypatch


def chat_message(message_id):
    return SimpleNamespace(
        group_id=42,
        user_id=1,
        bot_id=2,
        message_id=message_id,
        reply_to_message_id=None,
        raw_message="test",
        plain_text="test",
        keywords="test",
        is_plain_text=True,
        sender_name="user",
        suppressed_by_rage=False,
        time=100 + message_id,
    )


async def test_capture_and_sync_trim_already_synced_messages(message_store):
    from packages.repeater import message_store as module
    from packages.repeater.runtime_stats import prune_repeater_runtime_caches

    store, monkeypatch = message_store
    write = AsyncMock()
    monkeypatch.setattr(module, "message_repo", SimpleNamespace(bulk_insert=write))
    for message_id in range(1, 5):
        await store.capture_message(chat_message(message_id))
    assert [row.message_id for row in store._message_dict[42]] == [3, 4]
    assert store._synced_prefix_counts[42] == 2

    monkeypatch.setattr(store, "SAVE_RESERVED_SIZE", 1)
    await store._sync()
    write.assert_not_awaited()
    assert [row.message_id for row in store._message_dict[42]] == [4]
    assert store._synced_prefix_counts[42] == 1

    await prune_repeater_runtime_caches(now=1000, ttl_sec=60)
    assert 42 not in store._message_dict
    assert 42 not in store._synced_prefix_counts


async def test_capture_preserves_unsynced_suffix_during_db_write(message_store):
    from packages.repeater import message_store as module

    store, monkeypatch = message_store
    entered = asyncio.Event()
    release = asyncio.Event()
    batches = []

    async def persist(rows):
        batches.append([row.message_id for row in rows])
        entered.set()
        await release.wait()

    monkeypatch.setattr(module, "message_repo", SimpleNamespace(bulk_insert=persist))
    for message_id in (1, 2):
        await store.capture_message(chat_message(message_id))
    await store.message_insert(chat_message(3))
    await store.capture_message(chat_message(4))
    assert store._synced_prefix_counts[42] == 2

    syncing = asyncio.create_task(store._sync())
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        monkeypatch.setattr(store, "SAVE_RESERVED_SIZE", 1)
        await store.capture_message(chat_message(5))
        await store.message_insert(chat_message(6))
    finally:
        release.set()
        await syncing

    assert [row.message_id for row in store._message_dict[42]] == [4, 5, 6]
    assert store._synced_prefix_counts[42] == 1
    await store._sync()
    assert batches == [[3, 4], [5, 6]]


def test_dispatch_sample_window_evicts_on_write_and_read(monkeypatch):
    from pallas.core.platform.ingress import dispatch_metrics as metrics

    clock = SimpleNamespace(monotonic=lambda: 100.0)
    monkeypatch.setattr(metrics, "time", clock)
    monkeypatch.setattr(metrics, "_today_key", lambda: "today")
    monkeypatch.setattr(metrics, "ingress_sample_window_sec", lambda: 10.0)
    metrics.clear_dispatch_metrics_for_tests()
    try:
        record_ingress(metrics)
        clock.monotonic = lambda: 111.0
        record_ingress(metrics)
        assert list(metrics._ingress_ms_samples) == [(111.0, 1.0)]
        assert list(metrics._ingress_full_ms_samples) == [(111.0, 2.0)]
        clock.monotonic = lambda: 122.0
        assert metrics.ingress_duration_p95_ms() is None
        assert metrics.ingress_full_duration_p95_ms() is None
        assert not metrics._ingress_ms_samples
        assert not metrics._ingress_full_ms_samples
    finally:
        metrics.clear_dispatch_metrics_for_tests()


def record_ingress(metrics):
    metrics.record_group_message_ingress(
        duration_ms=1.0,
        full_duration_ms=2.0,
        command_traffic=False,
        matchers_considered=0,
        matchers_selected=0,
        matchers_run=0,
    )


def test_dispatch_sample_capacity_and_concurrent_snapshots(monkeypatch):
    from pallas.core.platform.ingress import dispatch_metrics as metrics

    monkeypatch.setattr(metrics, "ingress_sample_window_sec", lambda: 600.0)
    monkeypatch.setattr(metrics, "_today_key", lambda: "today")
    metrics.clear_dispatch_metrics_for_tests()
    start = Barrier(3)

    def write(count):
        start.wait()
        for _ in range(count):
            record_ingress(metrics)

    def read():
        start.wait()
        for _ in range(10):
            metrics.dispatch_metrics_snapshot()

    try:
        capacity = metrics._ingress_ms_samples.maxlen
        assert capacity is not None
        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = [pool.submit(write, capacity // 2 + 1) for _ in range(2)]
            futures.append(pool.submit(read))
            for future in futures:
                future.result()
        assert len(metrics._ingress_ms_samples) == len(metrics._ingress_full_ms_samples) == capacity
    finally:
        metrics.clear_dispatch_metrics_for_tests()


@pytest.mark.parametrize("for_reply", [False, True])
async def test_find_cache_expires_out_of_order_and_evicts_by_expiry(monkeypatch, for_reply):
    from pallas.product.corpus import find_cache as module

    await module.reset_find_cache_for_tests()
    now = 100.0
    ttl = 60.0
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(module, "find_cache_ttl_sec", lambda: ttl)
    monkeypatch.setattr(module, "find_cache_max_entries", lambda: 2)
    lookup = module.cached_find_by_keywords_for_reply if for_reply else module.cached_find_by_keywords
    cache = module._reply_find_cache if for_reply else module._find_cache
    loader = AsyncMock(return_value=object())
    try:
        await lookup("long-lived", loader)
        ttl = 5.0
        await lookup("short-lived", loader)
        now += 6.0
        await lookup("long-lived", loader)
        assert list(cache) == ["long-lived"]
        await lookup("earliest", loader)
        now += 1.0
        await lookup("later", loader)
        assert set(cache) == {"long-lived", "later"}
        assert loader.await_count == 4
    finally:
        await module.reset_find_cache_for_tests()


async def test_context_note_path_expires_and_bounds_entries(monkeypatch):
    from packages.repeater import context_exists_cache as module

    await module.reset_context_exists_cache()
    now = 100.0
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(module, "_CONTEXT_EXISTS_CACHE_MAX", 2)
    try:
        await module.note_context_exists("expired")
        now += module._CONTEXT_EXISTS_CACHE_TTL_SEC + 1
        await module.note_context_exists("a")
        assert "expired" not in module._exists_cache
        await module.note_context_exists("b")
        await module.note_context_exists("c")
        assert list(module._exists_cache) == ["b", "c"]
        await module.invalidate_context_exists_cache(["b", "c", "missing"])
        assert not module._exists_generation
    finally:
        await module.reset_context_exists_cache()


async def test_context_invalidation_retries_inflight_lookup(monkeypatch):
    from packages.repeater import context_exists_cache as module

    await module.reset_context_exists_cache()
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def fetch(_):
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            await release.wait()
            return False
        return True

    monkeypatch.setattr(module, "_fetch_exists_db", fetch)
    pending = asyncio.create_task(module.context_exists_for_learn("key"))
    try:
        await asyncio.wait_for(entered.wait(), timeout=1)
        await module.invalidate_context_exists_cache("key")
        assert await asyncio.wait_for(module.context_exists_for_learn("key"), timeout=1) is True
        release.set()
        assert await pending is True
        assert calls == 2
        assert not module._exists_generation
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)
        await module.reset_context_exists_cache()


def test_group_activity_keeps_most_recent_writes_and_prunes_expired(monkeypatch):
    from pallas.core.shared.utils import group_temp_context as module

    monkeypatch.setattr(module, "_MAX_RECENT_USER_GROUP", 2)
    module.clear_group_temp_context_for_tests()
    try:
        module.record_user_group_activity("bot", "old", 1, now=100)
        now = 101 + module.DEFAULT_INFER_TTL_SEC
        module.record_user_group_activity("bot", "a", 2, now=now)
        assert ("bot", "old") not in module._recent_user_group
        module.record_user_group_activity("bot", "b", 3, now=now)
        module.record_user_group_activity("bot", "a", 4, now=now)
        module.record_user_group_activity("bot", "c", 5, now=now)
        assert module.resolve_inferred_group_id("bot", "a", now=now) == 4
        assert module.resolve_inferred_group_id("bot", "b", now=now) is None
        assert len(module._recent_user_group) == 2
    finally:
        module.clear_group_temp_context_for_tests()


async def test_member_cache_prunes_expired_and_evicts_least_recent_hit(monkeypatch):
    from pallas.product.llm.tools import social

    now = 100.0
    monkeypatch.setattr(social, "time", SimpleNamespace(time=lambda: now))
    monkeypatch.setattr(social, "_member_cache", OrderedDict())
    monkeypatch.setattr(social, "_MEMBER_CACHE_MAX_GROUPS", 2)
    bot = SimpleNamespace(get_group_member_list=AsyncMock(return_value=[{"user_id": 7}]))
    await social.cached_group_member_rows(bot, 1, 1)
    now += social._MEMBER_CACHE_TTL_SEC + 1
    await social.cached_group_member_rows(bot, 1, 2)
    assert (1, 1) not in social._member_cache
    await social.cached_group_member_rows(bot, 1, 3)
    await social.cached_group_member_rows(bot, 1, 2)
    await social.cached_group_member_rows(bot, 1, 4)
    assert list(social._member_cache) == [(1, 2), (1, 4)]
    assert bot.get_group_member_list.await_count == 4


async def test_tool_idempotency_retains_recent_results(monkeypatch):
    from pallas.product.llm.tools import registry

    handler = AsyncMock(return_value={"ok": True})
    spec = registry.LlmToolSpec(
        name="test.echo",
        description="test",
        parameters={},
        domains=frozenset(),
        handler=handler,
        idempotency_key="request_id",
    )
    monkeypatch.setattr(registry, "_REGISTRY", [spec])
    monkeypatch.setattr(registry, "ensure_tools_loaded", lambda: None)
    monkeypatch.setattr(registry, "tool_spec_is_eligible", lambda _: True)
    monkeypatch.setattr(registry, "_IDEMPOTENT_RESULTS", OrderedDict())
    monkeypatch.setattr(registry, "_IDEMPOTENT_RESULTS_MAX", 2)
    for key in ("a", "b", "a", "c", "a"):
        await registry.execute_tool_async(spec.name, {"request_id": key})
    assert [key[-1] for key in registry._IDEMPOTENT_RESULTS] == ["c", "a"]
    assert handler.await_count == 3


async def test_console_read_cache_retains_stale_and_bounds_all_writes(monkeypatch, webui_modules):
    from packages.pb_webui import console_read_cache as module

    now = 100.0
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(module, "_READ_CACHE", OrderedDict())
    monkeypatch.setattr(module, "_READ_CACHE_MAX_ENTRIES", 2)
    none_loader = AsyncMock(return_value=None)
    stale_loader = AsyncMock(side_effect=["stale", RuntimeError("failed"), "refreshed"])

    await module.cached_read(key="none", loader=none_loader, ttl_sec=1, stale_sec=1)
    await module.cached_read(key="stale", loader=stale_loader, ttl_sec=1, stale_sec=60)
    now += 6.0
    assert await module.cached_read(key="stale", loader=stale_loader, ttl_sec=1, stale_sec=60) == "stale"
    await module.cached_read(key="new", loader=none_loader)
    assert list(module._READ_CACHE) == ["stale", "new"]

    assert await module.cached_read(key="stale", loader=stale_loader, swr=True, stale_sec=60) == "stale"
    await module._READ_INFLIGHT["stale"]
    await module.cached_read(key="latest", loader=none_loader)
    assert list(module._READ_CACHE) == ["stale", "latest"]
    assert module.peek_read_cache("stale", max_age_sec=60) == ("refreshed", False)

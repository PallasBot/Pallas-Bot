from __future__ import annotations

import time
from types import SimpleNamespace

import pytest


def test_context_answer_group_time_index_is_declared_and_registered() -> None:
    from pallas.core.foundation.db.repository_pg.lifecycle import PG_SCHEMA_ENSURE_STEPS
    from pallas.core.foundation.db.repository_pg.schema import ContextAnswerRow

    indexes = {item.name for item in ContextAnswerRow.__table_args__ if hasattr(item, "name")}
    assert "ix_context_answer_group_time" in indexes
    assert "ddl.context_answer_group_time_index" in {step_id for step_id, _ in PG_SCHEMA_ENSURE_STEPS}


@pytest.mark.asyncio
async def test_config_cache_prunes_expired_entries_after_lru_reordering() -> None:
    from pallas.core.foundation.db.repository_pg.config_repo import _ConfigCache

    cache = _ConfigCache(ttl=15, capacity=10)
    now = time.time()
    cache._store["expired"] = (SimpleNamespace(), now - 1)
    cache._store["live"] = (SimpleNamespace(), now + 100)
    cache._store.move_to_end("expired")
    cache._last_prune_at = 0

    await cache.put("new", SimpleNamespace())

    assert "expired" not in cache._store
    assert "live" in cache._store


def test_reply_snapshot_prune_does_not_depend_on_lru_order() -> None:
    from pallas.core.foundation.db.repository_pg import lifecycle

    lifecycle._reply_query_snapshot_cache.clear()
    lifecycle._reply_query_snapshot_cache.update({
        "live": (time.monotonic() + 100, object()),
        "expired": (time.monotonic() - 1, object()),
    })
    lifecycle._reply_query_snapshot_cache.move_to_end("expired")
    lifecycle._reply_snapshot_last_prune_at = 0

    lifecycle._prune_reply_query_snapshot_cache(time.monotonic() + 10)

    assert "expired" not in lifecycle._reply_query_snapshot_cache
    assert "live" in lifecycle._reply_query_snapshot_cache


@pytest.mark.asyncio
async def test_group_profiler_passes_answer_limit() -> None:
    from pallas.product.persona.group_profiler import build_group_style_profile_from_recent_repos

    calls = []

    class MessageRepo:
        async def find_recent_distinct_in_group(self, *_args, **_kwargs):
            return []

    class ContextRepo:
        async def list_answers_for_group_since(self, *args, **kwargs):
            calls.append((args, kwargs))
            return []

    await build_group_style_profile_from_recent_repos(
        group_id=7,
        message_repo=MessageRepo(),
        context_repo=ContextRepo(),
        now_ts=1000,
    )

    assert calls
    assert calls[0][1]["limit"] == 2000

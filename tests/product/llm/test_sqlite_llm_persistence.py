from __future__ import annotations

import pytest

from pallas.core.foundation.db.sqlite_storage import dispose_sqlite_storage, init_sqlite_storage
from pallas.product.llm.config import LlmConfig


@pytest.fixture
def sqlite_llm_database(tmp_path, monkeypatch):
    from pallas.core.foundation.db import runtime
    from pallas.product.llm.session_backend import clear_session_backend_cache

    monkeypatch.setattr(runtime, "require_supported_db_backend", lambda _backend=None: "sqlite")
    clear_session_backend_cache()
    yield tmp_path / "llm.sqlite3"
    clear_session_backend_cache()


def enable_llm_sqlite_for_test(monkeypatch, cfg: LlmConfig) -> None:
    from pallas.product.llm import session_store
    from pallas.product.llm.memory import relationship_store, store

    monkeypatch.setattr(session_store, "get_llm_config", lambda: cfg)
    monkeypatch.setattr(store, "get_llm_config", lambda: cfg)
    monkeypatch.setattr(relationship_store, "get_llm_config", lambda: cfg)


@pytest.mark.asyncio
async def test_sqlite_llm_sessions_survive_restart_and_compact_exact_source_ids(
    sqlite_llm_database,
    monkeypatch,
) -> None:
    from pallas.product.llm.session_backend import session_store_backend_ready
    from pallas.product.llm.session_models import SESSION_SUMMARY_PREFIX
    from pallas.product.llm.session_store import (
        append_llm_message,
        compact_user_llm_history_with_summary,
        list_group_ambient_messages,
        list_llm_history_sessions,
        list_user_llm_messages,
        read_user_llm_compaction_snapshot,
    )

    cfg = LlmConfig(
        llm_session_enabled=True,
        llm_session_user_ttl_sec=0,
        llm_session_user_window=8,
        llm_session_group_window=8,
        llm_session_group_ambient_enabled=True,
    )
    enable_llm_sqlite_for_test(monkeypatch, cfg)
    await init_sqlite_storage(sqlite_llm_database)
    try:
        assert session_store_backend_ready() is True
        assert await append_llm_message(10, 20, 30, "user", "first turn")
        assert await append_llm_message(10, 20, 30, "assistant", "first reply")
        assert await append_llm_message(10, 20, 40, "user", "ambient turn")
        snapshot = await read_user_llm_compaction_snapshot(10, 20, 30, limit=8, cfg=cfg)
        assert snapshot is not None
        assert len(snapshot) == 2

        compacted = await compact_user_llm_history_with_summary(
            10,
            20,
            30,
            "summary of two turns",
            keep_messages=2,
            source_message_ids=[turn.message_id for turn in snapshot],
            summary_created_at=100,
            cfg=cfg,
        )
        assert compacted is True

        await dispose_sqlite_storage()
        await init_sqlite_storage(sqlite_llm_database)

        user_turns = await list_user_llm_messages(10, 20, 30, cfg=cfg)
        assert len(user_turns) == 1
        assert user_turns[0].content.startswith(SESSION_SUMMARY_PREFIX)
        assert "summary of two turns" in user_turns[0].content
        assert [turn.content for turn in await list_group_ambient_messages(10, 20, cfg=cfg)] == [
            user_turns[0].content,
            "ambient turn",
        ]
        sessions = await list_llm_history_sessions(bot_id=10, group_id=20, user_id=30)
        assert len(sessions) == 1
        assert sessions[0].last_content == user_turns[0].content
    finally:
        await dispose_sqlite_storage()


@pytest.mark.asyncio
async def test_sqlite_old_session_summary_cannot_delete_messages_after_clear_and_rebuild(
    sqlite_llm_database,
    monkeypatch,
) -> None:
    from pallas.product.llm.session_store import (
        append_llm_message,
        clear_user_llm_messages,
        compact_user_llm_history_with_summary,
        list_user_llm_messages,
        read_user_llm_compaction_snapshot,
    )

    cfg = LlmConfig(llm_session_enabled=True, llm_session_user_ttl_sec=0)
    enable_llm_sqlite_for_test(monkeypatch, cfg)
    await init_sqlite_storage(sqlite_llm_database)
    try:
        for role, content in (
            ("user", "old question"),
            ("assistant", "old answer"),
            ("user", "old follow-up"),
        ):
            assert await append_llm_message(10, 20, 30, role, content)
        old_snapshot = await read_user_llm_compaction_snapshot(10, 20, 30, limit=8, cfg=cfg)
        assert old_snapshot is not None
        old_message_ids = [turn.message_id for turn in old_snapshot]

        assert await clear_user_llm_messages(10, 20, 30) == 3
        new_messages = [
            ("user", "new question"),
            ("assistant", "new answer"),
            ("user", "new follow-up"),
        ]
        for role, content in new_messages:
            assert await append_llm_message(10, 20, 30, role, content)

        compacted = await compact_user_llm_history_with_summary(
            10,
            20,
            30,
            "stale summary",
            keep_messages=2,
            source_message_ids=old_message_ids,
            summary_created_at=100,
            cfg=cfg,
        )

        assert compacted is False
        assert [turn.content for turn in await list_user_llm_messages(10, 20, 30, cfg=cfg)] == [
            content for _, content in new_messages
        ]
    finally:
        await dispose_sqlite_storage()


@pytest.mark.asyncio
async def test_sqlite_llm_memory_and_relationship_profiles_survive_restart(
    sqlite_llm_database,
    monkeypatch,
) -> None:
    from pallas.product.llm.memory.ops import build_memory_stats, clear_memory_entries
    from pallas.product.llm.memory.relationship_store import (
        is_relationship_store_available,
        list_relationship_notes,
        retrieve_relationship_profile,
        save_relationship_note,
        set_affinity,
        update_rage_state,
    )
    from pallas.product.llm.memory.store import (
        is_llm_memory_store_available,
        list_memory_entries,
        retrieve_memory_hits,
        save_memory_entry,
    )
    from pallas.product.llm.rage import RageState

    cfg = LlmConfig(
        llm_memory_rag_enabled=True,
        llm_vector_retrieve="keyword",
        llm_memory_rag_top_k=3,
        llm_memory_max_per_group=20,
        llm_relationship_notes_enabled=True,
        llm_relationship_half_life_days=0,
        llm_relationship_min_weight=0.01,
    )
    enable_llm_sqlite_for_test(monkeypatch, cfg)
    await init_sqlite_storage(sqlite_llm_database)
    try:
        assert is_llm_memory_store_available() is True
        assert is_relationship_store_available() is True
        assert await save_memory_entry(
            10,
            20,
            "本群周五固定开黑",
            source="teach",
            importance=0.95,
            confidence=0.85,
            cfg=cfg,
        )
        assert await save_relationship_note(10, 20, 30, "是老熟人", source="teach", cfg=cfg)
        assert await set_affinity(10, 20, 30, 0.6, cfg=cfg)
        assert await update_rage_state(
            10,
            20,
            30,
            RageState(rage=42, last_attack_at=1234, last_attack_message_id=5678),
        )

        await dispose_sqlite_storage()
        await init_sqlite_storage(sqlite_llm_database)

        entries = await list_memory_entries(10, 20, query="开黑")
        assert len(entries) == 1
        entry_id = int(entries[0]["id"])
        assert entries[0]["importance"] == 0.95
        assert entries[0]["confidence"] == 0.85
        assert any("开黑" in item["content"] for item in await retrieve_memory_hits(10, 20, "周五开黑", cfg=cfg))
        assert (await build_memory_stats(bot_id=10, group_id=20))["entry_count"] == 1

        profile = await retrieve_relationship_profile(10, 20, 30, cfg=cfg)
        assert profile is not None
        assert profile.content == "是老熟人"
        assert profile.affinity == 0.6
        assert profile.rage.rage == 42
        notes = await list_relationship_notes(10, 20, cfg=cfg)
        assert len(notes) == 1
        assert await clear_memory_entries(bot_id=10, group_id=20) == {
            "deleted": 1,
            "dry_run": False,
            "bot_id": 10,
            "group_id": 20,
        }
        assert await list_memory_entries(10, 20, query="开黑") == []
        assert entry_id > 0
    finally:
        await dispose_sqlite_storage()


@pytest.mark.asyncio
async def test_sqlite_llm_memory_graph_persists_entities_edges_and_categories(
    sqlite_llm_database,
    monkeypatch,
) -> None:
    from pallas.product.llm.memory.graph.store import (
        get_hier_status,
        list_categories,
        list_edges,
        list_entities,
        purge_category,
        restore_edge,
        set_hier_status,
        soft_delete_edge,
        upsert_category,
        upsert_edge,
        upsert_entity,
    )

    cfg = LlmConfig(llm_session_enabled=True)
    enable_llm_sqlite_for_test(monkeypatch, cfg)
    await init_sqlite_storage(sqlite_llm_database)
    try:
        source = await upsert_entity(bot_id=10, group_id=20, name="牛牛", kind="bot")
        target = await upsert_entity(bot_id=10, group_id=20, name="用户30", kind="person", user_id=30)
        assert source is not None
        assert target is not None
        edge = await upsert_edge(
            bot_id=10,
            group_id=20,
            fact="用户30认识牛牛",
            source_entity_id=source["entity_id"],
            target_entity_id=target["entity_id"],
            relation_type="relationship",
        )
        category = await upsert_category(
            bot_id=10,
            group_id=20,
            name="群成员",
            layer=1,
            member_entity_ids=[str(target["entity_id"])],
        )
        status = await set_hier_status(bot_id=10, group_id=20, max_layer=1, entity_count_at_rebuild=2)
        assert edge is not None
        assert category is not None
        assert status is not None

        await dispose_sqlite_storage()
        await init_sqlite_storage(sqlite_llm_database)

        assert len(await list_entities(bot_id=10, group_id=20)) == 2
        assert len(await list_edges(bot_id=10, group_id=20)) == 1
        assert len(await list_categories(bot_id=10, group_id=20)) == 1
        assert (await get_hier_status(bot_id=10, group_id=20))["max_layer"] == 1
        assert await soft_delete_edge(edge["edge_id"])
        assert await list_edges(bot_id=10, group_id=20) == []
        assert await restore_edge(edge["edge_id"])
        assert len(await list_edges(bot_id=10, group_id=20)) == 1
        assert await purge_category(category["category_id"])
        assert await list_categories(bot_id=10, group_id=20) == []
    finally:
        await dispose_sqlite_storage()

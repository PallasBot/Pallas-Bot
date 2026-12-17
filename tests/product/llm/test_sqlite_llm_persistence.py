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


@pytest.mark.asyncio
async def test_sqlite_memory_entry_preserves_full_sources_and_section_mapping(sqlite_llm_database, monkeypatch) -> None:
    from pallas.product.llm.memory.inject import memory_source_section
    from pallas.product.llm.memory.store import (
        list_memory_entries,
        retrieve_memory_hits,
        save_memory_entry,
    )

    cfg = LlmConfig(
        llm_session_enabled=True,
        llm_memory_rag_enabled=True,
        llm_vector_retrieve="keyword",
        llm_memory_rag_min_score=0,
    )
    enable_llm_sqlite_for_test(monkeypatch, cfg)
    await init_sqlite_storage(sqlite_llm_database)
    try:
        assert await save_memory_entry(10, 20, "群主说周五晚上开黑", source="teach", cfg=cfg)
        assert await save_memory_entry(
            10,
            20,
            "【鸣潮】声骸可镶嵌（关键词：声骸,镶嵌）",
            source="auto_ip_knowledge",
            cfg=cfg,
        )
        assert await save_memory_entry(
            10,
            20,
            "群友约定周五晚上八点开黑",
            source="auto_episode_summary",
            cfg=cfg,
        )

        entries = await list_memory_entries(10, 20, limit=50)
        sources = {item["source"] for item in entries}
        assert {"teach", "auto_ip_knowledge", "auto_episode_summary"} <= sources
        assert not {"auto_ip_knowledg", "auto_episode_sum", "episode_note"} & sources

        hits = await retrieve_memory_hits(10, 20, "声骸", cfg=cfg)
        assert any(item["source"] == "auto_ip_knowledge" for item in hits)
        for source in sources:
            assert memory_source_section(source) in {
                "【用户明确教导】",
                "【已确认群事件】",
                "【相关 IP 知识】",
                "【相关群内记忆】",
            }
    finally:
        await dispose_sqlite_storage()


@pytest.mark.asyncio
async def test_sqlite_memory_graph_retrieval_conflict_and_shared_scope(
    sqlite_llm_database,
    monkeypatch,
    tmp_path,
) -> None:
    from unittest.mock import AsyncMock

    from pallas.product.llm.memory.graph.service import retrieve_memory_graph_hits
    from pallas.product.llm.memory.graph.store import list_edges, upsert_edge, upsert_entity
    from pallas.product.llm.memory.inject import enrich_system_with_memory_context
    from pallas.product.sharing_groups import clear_sharing_groups_cache, create_sharing_group

    monkeypatch.setenv("PALLAS_SHARING_GROUPS_PATH", str(tmp_path / "sharing_groups.json"))
    clear_sharing_groups_cache()
    try:
        cfg = LlmConfig(
            llm_session_enabled=True,
            llm_memory_rag_enabled=True,
            llm_memory_rag_min_score=0,
            llm_memory_graph_retrieve_enabled=True,
        )
        enable_llm_sqlite_for_test(monkeypatch, cfg)
        await init_sqlite_storage(sqlite_llm_database)
        try:
            xiaoming = await upsert_entity(bot_id=10, group_id=20, name="小明", kind="person")
            basketball = await upsert_entity(bot_id=10, group_id=20, name="篮球", kind="concept")
            assert xiaoming is not None
            assert basketball is not None
            old_edge = await upsert_edge(
                bot_id=10,
                group_id=20,
                fact="小明喜欢打篮球",
                source_entity_id=xiaoming["entity_id"],
                target_entity_id=basketball["entity_id"],
                relation_type="hobby",
            )
            new_edge = await upsert_edge(
                bot_id=10,
                group_id=20,
                fact="小明喜欢踢足球",
                source_entity_id=xiaoming["entity_id"],
                target_entity_id=basketball["entity_id"],
                relation_type="hobby",
                replace_conflicting=True,
            )
            assert old_edge is not None
            assert new_edge is not None
            active = await list_edges(bot_id=10, group_id=20, limit=20)
            assert [edge["fact"] for edge in active] == ["小明喜欢踢足球"]
            assert len(await list_edges(bot_id=10, group_id=20, include_invalid=True, limit=20)) == 2

            hits = await retrieve_memory_graph_hits(bot_id=10, group_id=20, query_text="小明 足球", limit=3)
            assert hits
            assert hits[0]["source"] == "memory_graph"
            assert "小明喜欢踢足球" in hits[0]["content"]
            assert "小明喜欢打篮球" not in "\\n".join(hit["content"] for hit in hits)

            create_sharing_group(name="小组", member_group_ids=[20, 21], capabilities={"memory": True})
            xiaohong = await upsert_entity(bot_id=10, group_id=21, name="小红", kind="person")
            cat = await upsert_entity(bot_id=10, group_id=21, name="猫", kind="concept")
            assert xiaohong is not None
            assert cat is not None
            await upsert_edge(
                bot_id=10,
                group_id=21,
                fact="小红喜欢画猫",
                source_entity_id=xiaohong["entity_id"],
                target_entity_id=cat["entity_id"],
                relation_type="hobby",
            )
            shared_hits = await retrieve_memory_graph_hits(bot_id=10, group_id=20, query_text="小红 画猫", limit=3)
            assert any("小红喜欢画猫" in hit["content"] for hit in shared_hits)

            monkeypatch.setattr("pallas.product.llm.memory.inject.can_read_persistent_memory", lambda _cfg=None: True)
            monkeypatch.setattr(
                "pallas.product.llm.memory.inject.retrieve_memory_hits",
                AsyncMock(return_value=[]),
            )
            monkeypatch.setattr(
                "pallas.product.llm.memory.inject.list_group_ambient_messages",
                AsyncMock(return_value=[]),
            )
            result = await enrich_system_with_memory_context(
                "",
                bot_id=10,
                group_id=20,
                query_text="小明踢足球",
                cfg=cfg,
            )
            assert "【相关记忆图谱】" in result.system_prompt
            assert "小明喜欢踢足球" in result.system_prompt
            assert "memory_graph" in result.trace["sources"]
        finally:
            await dispose_sqlite_storage()
    finally:
        clear_sharing_groups_cache()


@pytest.mark.asyncio
async def test_sqlite_memory_retrieve_merges_sharing_group_entries(
    sqlite_llm_database,
    monkeypatch,
    tmp_path,
) -> None:
    from pallas.product.llm.memory.store import retrieve_memory_hits, save_memory_entry
    from pallas.product.sharing_groups import clear_sharing_groups_cache, create_sharing_group

    monkeypatch.setenv("PALLAS_SHARING_GROUPS_PATH", str(tmp_path / "sharing_groups.json"))
    clear_sharing_groups_cache()
    try:
        cfg = LlmConfig(
            llm_session_enabled=True,
            llm_memory_rag_enabled=True,
            llm_vector_retrieve="keyword",
            llm_memory_rag_min_score=0,
        )
        enable_llm_sqlite_for_test(monkeypatch, cfg)
        await init_sqlite_storage(sqlite_llm_database)
        try:
            assert await save_memory_entry(10, 21, "群友约好周六一起打球", source="teach", cfg=cfg)
            assert await retrieve_memory_hits(10, 20, "周六一起打球", cfg=cfg) == []

            create_sharing_group(name="小组", member_group_ids=[20, 21], capabilities={"memory": True})
            hits = await retrieve_memory_hits(10, 20, "周六一起打球", cfg=cfg)
            assert [item["content"] for item in hits] == ["群友约好周六一起打球"]
            assert int(hits[0]["group_id"]) == 21
        finally:
            await dispose_sqlite_storage()
    finally:
        clear_sharing_groups_cache()


@pytest.mark.asyncio
async def test_sqlite_memory_forget_and_correct_invalidate_derived_graph_edges(
    sqlite_llm_database,
    monkeypatch,
    tmp_path,
) -> None:
    from pallas.product.llm.memory.graph.store import list_edges, upsert_edge, upsert_entity
    from pallas.product.llm.memory.ops import (
        apply_memory_lifecycle,
        correct_memory_entry,
        forget_memory_entry,
        preview_memory_forget,
    )
    from pallas.product.llm.memory.store import (
        find_memory_entry_id,
        get_memory_entry,
        save_memory_entry,
    )

    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    cfg = LlmConfig(
        llm_session_enabled=True,
        llm_memory_rag_enabled=True,
        llm_vector_retrieve="keyword",
    )
    enable_llm_sqlite_for_test(monkeypatch, cfg)
    await init_sqlite_storage(sqlite_llm_database)
    try:
        assert await save_memory_entry(10, 20, "群友约好周五晚上开黑", source="teach", cfg=cfg)
        entry_id = await find_memory_entry_id(10, 20, "群友约好周五晚上开黑")
        assert entry_id is not None
        entry = await get_memory_entry(entry_id, bot_id=10)
        assert entry is not None
        apply_memory_lifecycle(entry_id, action="reinforce")

        person = await upsert_entity(bot_id=10, group_id=20, name="小明", kind="person")
        event = await upsert_entity(bot_id=10, group_id=20, name="开黑", kind="event")
        assert person is not None
        assert event is not None
        await upsert_edge(
            bot_id=10,
            group_id=20,
            fact="小明参加周五开黑",
            source_entity_id=person["entity_id"],
            target_entity_id=event["entity_id"],
            episode_ids=[str(entry_id)],
            source="extract",
        )

        preview = await preview_memory_forget(entry_id, bot_id=10)
        assert preview is not None
        assert preview["preview_only"] is True
        assert preview["graph"]["matched"] == 1
        assert preview["graph"]["invalidated"] == 1
        assert len(await list_edges(bot_id=10, group_id=20)) == 1
        assert await get_memory_entry(entry_id, bot_id=10) is not None

        forgotten = await forget_memory_entry(entry_id, bot_id=10)
        assert forgotten is not None
        assert forgotten["deleted"] is True
        assert forgotten["graph"]["invalidated"] == 1
        assert await get_memory_entry(entry_id, bot_id=10) is None
        assert await list_edges(bot_id=10, group_id=20) == []

        assert await save_memory_entry(10, 20, "群友约好周六一起打球", source="teach", cfg=cfg)
        second_id = await find_memory_entry_id(10, 20, "群友约好周六一起打球")
        assert second_id is not None
        await upsert_edge(
            bot_id=10,
            group_id=20,
            fact="小明周六打球",
            source_entity_id=person["entity_id"],
            target_entity_id=event["entity_id"],
            episode_ids=[str(second_id)],
            source="extract",
        )
        corrected_preview = await correct_memory_entry(
            second_id,
            "群友约好周日一起打球",
            bot_id=10,
            dry_run=True,
        )
        assert corrected_preview is not None
        assert corrected_preview["preview_only"] is True
        assert corrected_preview["graph"]["invalidated"] == 1

        corrected = await correct_memory_entry(second_id, "群友约好周日一起打球", bot_id=10)
        assert corrected is not None
        assert corrected["entry"]["content"] == "群友约好周日一起打球"
        assert corrected["graph"]["invalidated"] == 1
        stored = await get_memory_entry(second_id, bot_id=10)
        assert stored is not None
        assert stored["content"] == "群友约好周日一起打球"
        assert await list_edges(bot_id=10, group_id=20) == []
    finally:
        await dispose_sqlite_storage()


@pytest.mark.asyncio
async def test_sqlite_graph_episode_detach_keeps_multi_source_edges_active(
    sqlite_llm_database,
    monkeypatch,
) -> None:
    from pallas.product.llm.memory.graph.store import episode_linked_edges, list_edges, upsert_edge, upsert_entity

    cfg = LlmConfig(llm_session_enabled=True)
    enable_llm_sqlite_for_test(monkeypatch, cfg)
    await init_sqlite_storage(sqlite_llm_database)
    try:
        source = await upsert_entity(bot_id=10, group_id=20, name="小明", kind="person")
        target = await upsert_entity(bot_id=10, group_id=20, name="猫", kind="concept")
        assert source is not None
        assert target is not None
        await upsert_edge(
            bot_id=10,
            group_id=20,
            fact="小明喜欢猫",
            source_entity_id=source["entity_id"],
            target_entity_id=target["entity_id"],
            episode_ids=["ep-1", "ep-2"],
            source="extract",
        )
        preview = await episode_linked_edges(bot_id=10, group_id=20, episode_id="ep-1", apply=False)
        assert preview["matched"] == 1
        assert preview["detached"] == 1
        assert preview["invalidated"] == 0
        assert len(await list_edges(bot_id=10, group_id=20)) == 1

        applied = await episode_linked_edges(bot_id=10, group_id=20, episode_id="ep-1", apply=True)
        assert applied["detached"] == 1
        active = await list_edges(bot_id=10, group_id=20)
        assert len(active) == 1
        assert active[0]["episode_ids"] == ["ep-2"]

        final = await episode_linked_edges(bot_id=10, group_id=20, episode_id="ep-2", apply=True)
        assert final["invalidated"] == 1
        assert await list_edges(bot_id=10, group_id=20) == []
    finally:
        await dispose_sqlite_storage()


@pytest.mark.asyncio
async def test_sqlite_memory_retrieval_covers_entries_beyond_latest_50(
    sqlite_llm_database,
    monkeypatch,
) -> None:
    from pallas.product.llm.memory.store import retrieve_memory_hits, save_memory_entry

    cfg = LlmConfig(
        llm_memory_rag_enabled=True,
        llm_vector_retrieve="keyword",
        llm_memory_rag_top_k=3,
        llm_memory_rag_min_score=0,
        llm_memory_max_per_group=200,
    )
    enable_llm_sqlite_for_test(monkeypatch, cfg)
    await init_sqlite_storage(sqlite_llm_database)
    try:
        assert await save_memory_entry(10, 20, "很久以前约定周末去爬山", source="teach", cfg=cfg)
        for index in range(55):
            assert await save_memory_entry(10, 20, f"普通群聊记录{index}", source="auto_episode", cfg=cfg)
        hits = await retrieve_memory_hits(10, 20, "周末去爬山", cfg=cfg)
        assert any("爬山" in item["content"] for item in hits)
        from pallas.product.llm.memory.store import list_memory_entries

        assert len(await list_memory_entries(10, 20, query="爬山", limit=10)) == 1
        assert await list_memory_entries(10, 20, query="%_") == []
        assert await list_memory_entries(10, 21, query="爬山") == []
        assert await list_memory_entries(10, 20, query="爬山", limit=10, offset=1) == []
    finally:
        await dispose_sqlite_storage()


@pytest.mark.asyncio
async def test_sqlite_memory_embedding_backfill_writes_resolved_model(
    sqlite_llm_database,
    monkeypatch,
) -> None:
    from sqlalchemy import select

    from pallas.core.foundation.db.repository_pg import LlmMemoryEntryRow
    from pallas.product.llm.memory import embedding_backfill
    from pallas.product.llm.memory.store import save_memory_entry
    from pallas.product.llm.sql_session import get_llm_sql_session

    cfg = LlmConfig(
        llm_memory_rag_enabled=True,
        llm_vector_retrieve="keyword",
        llm_memory_rag_min_score=0,
        llm_memory_max_per_group=50,
    )
    enable_llm_sqlite_for_test(monkeypatch, cfg)
    await init_sqlite_storage(sqlite_llm_database)
    try:
        assert await save_memory_entry(10, 20, "群友约好周五开黑", source="teach", cfg=cfg)
        assert await save_memory_entry(10, 20, "周末一起去吃火锅", source="teach", cfg=cfg)
        assert await save_memory_entry(10, 30, "隔壁群原本的记录", source="teach", cfg=cfg)
        assert await save_memory_entry(11, 20, "另一只牛牛的记录", source="teach", cfg=cfg)
        monkeypatch.setattr(embedding_backfill, "vector_retrieve_mode", lambda *_a, **_k: "hybrid")
        monkeypatch.setattr(
            embedding_backfill,
            "resolved_embedding_model_name",
            lambda *_a, **_k: "BAAI/bge-small-zh-v1.5",
        )
        monkeypatch.setattr(
            embedding_backfill,
            "fetch_embeddings_sync",
            lambda texts, **_kwargs: [[0.25, 0.75] for _ in texts],
        )
        result = await embedding_backfill.backfill_memory_embeddings(bot_id=10, group_id=20, cfg=cfg)
        assert result["available"] is True
        assert result["model"] == "BAAI/bge-small-zh-v1.5"
        assert result["updated"] == 2
        assert result["remaining"] == 0
        async with get_llm_sql_session(read_only=True) as session:
            rows = (await session.execute(select(LlmMemoryEntryRow))).scalars().all()
            scoped = [row for row in rows if (row.bot_id, row.group_id) == (10, 20)]
            other = [row for row in rows if (row.bot_id, row.group_id) != (10, 20)]
            assert len(scoped) == len(other) == 2
            assert {row.embedding_model for row in scoped} == {"BAAI/bge-small-zh-v1.5"}
            assert all(row.embedding_json for row in scoped)
            assert all(not row.embedding_json and not row.embedding_model for row in other)
        again = await embedding_backfill.backfill_memory_embeddings(bot_id=10, group_id=20, cfg=cfg)
        assert again["updated"] == 0
        assert again["remaining"] == 0
    finally:
        await dispose_sqlite_storage()


@pytest.mark.asyncio
@pytest.mark.parametrize("cache_path", ["backfill", "recall"])
async def test_sqlite_memory_embedding_cache_skips_edited_text(sqlite_llm_database, monkeypatch, cache_path):
    import asyncio

    from sqlalchemy import select

    from pallas.core.foundation.db.repository_pg import LlmMemoryEntryRow
    from pallas.product.llm.knowledge import embedding_client
    from pallas.product.llm.memory import embedding_backfill
    from pallas.product.llm.memory import retrieve as memory_retrieve
    from pallas.product.llm.memory.store import retrieve_memory_hits, save_memory_entry, update_memory_entry_content
    from pallas.product.llm.sql_session import get_llm_sql_session

    cfg = LlmConfig(llm_memory_rag_enabled=True, llm_vector_retrieve="keyword", llm_memory_rag_min_score=0)
    enable_llm_sqlite_for_test(monkeypatch, cfg)
    await init_sqlite_storage(sqlite_llm_database)
    try:
        assert await save_memory_entry(10, 20, "群友约好周五开黑", source="teach", cfg=cfg)
        async with get_llm_sql_session(read_only=True) as session:
            row_id = (await session.execute(select(LlmMemoryEntryRow.id))).scalar_one()

        async def edit_text():
            assert await update_memory_entry_content(row_id, "群友约好周六打羽毛球", bot_id=10, cfg=cfg)

        def model_name(*_args, **_kwargs):
            return "test-model"

        if cache_path == "backfill":

            async def embed_during_edit(texts, **_kwargs):
                assert any("周五开黑" in text for text in texts)
                await edit_text()
                return [[0.25, 0.75] for _ in texts]

            monkeypatch.setattr(embedding_backfill, "vector_retrieve_mode", lambda *_a, **_k: "hybrid")
            monkeypatch.setattr(embedding_backfill, "resolved_embedding_model_name", model_name)
            monkeypatch.setattr(embedding_backfill, "_embed_texts", embed_during_edit)
            result = await embedding_backfill.backfill_memory_embeddings(bot_id=10, group_id=20, cfg=cfg)
            assert result["updated"] == 0
            assert result["remaining"] == 1
        else:
            loop = asyncio.get_running_loop()

            def embed_during_edit(texts, **_kwargs):
                assert any("周五开黑" in text for text in texts)
                asyncio.run_coroutine_threadsafe(edit_text(), loop).result(timeout=5)
                return [[0.25, 0.75] for _ in texts]

            monkeypatch.setattr(memory_retrieve, "vector_retrieve_mode", lambda *_a, **_k: "hybrid")
            monkeypatch.setattr(embedding_client, "resolved_embedding_model_name", model_name)
            monkeypatch.setattr(embedding_client, "fetch_embeddings_sync", embed_during_edit)
            await retrieve_memory_hits(10, 20, "开黑是哪一天", cfg=cfg)

        async with get_llm_sql_session(read_only=True) as session:
            row = await session.get(LlmMemoryEntryRow, row_id)
            assert row is not None
            assert row.content == "群友约好周六打羽毛球"
            assert row.embedding_model is None
            assert row.embedding_json is None
    finally:
        await dispose_sqlite_storage()


@pytest.mark.asyncio
async def test_sqlite_chat_context_recalls_corrected_group_memory_only(sqlite_llm_database, monkeypatch):
    from sqlalchemy import select

    from pallas.core.foundation.db.repository_pg import LlmMemoryEntryRow
    from pallas.product.llm.assembler.context import assemble_direct_chat_context
    from pallas.product.llm.memory.store import save_memory_entry, update_memory_entry_content
    from pallas.product.llm.session_store import append_llm_message
    from pallas.product.llm.sql_session import get_llm_sql_session

    cfg = LlmConfig(
        llm_chat_enabled=True,
        llm_session_enabled=True,
        llm_knowledge_sources_enabled=False,
        llm_relationship_notes_enabled=False,
        llm_memory_rag_enabled=True,
        llm_vector_retrieve="keyword",
        llm_memory_rag_min_score=0,
    )
    enable_llm_sqlite_for_test(monkeypatch, cfg)
    await init_sqlite_storage(sqlite_llm_database)
    try:
        assert await save_memory_entry(10, 20, "周末活动原定周五开黑", source="teach", cfg=cfg)
        assert await append_llm_message(10, 20, 30, "user", "换个话题，晚饭吃什么")
        assert await append_llm_message(10, 20, 30, "assistant", "吃面吧")
        assert await append_llm_message(10, 20, 30, "user", "好，晚点见")
        async with get_llm_sql_session(read_only=True) as session:
            row_id = (await session.execute(select(LlmMemoryEntryRow.id))).scalar_one()

        async def recall(group_id):
            return await assemble_direct_chat_context(
                bot_id=10,
                group_id=group_id,
                user_id=30,
                query_text="周末活动怎么安排来着？",
                cfg=cfg,
            )

        assert "周五开黑" in (await recall(20)).memory
        assert await update_memory_entry_content(row_id, "周末活动改成周六打羽毛球", bot_id=10, cfg=cfg)
        corrected = (await recall(20)).memory
        assert "周六打羽毛球" in corrected
        assert "周五开黑" not in corrected
        other_group = (await recall(21)).memory
        assert "周六打羽毛球" not in other_group
        assert "周五开黑" not in other_group
    finally:
        await dispose_sqlite_storage()


@pytest.mark.asyncio
async def test_sqlite_graph_entity_alias_dedup_and_merge_migrates_edges(
    sqlite_llm_database,
    monkeypatch,
) -> None:
    from pallas.product.llm.memory.graph.store import (
        list_categories,
        list_edges,
        list_entities,
        upsert_category,
        upsert_edge,
        upsert_entity,
    )

    cfg = LlmConfig(llm_session_enabled=True)
    enable_llm_sqlite_for_test(monkeypatch, cfg)
    await init_sqlite_storage(sqlite_llm_database)
    try:
        first = await upsert_entity(bot_id=10, group_id=20, name="阿米娅", kind="person")
        second = await upsert_entity(bot_id=10, group_id=20, name="amiya", kind="person")
        concept = await upsert_entity(bot_id=10, group_id=20, name="罗德岛", kind="concept")
        assert first is not None and second is not None and concept is not None
        assert first["entity_id"] != second["entity_id"]
        await upsert_edge(
            bot_id=10,
            group_id=20,
            fact="阿米娅在罗德岛",
            source_entity_id=first["entity_id"],
            target_entity_id=concept["entity_id"],
            relation_type="所在",
        )
        await upsert_edge(
            bot_id=10,
            group_id=20,
            fact="阿米娅在罗德岛",
            source_entity_id=second["entity_id"],
            target_entity_id=concept["entity_id"],
            relation_type="所在",
        )
        await upsert_category(
            bot_id=10,
            group_id=20,
            name="干员",
            layer=1,
            member_entity_ids=[str(first["entity_id"])],
        )

        merged = await upsert_entity(
            bot_id=10,
            group_id=20,
            name="Amiya",
            aliases=["阿米娅"],
            kind="person",
        )
        assert merged is not None
        active_entities = await list_entities(bot_id=10, group_id=20)
        assert len(active_entities) == 2
        assert len([item for item in active_entities if item["kind"] == "person"]) == 1
        person = next(item for item in active_entities if item["kind"] == "person")
        assert merged["entity_id"] == person["entity_id"]
        assert "amiya" in {str(person["name"]).casefold(), *(person.get("aliases") or [])}
        assert "阿米娅" in {str(person["name"]), *(person.get("aliases") or [])}

        active_edges = await list_edges(bot_id=10, group_id=20)
        assert len(active_edges) == 1
        assert active_edges[0]["mention_count"] == 2
        assert active_edges[0]["source_entity_id"] == str(person["entity_id"])
        categories = await list_categories(bot_id=10, group_id=20)
        assert categories[0]["member_entity_ids"] == [str(person["entity_id"])]

        again = await upsert_entity(bot_id=10, group_id=20, name="ＡＭＩＹＡ", kind="person")
        assert again is not None
        assert again["entity_id"] == person["entity_id"]

        from pallas.product.llm.memory.graph.store import delete_entity

        assert await delete_entity(int(concept["entity_id"]), bot_id=10) is True
        revived = await upsert_entity(bot_id=10, group_id=20, name="罗德岛", kind="concept")
        assert revived is not None
        assert revived["entity_id"] == concept["entity_id"]
        assert revived["deleted_at"] is None
    finally:
        await dispose_sqlite_storage()


@pytest.mark.asyncio
async def test_sqlite_graph_extraction_alias_confidence_and_conflict_supersede(
    sqlite_llm_database,
    monkeypatch,
) -> None:
    from pallas.product.llm.memory.graph.extract import _apply_extraction_payload
    from pallas.product.llm.memory.graph.store import list_edges, list_entities

    cfg = LlmConfig(llm_session_enabled=True)
    enable_llm_sqlite_for_test(monkeypatch, cfg)
    await init_sqlite_storage(sqlite_llm_database)
    try:
        entities_n, edges_n = await _apply_extraction_payload(
            bot_id=10,
            group_id=20,
            episode_id="ep-1",
            payload={
                "entities": [
                    {
                        "n": "阿米娅",
                        "s": "罗德岛干员",
                        "t": ["人"],
                        "a": ["amiya"],
                        "c": 0.9,
                    }
                ],
                "edges": [
                    {"src": "阿米娅", "tgt": "罗德岛", "f": "阿米娅在罗德岛", "r": "所在", "c": 0.9},
                    {"src": "阿米娅", "tgt": "罗德岛", "f": "低置信度关系", "r": "所在", "c": 0.1},
                ],
            },
        )
        assert entities_n == 2
        assert edges_n == 1
        assert len(await list_entities(bot_id=10, group_id=20)) == 2

        entities_n2, edges_n2 = await _apply_extraction_payload(
            bot_id=10,
            group_id=20,
            episode_id="ep-2",
            payload={
                "entities": [{"n": "Amiya", "t": ["人"], "c": 0.9}],
                "edges": [{"src": "Amiya", "tgt": "罗德岛", "f": "阿米娅离开罗德岛", "r": "所在", "c": 0.8}],
            },
        )
        assert entities_n2 == 2
        assert edges_n2 == 1
        active_entities = await list_entities(bot_id=10, group_id=20)
        assert len(active_entities) == 2
        active_edges = await list_edges(bot_id=10, group_id=20)
        assert [edge["fact"] for edge in active_edges] == ["阿米娅离开罗德岛"]
        assert active_edges[0]["weight"] == pytest.approx(0.8)
        assert active_edges[0]["episode_ids"] == ["ep-2"]
        all_edges = await list_edges(bot_id=10, group_id=20, include_invalid=True)
        assert len(all_edges) == 2
    finally:
        await dispose_sqlite_storage()


@pytest.mark.asyncio
async def test_sqlite_graph_expired_memory_edges_are_filtered_and_invalidated(
    sqlite_llm_database,
    monkeypatch,
) -> None:
    from pallas.product.llm.memory.graph.service import retrieve_memory_graph_hits
    from pallas.product.llm.memory.graph.store import list_edges, upsert_edge, upsert_entity
    from pallas.product.llm.memory.store import find_memory_entry_id, save_memory_entry

    cfg = LlmConfig(
        llm_session_enabled=True,
        llm_memory_rag_enabled=True,
        llm_vector_retrieve="keyword",
    )
    enable_llm_sqlite_for_test(monkeypatch, cfg)
    await init_sqlite_storage(sqlite_llm_database)
    try:
        assert await save_memory_entry(
            10,
            20,
            "群友约定周五晚上开黑",
            source="teach",
            expires_at=1,
            cfg=cfg,
        )
        entry_id = await find_memory_entry_id(10, 20, "群友约定周五晚上开黑")
        assert entry_id is not None
        person = await upsert_entity(bot_id=10, group_id=20, name="小明", kind="person")
        event = await upsert_entity(bot_id=10, group_id=20, name="开黑", kind="event")
        assert person is not None and event is not None
        await upsert_edge(
            bot_id=10,
            group_id=20,
            fact="小明参加周五开黑",
            source_entity_id=person["entity_id"],
            target_entity_id=event["entity_id"],
            relation_type="参与",
            episode_ids=[str(entry_id)],
            source="extract",
        )

        hits = await retrieve_memory_graph_hits(
            bot_id=10,
            group_id=20,
            query_text="小明 周五开黑",
            limit=3,
            cfg=cfg,
        )
        assert hits == []
        assert await list_edges(bot_id=10, group_id=20) == []
    finally:
        await dispose_sqlite_storage()


@pytest.mark.asyncio
async def test_sqlite_graph_person_fact_invalidation_helper(
    sqlite_llm_database,
    monkeypatch,
) -> None:
    from pallas.product.llm.memory.graph.service import invalidate_edges_for_fact
    from pallas.product.llm.memory.graph.store import list_edges, upsert_edge, upsert_entity

    cfg = LlmConfig(llm_session_enabled=True)
    enable_llm_sqlite_for_test(monkeypatch, cfg)
    await init_sqlite_storage(sqlite_llm_database)
    try:
        person = await upsert_entity(bot_id=10, group_id=20, name="小明", kind="person")
        hobby = await upsert_entity(bot_id=10, group_id=20, name="猫", kind="concept")
        assert person is not None and hobby is not None
        await upsert_edge(
            bot_id=10,
            group_id=20,
            fact="小明喜欢猫",
            source_entity_id=person["entity_id"],
            target_entity_id=hobby["entity_id"],
            relation_type="喜欢",
        )
        assert await invalidate_edges_for_fact(bot_id=10, group_id=20, content="小明喜欢猫") == 1
        assert await list_edges(bot_id=10, group_id=20) == []
    finally:
        await dispose_sqlite_storage()


@pytest.mark.asyncio
async def test_sqlite_graph_backfill_skips_linked_memories(
    sqlite_llm_database,
    monkeypatch,
) -> None:
    import json

    from pallas.product.llm.memory.graph import extract as graph_extract
    from pallas.product.llm.memory.graph.store import upsert_edge, upsert_entity
    from pallas.product.llm.memory.store import find_memory_entry_id, save_memory_entry

    cfg = LlmConfig(
        llm_session_enabled=True,
        llm_memory_rag_enabled=True,
        llm_vector_retrieve="keyword",
    )
    enable_llm_sqlite_for_test(monkeypatch, cfg)
    await init_sqlite_storage(sqlite_llm_database)
    try:
        contents = ["旧事一：周五开黑", "旧事二：周六打球", "旧事三：周日聚餐"]
        for content in contents:
            assert await save_memory_entry(10, 20, content, source="teach", cfg=cfg)
        linked_id = await find_memory_entry_id(10, 20, "旧事三：周日聚餐")
        assert linked_id is not None
        person = await upsert_entity(bot_id=10, group_id=20, name="小明", kind="person")
        event = await upsert_entity(bot_id=10, group_id=20, name="聚餐", kind="event")
        assert person is not None and event is not None
        await upsert_edge(
            bot_id=10,
            group_id=20,
            fact="小明参加周日聚餐",
            source_entity_id=person["entity_id"],
            target_entity_id=event["entity_id"],
            relation_type="参与",
            episode_ids=[str(linked_id)],
            source="extract",
        )

        captured: list[str] = []

        async def fake_batch(items, **_kwargs):
            captured.extend(items)
            return json.dumps([{"entities": [], "edges": []} for _ in items])

        monkeypatch.setattr(graph_extract, "_reserve_graph_extract_budget", lambda count=1: True)
        monkeypatch.setattr(graph_extract, "_call_extract_batch", fake_batch)
        result = await graph_extract.extract_from_episodes(bot_id=10, group_id=20, limit=10)
        assert result["linked_skipped"] == 1
        assert result["episodes"] == 2
        assert len(captured) == 2
        assert not any("旧事三" in item for item in captured)
    finally:
        await dispose_sqlite_storage()


@pytest.mark.asyncio
async def test_sqlite_affinity_write_settles_prior_decay(
    sqlite_llm_database,
    monkeypatch,
) -> None:
    import time

    from sqlalchemy import select

    from pallas.core.foundation.db.repository_pg import LlmRelationshipNoteRow
    from pallas.product.llm.memory.relationship_store import (
        retrieve_relationship_profile,
        upsert_relationship_profile,
    )
    from pallas.product.llm.sql_session import get_llm_sql_session

    cfg = LlmConfig(
        llm_relationship_notes_enabled=True,
        llm_relationship_half_life_days=0,
        llm_relationship_affinity_daily_decay_step=0.02,
    )
    enable_llm_sqlite_for_test(monkeypatch, cfg)
    await init_sqlite_storage(sqlite_llm_database)
    try:
        assert await upsert_relationship_profile(
            10,
            20,
            30,
            content="老熟人",
            source="teach",
            affinity_delta_add=0.5,
            cfg=cfg,
        )
        async with get_llm_sql_session() as session:
            row = (
                await session.execute(select(LlmRelationshipNoteRow).where(LlmRelationshipNoteRow.user_id == 30))
            ).scalar_one()
            row.affinity = 0.5
            row.updated_at = int(time.time()) - 3 * 86400
            await session.commit()

        assert await upsert_relationship_profile(
            10,
            20,
            30,
            affinity_delta_add=0.1,
            cfg=cfg,
        )
        profile = await retrieve_relationship_profile(10, 20, 30, cfg=cfg)
        assert profile is not None
        assert profile.affinity == pytest.approx(0.54)
    finally:
        await dispose_sqlite_storage()

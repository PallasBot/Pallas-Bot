import asyncio
from contextlib import nullcontext
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import event, select, update

from pallas.core.foundation.db import blob_store, repository_pg
from pallas.core.foundation.db.image_cache_migration import migrate_image_cache_blobs
from pallas.core.foundation.db.pg_activity_diagnostics import collect_pg_activity_snapshot
from pallas.core.foundation.db.repository_pg.image_cache_repo import PgImageCacheRepository
from pallas.core.foundation.db.repository_pg.schema import ImageCacheRow


@pytest.mark.asyncio
async def test_pg_prune_preserves_concurrent_learning(pg_engine):
    from pallas.core.foundation.db.repository_pg.context_repo import PgContextRepository
    from pallas.core.foundation.db.repository_pg.schema import ContextAnswerRow, ContextRow

    repo = PgContextRepository()
    for key in ("busy", "idle"):
        await repo.learn_answer(
            keywords=key, group_id=1, answer_keywords="reply", answer_time=10, message="hello", append_on_existing=False
        )
    async with repository_pg.get_session() as session:
        busy = await session.scalar(select(ContextRow.id).where(ContextRow.keywords == "busy").with_for_update())
        await session.execute(update(ContextAnswerRow).where(ContextAnswerRow.context_id == busy).values(count=2))
        await asyncio.wait_for(repo.prune_answers(100, 50, 150), timeout=2)
        await session.commit()
    assert (await repo.find_by_keywords("idle")).answers == []
    assert (await repo.find_by_keywords("busy")).clear_time == 0
    await repo.prune_answers(100, 50, 151)
    busy_context = await repo.find_by_keywords("busy")
    assert busy_context.clear_time == 151
    assert [(a.count, a.messages) for a in busy_context.answers] == [(2, ["hello"])]


@pytest.mark.asyncio
async def test_delete_expired_skips_context_being_reactivated(pg_engine):
    from pallas.core.foundation.db.modules import Context
    from pallas.core.foundation.db.repository_pg.context_repo import PgContextRepository
    from pallas.core.foundation.db.repository_pg.schema import ContextRow

    repo = PgContextRepository()
    for key in ("busy", "idle"):
        await repo.insert(Context.model_construct(keywords=key, time=10, trigger_count=1, clear_time=0))
    async with repository_pg.get_session() as session:
        await session.execute(update(ContextRow).where(ContextRow.keywords == "busy").values(time=100))
        await asyncio.wait_for(repo.delete_expired(50, 2), timeout=2)
        await session.commit()
    assert await repo.context_exists_by_keywords("busy")
    assert not await repo.context_exists_by_keywords("idle")


@pytest.mark.asyncio
async def test_missing_statements_view(pg_engine):
    queries = []
    event.listen(pg_engine.sync_engine, "before_cursor_execute", lambda conn, cur, sql, *args: queries.append(sql))
    async with pg_engine.begin() as conn:
        available = await conn.exec_driver_sql("SELECT to_regclass('pg_stat_statements')")
        if available.scalar():
            pytest.skip("requires an instance without pg_stat_statements")
        snap = await collect_pg_activity_snapshot()
    assert not snap.error and snap.state_counts and not snap.statements_available
    assert not any("FROM pg_stat_statements" in query for query in queries)


@pytest.mark.asyncio
async def test_statements_view_without_select_privilege(pg_engine, monkeypatch):
    queries = []
    event.listen(pg_engine.sync_engine, "before_cursor_execute", lambda conn, cur, sql, *args: queries.append(sql))
    async with pg_engine.connect(), pg_engine.connect() as conn:
        can_create_role = await conn.exec_driver_sql(
            "SELECT rolcreaterole OR rolsuper FROM pg_roles WHERE rolname = current_user"
        )
        if not can_create_role.scalar_one():
            pytest.skip("requires CREATEROLE on the test instance")
        probe_role = f"statements_probe_{uuid4().hex}"
        await conn.exec_driver_sql(f"CREATE ROLE {probe_role} ADMIN CURRENT_USER")
        await conn.exec_driver_sql("""
            CREATE TEMP VIEW pg_stat_statements AS
            SELECT oid AS dbid, 'SELECT 1'::text AS query, 1 AS calls,
                   1.0 AS mean_exec_time, 1.0 AS total_exec_time
            FROM pg_database WHERE datname = current_database()
            """)
        await conn.exec_driver_sql(f"SET LOCAL ROLE {probe_role}")
        visible = await conn.exec_driver_sql("SELECT to_regclass('pg_stat_statements') IS NOT NULL")
        assert visible.scalar_one()
        monkeypatch.setattr(repository_pg, "pg_engine", lambda: SimpleNamespace(connect=lambda: nullcontext(conn)))

        snap = await collect_pg_activity_snapshot()

    assert not snap.error and snap.state_counts and not snap.statements_available
    assert not any("FROM pg_stat_statements" in query for query in queries)


@pytest.mark.asyncio
async def test_pg_cache_prune_skips_locked_row(pg_engine, tmp_path, monkeypatch):
    monkeypatch.setattr(blob_store, "_BLOB_ROOT", tmp_path / blob_store.BLOB_ROOT_NAME)
    monkeypatch.setattr(blob_store, "DATA_ROOT", tmp_path)
    repo = PgImageCacheRepository()
    cache = SimpleNamespace(cq_code="x", blob_data=b"test", content_hash=None, date=1, ref_times=1)
    await repo.save(cache)
    async with repository_pg.get_session() as session:
        await session.execute(select(ImageCacheRow).with_for_update())
        await asyncio.wait_for(repo.delete_old(2), timeout=2)
    assert (await repo.find_by_cq_code("x")).blob_data == b"test"
    await repo.delete_old(2)
    assert not blob_store.read_image_blob(blob_store.blob_sha256(b"test"))


@pytest.mark.asyncio
async def test_migrate_legacy_alias_checks_file_before_clearing(pg_engine, tmp_path, monkeypatch):
    monkeypatch.setattr(blob_store, "_BLOB_ROOT", tmp_path / blob_store.BLOB_ROOT_NAME)
    monkeypatch.setattr(blob_store, "DATA_ROOT", tmp_path)
    async with repository_pg.get_session() as session:
        session.add(ImageCacheRow(cq_code="legacy", blob_data=b"old", content_hash="a" * 64, date=1, ref_times=1))
        await session.commit()
    assert await migrate_image_cache_blobs() == 1
    key = blob_store.blob_sha256(b"old")
    assert blob_store.read_image_blob(key) == b"old"
    blob_store.write_image_blob(key, b"corrupted")
    await migrate_image_cache_blobs(clear_blob=True)
    async with repository_pg.get_session() as session:
        assert await session.scalar(select(ImageCacheRow.blob_data)) == b"old"
    blob_store.write_image_blob(key, b"old")
    await migrate_image_cache_blobs(clear_blob=True)
    assert (await PgImageCacheRepository().find_by_cq_code("legacy")).blob_data == b"old"
    async with repository_pg.get_session() as session:
        assert await session.scalar(select(ImageCacheRow.blob_data)) is None

import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from pallas.core.foundation.db import blob_store, repository_pg
from pallas.core.foundation.db.image_cache_migration import migrate_image_cache_blobs
from pallas.core.foundation.db.repository_pg.image_cache_repo import PgImageCacheRepository
from pallas.core.foundation.db.repository_pg.schema import ImageCacheRow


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

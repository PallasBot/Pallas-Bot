from __future__ import annotations

import time
from datetime import date, timedelta

import pytest
from sqlalchemy import func, select

from pallas.core.foundation.db import sqlite_storage
from pallas.core.foundation.db.lifecycle_adapters import (
    SqliteLifecycleAdapter,
    make_lifecycle_adapter,
)
from pallas.core.foundation.db.lifecycle_models import LifecyclePolicy
from pallas.core.foundation.db.repository_pg.schema import (
    BackgroundJobRow,
    ContextAnswerRow,
    ContextBanRow,
    ContextRow,
    ImageCacheRow,
    LlmChatMessageRow,
    LlmMemoryEntryRow,
    MessageRow,
    StickerLabelRow,
    StickerLibraryRow,
)


@pytest.fixture
async def sqlite_lifecycle_db(tmp_path, monkeypatch):
    monkeypatch.setenv("PALLAS_STICKER_LIBRARY_DIR", str(tmp_path / "sticker_library"))
    database = tmp_path / "lifecycle.sqlite3"
    await sqlite_storage.init_sqlite_storage(database)
    try:
        yield database
    finally:
        await sqlite_storage.dispose_sqlite_storage()


@pytest.mark.asyncio
async def test_sqlite_lifecycle_adapter_prunes_datasets_and_orphans(sqlite_lifecycle_db, monkeypatch) -> None:
    from pallas.core.foundation.db import lifecycle_adapters

    now = int(time.time())
    old = now - 100 * 86400
    old_image_date = int((date.today() - timedelta(days=100)).strftime("%Y%m%d"))
    recent_image_date = int(date.today().strftime("%Y%m%d"))
    async with sqlite_storage.get_sqlite_session() as session:
        session.add_all([
            MessageRow(
                group_id=1,
                user_id=2,
                bot_id=3,
                raw_message="old",
                plain_text="old",
                time=old,
            ),
            MessageRow(
                group_id=1,
                user_id=2,
                bot_id=3,
                raw_message="new",
                plain_text="new",
                time=now,
            ),
            ContextRow(keywords="old-ctx", keywords_hash="hash-old", time=old),
            ContextRow(keywords="new-ctx", keywords_hash="hash-new", time=now),
            BackgroundJobRow(
                id="job-old-done",
                kind="test",
                payload={},
                idempotency_key="idem-old-done",
                status="done",
                created_at=old,
                finished_at=old,
            ),
            BackgroundJobRow(
                id="job-old-pending",
                kind="test",
                payload={},
                idempotency_key="idem-old-pending",
                status="pending",
                created_at=old,
            ),
            LlmChatMessageRow(
                bot_id=1,
                group_id=2,
                user_id=3,
                role="user",
                content="old",
                created_at=old,
            ),
            LlmChatMessageRow(
                bot_id=1,
                group_id=2,
                user_id=3,
                role="user",
                content="new",
                created_at=now,
            ),
            LlmMemoryEntryRow(
                bot_id=1,
                group_id=2,
                content="expired",
                expires_at=now - 10,
                created_at=now,
                updated_at=now,
            ),
            LlmMemoryEntryRow(
                bot_id=1,
                group_id=2,
                content="valid",
                expires_at=0,
                created_at=now,
                updated_at=now,
            ),
            ImageCacheRow(
                cq_code="old-image",
                blob_size=10,
                ref_times=1,
                date=old_image_date,
            ),
            ImageCacheRow(
                cq_code="shared-image",
                content_hash="shared",
                blob_path="ab/shared.img",
                blob_size=10,
                ref_times=5,
                date=recent_image_date,
            ),
            StickerLabelRow(
                content_hash="orphan",
                is_sticker=True,
                confidence=1.0,
                prompt_version=1,
                labeled_at=now,
                label_json={},
            ),
            StickerLabelRow(
                content_hash="shared",
                is_sticker=True,
                confidence=1.0,
                prompt_version=1,
                labeled_at=now,
                label_json={},
            ),
        ])
        await session.flush()
        context_row = (
            await session.execute(select(ContextRow).where(ContextRow.keywords_hash == "hash-old"))
        ).scalar_one()
        session.add_all([
            ContextAnswerRow(
                context_id=context_row.id,
                keywords="answer",
                keywords_hash="answer-old",
                group_id=1,
                count=1,
                time=old,
            ),
            ContextBanRow(context_id=context_row.id, keywords="ban", group_id=1, reason="old", time=old),
        ])
        await session.commit()

    monkeypatch.setattr(lifecycle_adapters, "iter_image_blob_files", lambda: [("orphan-file", 42), ("shared", 7)])
    deleted_blobs: list[str] = []
    monkeypatch.setattr(
        lifecycle_adapters, "delete_image_blob", lambda content_hash: deleted_blobs.append(content_hash)
    )

    adapter = make_lifecycle_adapter("sqlite")
    assert isinstance(adapter, SqliteLifecycleAdapter)
    objects = await adapter.discover_objects()
    names = {item.name for item in objects}
    assert {"message", "context", "image_cache", "background_job", "image_cache_blobs"} <= names
    assert next(item for item in objects if item.name == "image_cache_blobs").row_count == 2

    assert (await adapter.preview_dataset("message_history", LifecyclePolicy(True, 30, None)))[0] == 1
    deleted, _freed = await adapter.prune_dataset("message_history", LifecyclePolicy(True, 30, None))
    assert deleted == 1

    assert (await adapter.preview_dataset("repeater_context", LifecyclePolicy(True, 30, None)))[0] == 1
    deleted, _freed = await adapter.prune_dataset("repeater_context", LifecyclePolicy(True, 30, None))
    assert deleted == 1

    assert (await adapter.preview_dataset("background_jobs", LifecyclePolicy(True, 3, None)))[0] == 1
    deleted, _freed = await adapter.prune_dataset("background_jobs", LifecyclePolicy(True, 3, None))
    assert deleted == 1

    assert (await adapter.preview_dataset("llm_chat", LifecyclePolicy(True, 30, None)))[0] == 1
    deleted, _freed = await adapter.prune_dataset("llm_chat", LifecyclePolicy(True, 30, None))
    assert deleted == 1

    assert (await adapter.preview_dataset("llm_memory", LifecyclePolicy(True, None, None)))[0] == 1
    deleted, _freed = await adapter.prune_dataset("llm_memory", LifecyclePolicy(True, None, None))
    assert deleted == 1

    assert await adapter.preview_dataset("image_cache", LifecyclePolicy(True, 30, None)) == (1, 10)
    deleted, freed = await adapter.prune_dataset("image_cache", LifecyclePolicy(True, 30, None))
    assert deleted == 1
    assert freed == 10

    assert await adapter.preview_dataset("sticker_label", LifecyclePolicy(True, None, None)) == (1, 0)
    deleted, _freed = await adapter.prune_dataset("sticker_label", LifecyclePolicy(True, None, None))
    assert deleted == 1

    assert await adapter.preview_dataset("image_cache_files", LifecyclePolicy(True, None, None)) == (1, 42)
    deleted, freed = await adapter.prune_dataset("image_cache_files", LifecyclePolicy(True, None, None))
    assert (deleted, freed) == (1, 42)
    assert deleted_blobs == ["orphan-file"]

    async with sqlite_storage.get_sqlite_session() as session:

        async def count(model) -> int:
            return int((await session.execute(select(func.count()).select_from(model))).scalar_one())

        assert await count(MessageRow) == 1
        assert await count(ContextRow) == 1
        assert await count(ContextAnswerRow) == 0
        assert await count(ContextBanRow) == 0
        assert await count(BackgroundJobRow) == 1
        assert await count(LlmChatMessageRow) == 1
        assert await count(LlmMemoryEntryRow) == 1
        assert await count(ImageCacheRow) == 1
        assert await count(StickerLabelRow) == 1


@pytest.mark.asyncio
async def test_sqlite_lifecycle_service_runs_enabled_policy(sqlite_lifecycle_db, monkeypatch) -> None:
    from pallas.core.foundation.db import lifecycle_service, runtime
    from pallas.core.foundation.db.lifecycle_service import LifecycleService

    now = int(time.time())
    old = now - 100 * 86400
    async with sqlite_storage.get_sqlite_session() as session:
        session.add_all([
            MessageRow(group_id=1, user_id=2, bot_id=3, raw_message="old", plain_text="old", time=old),
            MessageRow(group_id=1, user_id=2, bot_id=3, raw_message="new", plain_text="new", time=now),
        ])
        await session.commit()

    async def allow_lock(_owner: str) -> bool:
        return True

    monkeypatch.setattr(runtime, "get_db_backend", lambda: "sqlite")
    monkeypatch.setattr(lifecycle_service, "acquire_global_lock", allow_lock)
    service = LifecycleService(
        adapter=SqliteLifecycleAdapter(),
        policy_loader=lambda: {"message_history": LifecyclePolicy(True, 30, None)},
    )

    jobs = await service.run_enabled_policies()

    assert [job.dataset_id for job in jobs] == ["message_history"]
    assert jobs[0].status == "completed"
    assert jobs[0].deleted_rows == 1
    async with sqlite_storage.get_sqlite_session() as session:
        remaining = int((await session.execute(select(func.count()).select_from(MessageRow))).scalar_one())
    assert remaining == 1


@pytest.mark.asyncio
async def test_sqlite_sticker_library_lifecycle_prunes_expired_auto_and_orphan_files(
    sqlite_lifecycle_db,
    tmp_path,
    monkeypatch,
) -> None:
    from pallas.core.foundation.db.sticker_library_blob_store import write_sticker_library_blob

    monkeypatch.setattr("pallas.core.foundation.db.get_db_backend", lambda: "sqlite")
    now = int(time.time())
    old = now - 100 * 86400
    old_auto = "a" * 64
    old_manual = "b" * 64
    recent_auto = "c" * 64
    orphan = "d" * 64
    for content_hash, size in ((old_auto, 42), (old_manual, 11), (recent_auto, 7), (orphan, 5)):
        write_sticker_library_blob(content_hash, b"x" * size)
    async with sqlite_storage.get_sqlite_session() as session:
        session.add_all([
            StickerLibraryRow(
                content_hash=old_auto,
                source="auto",
                created_at=old,
                updated_at=old,
                enabled=True,
                label_json={"is_sticker": True},
            ),
            StickerLibraryRow(
                content_hash=old_manual,
                source="manual",
                created_at=old,
                updated_at=old,
                enabled=True,
                label_json={"is_sticker": True},
            ),
            StickerLibraryRow(
                content_hash=recent_auto,
                source="auto",
                created_at=now,
                updated_at=now,
                enabled=True,
                label_json={"is_sticker": True},
            ),
        ])
        await session.commit()

    adapter = make_lifecycle_adapter("sqlite")
    objects = await adapter.discover_objects()
    assert "sticker_library" in {item.name for item in objects}
    sticker_blobs = next(item for item in objects if item.name == "sticker_library_blobs")
    assert sticker_blobs.dataset_id == "sticker_library_files"
    assert sticker_blobs.row_count == 4

    policy = LifecyclePolicy(True, 30, None)
    assert await adapter.preview_dataset("sticker_library", policy) == (1, 42)
    deleted, freed = await adapter.prune_dataset("sticker_library", policy)
    assert (deleted, freed) == (1, 42)

    assert await adapter.preview_dataset("sticker_library_files", policy) == (1, 5)
    deleted, freed = await adapter.prune_dataset("sticker_library_files", policy)
    assert (deleted, freed) == (1, 5)

    async with sqlite_storage.get_sqlite_session() as session:
        remaining = list((await session.execute(select(StickerLibraryRow.content_hash))).scalars().all())
    assert set(remaining) == {old_manual, recent_auto}


@pytest.mark.asyncio
async def test_sqlite_image_cache_prune_respects_capacity_policy(sqlite_lifecycle_db, monkeypatch) -> None:
    from pallas.core.foundation.db import lifecycle_adapters

    monkeypatch.setattr(lifecycle_adapters, "iter_image_blob_files", lambda: [])
    today = int(date.today().strftime("%Y%m%d"))
    async with sqlite_storage.get_sqlite_session() as session:
        session.add_all([
            ImageCacheRow(cq_code="first", blob_size=10, ref_times=5, date=today),
            ImageCacheRow(cq_code="second", blob_size=10, ref_times=5, date=today),
        ])
        await session.commit()
    adapter = make_lifecycle_adapter("sqlite")

    preview = await adapter.preview_dataset("image_cache", LifecyclePolicy(True, 90, 15))
    assert preview == (1, 10)
    deleted, freed = await adapter.prune_dataset("image_cache", LifecyclePolicy(True, 90, 15))
    assert (deleted, freed) == (1, 10)

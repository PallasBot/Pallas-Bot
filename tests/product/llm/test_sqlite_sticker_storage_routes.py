from __future__ import annotations

import hashlib
from datetime import datetime
from pathlib import Path

import pytest


@pytest.fixture
async def sqlite_storage_runtime(tmp_path, monkeypatch):
    import pallas.core.foundation.db as db
    from pallas.core.foundation.db import runtime, sqlite_storage

    monkeypatch.setattr(db, "get_db_backend", lambda: "sqlite")
    monkeypatch.setattr(runtime, "get_db_backend", lambda: "sqlite")
    monkeypatch.setattr(sqlite_storage, "PROJECT_ROOT", tmp_path)
    await sqlite_storage.dispose_sqlite_storage()
    await db.init_sqlite_db()
    yield
    await sqlite_storage.dispose_sqlite_storage()


@pytest.mark.asyncio
async def test_sqlite_repository_factories_route_image_and_sticker_data(sqlite_storage_runtime, monkeypatch) -> None:
    import pallas.core.foundation.db as db
    from pallas.core.foundation.db.modules import ImageCache
    from pallas.core.foundation.db.repository_pg import image_cache_repo
    from pallas.core.foundation.db.repository_sqlite.image_cache_repo import SqliteImageCacheRepository
    from pallas.product.llm.sticker_labels import StickerSemanticLabel

    image_repo = db.make_image_cache_repository()
    label_repo = db.make_sticker_label_repository()
    stats_repo = db.make_user_sticker_stat_repository()
    assert isinstance(image_repo, SqliteImageCacheRepository)
    assert label_repo._session_factory is not None
    assert stats_repo._session_factory is not None

    blobs: dict[str, bytes] = {}

    def write_blob(content_hash: str, content: bytes) -> int:
        blobs[content_hash] = content
        return len(content)

    monkeypatch.setattr(image_cache_repo, "write_image_blob", write_blob)
    monkeypatch.setattr(
        image_cache_repo,
        "read_image_blob_at",
        lambda rel_path: blobs.get(Path(rel_path).stem),
    )
    content = b"sqlite image cache"
    content_hash = hashlib.sha256(content).hexdigest()
    await image_repo.insert(
        ImageCache.model_construct(
            cq_code="[CQ:image,file=sqlite.image]",
            content_hash=content_hash,
            blob_data=content,
            ref_times=1,
            date=20261214,
        )
    )
    found = await image_repo.find_by_cq_code("[CQ:image,file=sqlite.image]")
    assert found is not None
    assert found.blob_data == content
    from pallas.core.shared.utils import media_cache

    monkeypatch.setattr(media_cache, "image_cache_repo", image_repo)
    assert await media_cache.get_image("[CQ:image,file=sqlite.image]") == content

    label = StickerSemanticLabel(content_hash=content_hash, is_sticker=True, confidence=0.9, labeled_at=1)
    await label_repo.upsert(label)
    assert await label_repo.get(content_hash) == label
    assert await label_repo.stats() == {
        "total": 1,
        "sticker": 1,
        "not_sticker": 0,
        "low_confidence": 0,
    }

    await stats_repo.increment(group_id=1, user_id=2, content_hash=content_hash, sent_at=100)
    stat = await stats_repo.get(group_id=1, user_id=2, content_hash=content_hash)
    assert stat is not None
    assert stat.send_count == 1


@pytest.mark.asyncio
async def test_sqlite_sticker_label_jobs_and_unlabeled_query_use_sqlite(sqlite_storage_runtime) -> None:
    from pallas.core.foundation.db.repository_pg.schema import ImageCacheRow
    from pallas.core.foundation.db.sqlite_storage import get_sqlite_session
    from pallas.core.platform.work_jobs.models import WorkJob
    from pallas.core.platform.work_jobs.sqlite_store import SqliteWorkJobStore
    from pallas.product.llm import sticker_label_jobs, sticker_label_observability

    content_hash = "a" * 64
    async with get_sqlite_session() as session:
        session.add(
            ImageCacheRow(
                cq_code="sqlite-unlabeled",
                content_hash=content_hash,
                blob_path=f"image_cache_blobs/aa/{content_hash}.img",
                blob_size=1,
                date=int(datetime.now().strftime("%Y%m%d")),
            )
        )
        await session.commit()

    job = await SqliteWorkJobStore().enqueue(
        WorkJob.create(
            kind=sticker_label_jobs.STICKER_LABEL_JOB_KIND,
            payload={"observation": {"state": "queued"}},
            idempotency_key="sqlite-sticker-label-observation",
        )
    )
    await sticker_label_jobs.save_sticker_label_observation(
        job.id,
        job.payload,
        {"state": "parse_error", "error": "invalid label"},
    )

    stats = await sticker_label_observability.fetch_sticker_label_job_stats()
    assert stats["submitted"] == 1
    assert stats["parse_error"] == 1
    assert await sticker_label_observability.list_unlabeled_content_hashes() == [content_hash]


@pytest.mark.asyncio
async def test_sqlite_sticker_vision_reads_saves_and_claims_delivery(sqlite_storage_runtime) -> None:
    from pallas.core.foundation.db.repository_pg.schema import BackgroundJobRow
    from pallas.core.foundation.db.sqlite_storage import get_sqlite_session
    from pallas.core.platform.work_jobs.models import WorkJob
    from pallas.core.platform.work_jobs.sqlite_store import SqliteWorkJobStore
    from pallas.product.llm import sticker_vision

    payload = {"delivery": {"state": "pending", "bot_id": 10}}
    job = await SqliteWorkJobStore(completion_retention={"sticker_vision.select": "done"}).enqueue(
        WorkJob.create(
            kind="sticker_vision.select",
            payload=payload,
            idempotency_key="sqlite-sticker-vision-delivery",
        )
    )
    claimed_job = await SqliteWorkJobStore(completion_retention={"sticker_vision.select": "done"}).claim(
        owner="test-worker", lease_sec=30, kinds=frozenset({"sticker_vision.select"})
    )
    assert claimed_job is not None
    assert await SqliteWorkJobStore(completion_retention={"sticker_vision.select": "done"}).complete(
        job_id=claimed_job.id, owner="test-worker", lease_id=claimed_job.lease_id
    )

    await sticker_vision.save_sticker_vision_result(
        job.id,
        payload,
        "selected-image",
        observation={"state": "selected", "candidate_count": 3},
    )
    assert await sticker_vision.read_sticker_vision_result(job.id) == (True, "selected-image")
    stats = await sticker_vision.fetch_sticker_vision_stats()
    assert stats["requests"] == 1

    claimed = await sticker_vision.claim_sticker_vision_delivery({10})
    assert claimed is not None
    assert claimed["delivery"]["state"] == "sending"
    assert await sticker_vision.claim_sticker_vision_delivery({10}) is None

    await sticker_vision.save_sticker_vision_delivery(job.id, claimed, state="failed", error="test")
    async with get_sqlite_session() as session:
        assert await session.get(BackgroundJobRow, job.id) is None

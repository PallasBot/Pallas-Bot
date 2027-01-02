from __future__ import annotations

import asyncio
import hashlib
import os
import select as io_select
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from sqlalchemy import select

from pallas.core.foundation.db import ensure_backend_registered
from pallas.core.foundation.db.modules import Message
from pallas.core.foundation.db.repository_pg.schema import ContextAnswerMessageRow, MessageRow
from pallas.core.foundation.db.repository_sqlite import (
    SqliteAclRepository,
    SqliteAdminRepository,
    SqliteBlackListRepository,
    SqliteConfigRepository,
    SqliteContextRepository,
    SqliteMessageRepository,
)
from pallas.core.foundation.db.sqlite_storage import (
    dispose_sqlite_storage,
    get_sqlite_session,
    init_sqlite_storage,
    sqlite_database_path,
    validate_sqlite_database_file,
)
from pallas.core.platform.work_jobs.models import WorkJob
from pallas.core.platform.work_jobs.sqlite_store import SqliteWorkJobStore


@pytest.fixture
async def sqlite_file(tmp_path):
    path = tmp_path / "pallas.sqlite3"
    await init_sqlite_storage(path)
    try:
        yield path
    finally:
        await dispose_sqlite_storage()


@pytest.mark.asyncio
async def test_history_limit_breaks_ties_by_latest_turn(sqlite_file, monkeypatch):
    from pallas.product.llm.session_store_pg import LlmChatMessageRow, SqlAlchemyLlmSessionMessageBackend

    backend = SqlAlchemyLlmSessionMessageBackend()
    monkeypatch.setattr(backend, "_get_session", lambda **kw: get_sqlite_session())
    async with get_sqlite_session() as session:
        for user, ts, body in [(1, 10, "a"), (2, 10, "b"), (2, 10, "c"), (1, 9, "old")]:
            session.add(LlmChatMessageRow(bot_id=1, group_id=2, user_id=user, role="user", content=body, created_at=ts))
        await session.commit()
    rows = await backend.list_history_sessions(bot_id=1, group_id=2, user_id=None, limit=1)
    assert [(r.user_id, r.last_content, r.turn_count) for r in rows] == [(2, "c", 2)]


@pytest.mark.asyncio
async def test_sqlite_blob_gc_rechecks_path_alias(sqlite_file, tmp_path, monkeypatch):
    from pallas.core.foundation.db import blob_store, make_sqlite_image_cache_repository
    from pallas.core.foundation.db.repository_pg.schema import ImageCacheRow

    monkeypatch.setattr(blob_store, "_BLOB_ROOT", tmp_path)
    key = blob_store.blob_sha256(b"shared")
    blob_store.write_image_blob(key, b"shared")
    async with get_sqlite_session() as session:
        for date, digest in [(1, key), (2, "a" * 64)]:
            session.add(
                ImageCacheRow(
                    cq_code=str(date),
                    date=date,
                    content_hash=digest,
                    blob_path=str(blob_store.image_blob_rel_path(key)),
                    ref_times=1,
                )
            )
        await session.commit()
    repo = make_sqlite_image_cache_repository()
    await repo.delete_old(2)
    assert blob_store.read_image_blob(key) == b"shared"
    await repo.delete_old(3)
    assert blob_store.read_image_blob(key) is None


@pytest.mark.asyncio
async def test_sqlite_ids_held_by_external_callers_are_non_reusable(sqlite_file) -> None:
    from pallas.core.foundation.db.repository_pg.schema import Base

    externally_referenced = {
        "admin_members",
        "acl_rules",
        "llm_chat_message",
        "llm_memory_entry",
        "llm_relationship_note",
        "llm_memory_entity",
        "llm_memory_edge",
        "llm_memory_category",
    }
    with sqlite3.connect(sqlite_file) as connection:
        for table_name in externally_referenced:
            table = Base.metadata.tables[table_name]
            assert table.dialect_kwargs.get("sqlite_autoincrement") is True
            ddl = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
                (table_name,),
            ).fetchone()[0]
            assert "AUTOINCREMENT" in ddl.upper()

    await dispose_sqlite_storage()
    assert validate_sqlite_database_file(sqlite_file) == sqlite_file.resolve()


@pytest.mark.asyncio
async def test_sqlite_file_stores_messages_config_and_jobs_across_restart(sqlite_file) -> None:
    messages = SqliteMessageRepository()
    message = Message.model_construct(
        group_id=733291779,
        user_id=3023094357,
        bot_id=3023094357,
        raw_message="sqlite-persistence-proof",
        is_plain_text=True,
        plain_text="sqlite-persistence-proof",
        keywords="sqlite-persistence-proof",
        sender_name="synthetic",
        message_id=123456789,
        reply_to_message_id=None,
        suppressed_by_rage=False,
        time=1_800_000_000,
        scrub_blocked=True,
    )
    await messages.bulk_insert([message, message])
    async with get_sqlite_session() as session:
        message_ids = (await session.execute(select(MessageRow.id))).scalars().all()
    assert message_ids == [1]

    newer = message.model_copy(update={"time": message.time + 86400, "user_id": 77})
    await messages.bulk_insert([message, newer, newer, newer.model_copy(update={"bot_id": 88})])
    recent = await messages.find_recent_distinct_in_group(message.group_id)
    assert [row.user_id for row in recent] == [message.user_id, 77]
    assert recent[0].scrub_blocked
    matches = await messages.find_by_message_ids(message.group_id, [message.message_id])
    assert len(matches) == 2 and all(row.user_id == 77 for row in matches)

    config = SqliteConfigRepository("bot_config", "account")
    row, created = await config.get_or_create(3023094357, admins=[3023094357])
    assert created is True
    assert row.admins == [3023094357]
    await config.upsert_field(3023094357, "security", True)
    await config.upsert_field(3023094357, "message_scrub_extra", ["Alpha"])
    group_config = SqliteConfigRepository("group_config", "group_id")
    await group_config.get_or_create(42, message_scrub_extra=["Beta"])
    for repo, key, expected in ((config, "account", 3023094357), (group_config, "group_id", 42)):
        rows = await repo.list_scrub_extras()
        assert len(rows) == 1
        assert getattr(rows[0], key) == expected
        assert rows[0].message_scrub_extra == (["Alpha"] if repo is config else ["Beta"])
        assert not hasattr(rows[0], "admins")

    store = SqliteWorkJobStore()
    job = WorkJob.create(kind="sqlite_test", payload={"value": "persisted"}, idempotency_key="persisted-job")
    inserted = await store.enqueue(job)
    assert inserted.id == job.id

    await dispose_sqlite_storage()
    await init_sqlite_storage(sqlite_file)
    try:
        persisted_messages = await SqliteMessageRepository().find_recent_in_group(733291779, limit=10)
        assert len(persisted_messages) == 3
        assert persisted_messages[0].raw_message == "sqlite-persistence-proof"

        config = SqliteConfigRepository("bot_config", "account")
        persisted_config = await config.get(3023094357, ignore_cache=True)
        assert persisted_config is not None
        assert persisted_config.admins == [3023094357]
        assert persisted_config.security is True

        claimed = await SqliteWorkJobStore().claim(owner="worker-a", lease_sec=30)
        assert claimed is not None
        assert claimed.id == job.id
        assert claimed.payload == {"value": "persisted"}
    finally:
        await dispose_sqlite_storage()


@pytest.mark.asyncio
async def test_sqlite_image_and_sticker_repositories_persist_across_restart(sqlite_file, tmp_path, monkeypatch) -> None:
    from pallas.core.foundation.db import (
        make_sqlite_image_cache_repository,
        make_sqlite_sticker_label_repository,
        make_sqlite_user_sticker_stat_repository,
    )
    from pallas.core.foundation.db.modules import ImageCache
    from pallas.core.foundation.db.repository import ImageCachePrunePolicy, ImageCacheRepository
    from pallas.core.foundation.db.repository_pg import image_cache_repo as pg_image_cache_repo
    from pallas.product.llm.sticker_labels import StickerSemanticLabel

    blob_dir = tmp_path / "blobs"

    def write_blob(content_hash: str, data: bytes) -> int:
        path = blob_dir / content_hash
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return len(data)

    monkeypatch.setattr(
        pg_image_cache_repo,
        "image_blob_rel_path",
        lambda content_hash: Path(f"image_cache_blobs/{content_hash}.img"),
    )
    monkeypatch.setattr(pg_image_cache_repo, "write_image_blob", write_blob)
    monkeypatch.setattr(
        "pallas.core.foundation.db.repository_pg.image_cache_repo.read_image_blob_at",
        lambda _path: next(blob_dir.iterdir()).read_bytes(),
    )
    monkeypatch.setattr(
        "pallas.core.foundation.db.repository_pg.image_cache_repo.delete_image_blob",
        lambda content_hash: (blob_dir / content_hash).unlink(missing_ok=True),
    )

    image_repo = make_sqlite_image_cache_repository()
    assert isinstance(image_repo, ImageCacheRepository)
    image = ImageCache.model_construct(
        cq_code="[CQ:image,url=https://example.invalid/test.png]",
        content_hash=hashlib.sha256(b"persisted image bytes").hexdigest(),
        blob_data=b"persisted image bytes",
        blob_path=None,
        blob_size=None,
        ref_times=1,
        date=20260101,
    )
    await image_repo.insert(image)
    label_repo = make_sqlite_sticker_label_repository()
    label = StickerSemanticLabel(
        content_hash="a" * 64,
        is_sticker=True,
        confidence=0.9,
        prompt_version=2,
        labeled_at=1_800_000_000,
    )
    await label_repo.upsert(label)
    stat_repo = make_sqlite_user_sticker_stat_repository()
    await stat_repo.increment(group_id=733291779, user_id=3023094357, content_hash="a" * 64, sent_at=10)

    await dispose_sqlite_storage()
    await init_sqlite_storage(sqlite_file)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(image_repo, "_fill_blob", lambda _: pytest.fail("hash lookup read image blob"))
            assert await image_repo.content_hashes_by_cq_codes([]) == {}
            assert await image_repo.content_hashes_by_cq_codes([image.cq_code, "missing", image.cq_code]) == {
                image.cq_code: image.content_hash
            }
        restored = await image_repo.find_by_cq_code(image.cq_code)
        assert restored is not None
        assert restored.blob_data == b"persisted image bytes"
        assert await label_repo.get("a" * 64) == label
        stat = await stat_repo.get(group_id=733291779, user_id=3023094357, content_hash="a" * 64)
        assert stat is not None
        assert stat.send_count == 1

        result = await image_repo.prune(ImageCachePrunePolicy(single_use_before=0, absolute_before=0, max_blob_bytes=0))
        assert result.deleted_rows == 1
        assert result.deleted_blob_bytes == len(b"persisted image bytes")
    finally:
        await dispose_sqlite_storage()


@pytest.mark.asyncio
async def test_sqlite_image_capture_handler_persists_downloaded_image(sqlite_file, tmp_path, monkeypatch) -> None:
    from pathlib import Path
    from unittest.mock import AsyncMock

    from pallas.core.foundation.db import make_sqlite_image_cache_repository, runtime
    from pallas.core.foundation.db.repository_pg import image_cache_repo as pg_image_cache_repo
    from pallas.core.shared.utils import media_cache

    blob_dir = tmp_path / "blobs"

    def write_blob(content_hash: str, data: bytes) -> int:
        path = blob_dir / content_hash
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return len(data)

    monkeypatch.setattr(runtime, "get_db_backend", lambda: "sqlite")
    monkeypatch.setattr(media_cache, "image_cache_repo", make_sqlite_image_cache_repository())
    monkeypatch.setattr(
        media_cache,
        "_fetch_image_bytes",
        AsyncMock(return_value=(b"downloaded image bytes", 200)),
    )
    monkeypatch.setattr(
        pg_image_cache_repo,
        "image_blob_rel_path",
        lambda content_hash: Path(f"image_cache_blobs/{content_hash}.img"),
    )
    monkeypatch.setattr(pg_image_cache_repo, "write_image_blob", write_blob)
    monkeypatch.setattr(
        pg_image_cache_repo,
        "read_image_blob_at",
        lambda path: (blob_dir / Path(path).name.removesuffix(".img")).read_bytes(),
    )

    await media_cache.handle_image_cache_capture(
        {
            "cq_code": "[CQ:image,file=sqlite-capture.image]",
            "url": "https://example.invalid/image.png",
        }
    )

    cached = await media_cache.image_cache_repo.find_by_cq_code("[CQ:image,file=sqlite-capture.image]")
    assert cached is not None
    assert cached.blob_data == b"downloaded image bytes"


@pytest.mark.asyncio
async def test_sqlite_image_cache_blob_write_failure_propagates(sqlite_file, monkeypatch) -> None:
    from pallas.core.foundation.db import make_sqlite_image_cache_repository
    from pallas.core.foundation.db.modules import ImageCache
    from pallas.core.foundation.db.repository_pg import image_cache_repo as pg_image_cache_repo

    def fail_write(_content_hash: str, _data: bytes) -> int:
        raise OSError("disk full")

    monkeypatch.setattr(pg_image_cache_repo, "write_image_blob", fail_write)
    cache = ImageCache.model_construct(
        cq_code="[CQ:image,url=https://example.invalid/full.png]",
        content_hash=hashlib.sha256(b"not persisted").hexdigest(),
        blob_data=b"not persisted",
        blob_path=None,
        blob_size=None,
        ref_times=1,
        date=20260101,
    )
    repo = make_sqlite_image_cache_repository()
    with pytest.raises(OSError, match="disk full"):
        await repo.insert(cache)
    assert await repo.find_by_cq_code(cache.cq_code) is None


@pytest.mark.asyncio
async def test_sqlite_image_cache_missing_blob_is_not_reported_as_cache_miss(sqlite_file) -> None:
    from pallas.core.foundation.db import make_sqlite_image_cache_repository
    from pallas.core.foundation.db.repository_pg.schema import ImageCacheRow

    async with get_sqlite_session() as session:
        session.add(
            ImageCacheRow(
                cq_code="missing-blob",
                content_hash="c" * 64,
                blob_path="image_cache_blobs/missing.img",
                blob_size=10,
                ref_times=1,
                date=20260101,
            )
        )
        await session.commit()

    with pytest.raises(FileNotFoundError, match="SQLite image cache blob is missing"):
        await make_sqlite_image_cache_repository().find_by_cq_code("missing-blob")


@pytest.mark.asyncio
async def test_sqlite_core_blacklist_acl_registers_and_public_gate_accepts_sqlite(sqlite_file, monkeypatch) -> None:
    from pallas.core.foundation.db import CONTEXT_REPO_REGISTRY

    blacklist = SqliteBlackListRepository()
    await blacklist.upsert_answers(733291779, ["blocked"])
    await blacklist.upsert_answers_reserve(733291779, ["candidate"])
    rows = await blacklist.find_all()
    assert rows[0].answers == ["blocked"]
    assert rows[0].answers_reserve == ["candidate"]

    acl = SqliteAclRepository()
    rule = await acl.upsert_rule(
        role="用户",
        subject="u:3023094357",
        action="event.receive",
        target_scope="group",
        target="group:733291779",
        effect="deny",
        priority=10,
        source="user",
    )
    assert rule.id > 0
    assert [item.id for item in await acl.list_matching_rules(action="event.receive", target="group:733291779")] == [
        rule.id
    ]
    updated = await acl.upsert_rule(
        role="所有",
        subject=None,
        action="event.receive",
        target_scope="全局",
        target="*",
        effect="deny",
        priority=20,
        source="user",
    )
    updated_again = await acl.upsert_rule(
        role="所有",
        subject=None,
        action="event.receive",
        target_scope="全局",
        target="*",
        effect="allow",
        priority=30,
        source="user",
    )
    assert updated.id == updated_again.id
    assert updated_again.effect == "allow"

    admin_repo = SqliteAdminRepository()
    admin = await admin_repo.upsert_member(user_id=3023094357, scope="all")
    admin_again = await admin_repo.upsert_member(user_id=3023094357, scope="all", note="updated")
    assert admin.id == admin_again.id
    assert admin_again.note == "updated"

    assert ensure_backend_registered("sqlite") == "sqlite"
    assert "sqlite" in CONTEXT_REPO_REGISTRY
    monkeypatch.setattr("pallas.core.foundation.db.runtime.get_db_backend", lambda: "sqlite")
    from pallas.core.foundation.db.backend_config import save_db_backend_config
    from pallas.core.foundation.db.runtime import require_supported_db_backend

    assert require_supported_db_backend("sqlite") == "sqlite"
    saved: dict[str, str] = {}
    monkeypatch.setattr(
        "pallas.core.foundation.db.backend_config.upsert_env_dotenv_items",
        lambda items: saved.update(items),
    )
    result = save_db_backend_config({"backend": "sqlite"})
    assert result["backend"] == "sqlite"
    assert saved == {"DB_BACKEND": "sqlite"}


@pytest.mark.asyncio
async def test_sqlite_acl_and_admin_member_ids_are_not_reused(sqlite_file) -> None:
    acl = SqliteAclRepository()
    rule_a = await acl.upsert_rule(
        role="用户",
        subject="u:100",
        action="event.one",
        target_scope="group",
        target="group:1",
        effect="deny",
        priority=10,
        source="user",
    )
    assert await acl.delete_rule(rule_a.id) == 1
    rule_b = await acl.upsert_rule(
        role="用户",
        subject="u:200",
        action="event.two",
        target_scope="group",
        target="group:2",
        effect="deny",
        priority=10,
        source="user",
    )
    assert rule_b.id != rule_a.id
    assert await acl.delete_rule(rule_a.id) == 0
    assert [rule.id for rule in await acl.list_all()] == [rule_b.id]

    admins = SqliteAdminRepository()
    member_a = await admins.upsert_member(user_id=100, scope="all")
    assert await admins.delete_member(member_a.id) == 1
    member_b = await admins.upsert_member(user_id=200, scope="all")
    assert member_b.id != member_a.id
    assert await admins.delete_member(member_a.id) == 0
    assert [member.id for member in await admins.list_members()] == [member_b.id]


@pytest.mark.asyncio
async def test_sqlite_context_repository_persists_corpus_across_restart(sqlite_file) -> None:
    from pallas.core.foundation.db.modules import Answer, Ban, Context
    from pallas.core.foundation.db.repository import ContextRepository

    repo = SqliteContextRepository()
    assert isinstance(repo, ContextRepository)
    context = Context.model_construct(
        keywords="persisted-corpus",
        time=100,
        trigger_count=3,
        clear_time=50,
        answers=[Answer(keywords="answer", group_id=7, count=2, time=90, messages=["first reply"])],
        ban=[Ban(keywords="ban-one", group_id=7, reason="initial", time=80)],
    )
    await repo.insert(context)
    await repo.insert(context)
    assert await repo.context_exists_by_keywords("persisted-corpus")

    await repo.upsert_answer("persisted-corpus", 7, "answer", 110, "not appended", append_on_existing=False)
    await repo.upsert_answer("persisted-corpus", 7, "answer", 120, "second reply", append_on_existing=True)
    await repo.append_ban("persisted-corpus", Ban(keywords="ban-two", group_id=8, reason="added", time=121))
    await dispose_sqlite_storage()
    await init_sqlite_storage(sqlite_file)
    try:
        restored = await repo.find_by_keywords("persisted-corpus")
        assert restored is not None
        assert restored.trigger_count == 5
        assert restored.clear_time == 50
        assert len(restored.answers) == 1
        assert restored.answers[0].count == 4
        assert restored.answers[0].messages == ["first reply", "second reply"]
        assert [ban.keywords for ban in restored.ban] == ["ban-one", "ban-two"]

        reply_context = await repo.find_by_keywords_for_reply("persisted-corpus")
        assert reply_context is not None
        assert reply_context.answers[0].messages == ["first reply", "second reply"]
        assert await repo.find_ban_reply_target(7, "second reply") == ("persisted-corpus", "answer")
        samples = await repo.list_answers_for_group_since(7, 100)
        assert [(answer.keywords, answer.count) for answer in samples] == [("answer", 4)]
    finally:
        await dispose_sqlite_storage()


@pytest.mark.asyncio
async def test_sqlite_context_learning_replacement_and_cleanup(sqlite_file) -> None:
    from pallas.core.foundation.db.modules import Answer, Context

    repo = SqliteContextRepository()
    assert await repo.learn_answer(
        keywords="learned",
        group_id=9,
        answer_keywords="answer-a",
        answer_time=100,
        message="first",
        append_on_existing=False,
    )
    assert not await repo.learn_answer(
        keywords="learned",
        group_id=9,
        answer_keywords="answer-a",
        answer_time=110,
        message="not appended",
        append_on_existing=False,
    )
    await repo.replace_answers(
        "learned",
        [Answer(keywords="answer-b", group_id=9, count=7, time=120, messages=["replacement"])],
        clear_time=130,
    )
    learned = await repo.find_by_keywords("learned")
    assert learned is not None
    assert learned.clear_time == 130
    assert [(answer.keywords, answer.count, answer.messages) for answer in learned.answers] == [
        ("answer-b", 7, ["replacement"])
    ]
    await repo.save(
        Context.model_construct(
            keywords="learned",
            time=140,
            trigger_count=8,
            clear_time=140,
            answers=[Answer(keywords="answer-c", group_id=9, count=3, time=140, messages=["saved"])],
            ban=[],
        )
    )
    saved = await repo.find_by_keywords("learned")
    assert saved is not None
    assert saved.trigger_count == 8
    assert [(answer.keywords, answer.messages) for answer in saved.answers] == [("answer-c", ["saved"])]

    await repo.insert(Context.model_construct(keywords="expired", time=10, trigger_count=1, clear_time=100))
    await repo.insert(Context.model_construct(keywords="active", time=10, trigger_count=5, clear_time=100))
    await repo.insert(
        Context.model_construct(
            keywords="due",
            time=120,
            trigger_count=3,
            clear_time=49,
            answers=[
                Answer(keywords="old", group_id=9, count=1, time=50, messages=["remove"]),
                Answer(keywords="recent", group_id=9, count=1, time=51, messages=["recent"]),
                Answer(keywords="frequent", group_id=9, count=2, time=49, messages=["keep"]),
            ],
        )
    )
    repo._CLEANUP_CHUNK = 1
    await repo.prune_answers(trigger_threshold=3, expiration=50, clear_time=150)
    assert (await repo.find_by_keywords("expired")).clear_time == 100
    assert (await repo.find_by_keywords("active")).clear_time == 150
    due = await repo.find_by_keywords("due")
    assert due.clear_time == 150
    assert {a.keywords: a.messages for a in due.answers} == {"recent": ["recent"], "frequent": ["keep"]}
    async with get_sqlite_session() as session:
        messages = (await session.execute(select(ContextAnswerMessageRow.message))).scalars().all()
    assert sorted(messages) == ["keep", "recent", "saved"]
    await repo.delete_expired(expiration=20, threshold=2)
    assert await repo.find_by_keywords("expired") is None
    assert await repo.context_exists_by_keywords("active")


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["UPDATE", "DELETE"])
async def test_cleanup_defers_contexts_inserted_during_batch(sqlite_file, operation):
    from sqlalchemy import text

    from pallas.core.foundation.db.modules import Context

    repo = SqliteContextRepository()
    await repo.insert(Context.model_construct(keywords="old", time=1, trigger_count=1, clear_time=0))
    async with get_sqlite_session() as session:
        await session.execute(text(f"""
            CREATE TRIGGER add_context AFTER {operation} ON context WHEN OLD.keywords = 'old'
            BEGIN
                INSERT INTO context (keywords, keywords_hash, time, trigger_count, clear_time)
                VALUES ('new', 'new', 1, 1, 0);
            END
        """))
        await session.commit()
    if operation == "UPDATE":
        repo._CLEANUP_CHUNK = 1
        await repo.prune_answers(3, 50, 100)
    else:
        repo._DELETE_EXPIRED_CHUNK = 1
        await repo.delete_expired(50, 2)
    async with get_sqlite_session() as session:
        assert await session.scalar(text("SELECT clear_time FROM context WHERE keywords = 'new'")) == 0


@pytest.mark.asyncio
async def test_sqlite_job_claim_is_exclusive_for_concurrent_workers(sqlite_file) -> None:
    store = SqliteWorkJobStore()
    job = WorkJob.create(kind="sqlite_claim", payload={}, idempotency_key="one-claim")
    await store.enqueue(job)

    claims = await asyncio.gather(
        store.claim(owner="worker-a", lease_sec=30),
        store.claim(owner="worker-b", lease_sec=30),
    )

    winners = [claim for claim in claims if claim is not None]
    assert len(winners) == 1
    assert winners[0].id == job.id
    assert winners[0].attempts == 1


@pytest.mark.asyncio
async def test_sqlite_message_order_matches_postgres_for_null_message_ids(sqlite_file) -> None:
    repo = SqliteMessageRepository()
    messages = [
        Message.model_construct(
            group_id=1,
            user_id=1,
            bot_id=1,
            raw_message=str(message_id),
            is_plain_text=True,
            plain_text=str(message_id),
            keywords="",
            sender_name="synthetic",
            message_id=message_id,
            reply_to_message_id=None,
            suppressed_by_rage=False,
            time=100,
        )
        for message_id in (None, 20, 10)
    ]
    await repo.bulk_insert(messages)

    assert [message.message_id for message in await repo.list_group_messages_after(group_id=1, after_time=99)] == [
        10,
        20,
        None,
    ]
    assert [message.message_id for message in await repo.find_recent_in_group(group_id=1, limit=2)] == [20, None]
    assert [message.message_id for message in await repo.find_recent_in_group(group_id=1, limit=3)] == [10, 20, None]
    assert [message.message_id for message in await repo.find_recent_distinct_in_group(group_id=1, limit=2)] == [
        10,
        20,
    ]
    assert [message.message_id for message in await repo.find_recent_distinct_in_group(group_id=1, limit=3)] == [
        None,
        10,
        20,
    ]


@pytest.mark.asyncio
async def test_sqlite_interrupted_bootstrap_rolls_back_and_can_retry(tmp_path, monkeypatch) -> None:
    from pallas.core.foundation.db.repository_pg.schema import Base

    path = tmp_path / "interrupted.sqlite3"
    create_all = Base.metadata.create_all

    def interrupt_after_first_table(connection, **kwargs):
        Base.metadata.sorted_tables[0].create(connection, checkfirst=False)
        raise RuntimeError("simulated interrupted bootstrap")

    monkeypatch.setattr(Base.metadata, "create_all", interrupt_after_first_table)
    with pytest.raises(RuntimeError, match="simulated interrupted bootstrap"):
        await init_sqlite_storage(path)

    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA application_id").fetchone()[0] != 0
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 0
        assert (
            connection.execute("SELECT name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' LIMIT 1").fetchone()
            is None
        )

    monkeypatch.setattr(Base.metadata, "create_all", create_all)
    await init_sqlite_storage(path)
    try:
        with sqlite3.connect(path) as connection:
            assert connection.execute("PRAGMA user_version").fetchone()[0] == 6
    finally:
        await dispose_sqlite_storage()


@pytest.mark.asyncio
async def test_sqlite_migrates_v2_database_to_sticker_library_schema(tmp_path) -> None:
    path = tmp_path / "migrate-v2.sqlite3"
    await init_sqlite_storage(path)
    await dispose_sqlite_storage()
    with sqlite3.connect(path) as connection:
        connection.execute("DROP TABLE sticker_library")
        connection.execute("ALTER TABLE message DROP COLUMN scrub_blocked")
        connection.execute("DROP INDEX uq_message_event")
        connection.execute("CREATE UNIQUE INDEX uq_message_group_bot_message_id ON message(group_id, bot_id, message_id)")
        connection.execute("ALTER TABLE llm_memory_entry DROP COLUMN subject_user_id")
        connection.execute("PRAGMA user_version = 2")

    await init_sqlite_storage(path)
    try:
        with sqlite3.connect(path) as connection:
            assert connection.execute("PRAGMA user_version").fetchone()[0] == 6
            assert not any(row[1] == "uq_message_group_bot_message_id" for row in connection.execute("PRAGMA index_list(message)"))
            connection.execute("SELECT subject_user_id FROM llm_memory_entry")
            connection.execute("SELECT scrub_blocked FROM message")
            assert (
                connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sticker_library'"
                ).fetchone()
                is not None
            )
    finally:
        await dispose_sqlite_storage()


@pytest.mark.asyncio
async def test_sqlite_rejects_schema_version_without_migration(tmp_path) -> None:
    path = tmp_path / "wrong-version.sqlite3"
    await init_sqlite_storage(path)
    await dispose_sqlite_storage()

    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA user_version = 7")

    with pytest.raises(RuntimeError, match="newer than supported"):
        await init_sqlite_storage(path)

    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 7
        assert (
            connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' LIMIT 1"
            ).fetchone()
            is not None
        )


@pytest.mark.asyncio
async def test_sqlite_schema_v1_is_rejected_without_migration(tmp_path) -> None:
    path = tmp_path / "legacy.sqlite3"
    await init_sqlite_storage(path)
    await dispose_sqlite_storage()
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA user_version = 1")

    with pytest.raises(RuntimeError, match="has no migration"):
        await init_sqlite_storage(path)

    await dispose_sqlite_storage()


@pytest.mark.asyncio
async def test_sqlite_rejects_unversioned_existing_schema_without_migration(tmp_path) -> None:
    path = tmp_path / "unversioned.sqlite3"
    await init_sqlite_storage(path)
    await dispose_sqlite_storage()

    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA user_version = 0")

    with pytest.raises(RuntimeError, match="incomplete schema bootstrap"):
        await init_sqlite_storage(path)

    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 0
        assert (
            connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' LIMIT 1"
            ).fetchone()
            is not None
        )


@pytest.mark.asyncio
async def test_sqlite_rejects_schema_drift_without_recreating_tables(tmp_path) -> None:
    from pallas.core.foundation.db.repository_pg.schema import Base

    path = tmp_path / "schema-drift.sqlite3"
    await init_sqlite_storage(path)
    await dispose_sqlite_storage()
    table_name = Base.metadata.sorted_tables[0].name

    with sqlite3.connect(path) as connection:
        connection.execute(f'DROP TABLE "{table_name}"')

    with pytest.raises(RuntimeError, match="refusing startup without an explicit migration"):
        await init_sqlite_storage(path)

    with sqlite3.connect(path) as connection:
        assert (
            connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (table_name,),
            ).fetchone()
            is None
        )


@pytest.mark.parametrize(
    ("table_name", "missing_constraint"),
    [
        ("context", "primary_key"),
        ("context", "unique"),
        ("context_answer", "unique"),
        ("schema_migrations", "autoincrement"),
    ],
)
@pytest.mark.asyncio
async def test_sqlite_rejects_schema_missing_primary_or_unique_constraints(
    tmp_path,
    table_name: str,
    missing_constraint: str,
) -> None:
    from sqlalchemy.dialects.sqlite import dialect
    from sqlalchemy.schema import CreateTable

    from pallas.core.foundation.db.repository_pg.schema import Base

    path = tmp_path / f"missing-{missing_constraint}.sqlite3"
    await init_sqlite_storage(path)
    await dispose_sqlite_storage()
    table = Base.metadata.tables[table_name]
    ddl = str(CreateTable(table).compile(dialect=dialect()))
    if missing_constraint == "primary_key":
        ddl = ddl.replace("id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT", "id INTEGER NOT NULL CHECK (id >= 0)")
    elif missing_constraint == "autoincrement":
        ddl = ddl.replace(" AUTOINCREMENT", "")
    elif table_name == "context_answer":
        ddl = ddl.replace(
            "CONSTRAINT uq_context_answer_ctx_group_kw UNIQUE (context_id, group_id, keywords_hash)",
            "CHECK (count >= 0)",
        )
    else:
        ddl = ddl.replace("UNIQUE (keywords_hash)", "CHECK (length(keywords_hash) > 0)")
    assert ddl != str(CreateTable(table).compile(dialect=dialect()))

    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.execute("CREATE TABLE preserved_data (value TEXT)")
        connection.execute("INSERT INTO preserved_data VALUES ('keep-me')")
        connection.execute(f'DROP TABLE "{table_name}"')
        connection.execute(ddl)
        if missing_constraint == "autoincrement":
            ddl_without_autoincrement = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
                (table_name,),
            ).fetchone()[0]
            assert "AUTOINCREMENT" not in ddl_without_autoincrement.upper()

    try:
        with pytest.raises(RuntimeError, match="refusing startup without an explicit migration"):
            await init_sqlite_storage(path)
    finally:
        await dispose_sqlite_storage()

    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT value FROM preserved_data").fetchone() == ("keep-me",)
        if missing_constraint == "primary_key":
            columns = connection.execute(f'PRAGMA table_info("{table_name}")').fetchall()
            assert next(column for column in columns if column[1] == "id")[5] == 0
        elif missing_constraint == "autoincrement":
            ddl_without_autoincrement = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
                (table_name,),
            ).fetchone()[0]
            assert "AUTOINCREMENT" not in ddl_without_autoincrement.upper()
        else:
            indexes = connection.execute(f'PRAGMA index_list("{table_name}")').fetchall()
            assert not [index for index in indexes if index[2]]


@pytest.mark.parametrize(
    "defect",
    ["partial_unique", "foreign_key", "not_null", "text_primary_key_not_null", "autoincrement"],
)
@pytest.mark.asyncio
async def test_sqlite_file_validator_rejects_incomplete_real_schema(sqlite_file, defect: str) -> None:
    from sqlalchemy.dialects.sqlite import dialect
    from sqlalchemy.schema import CreateTable

    from pallas.core.foundation.db.repository_pg.schema import Base

    await dispose_sqlite_storage()
    assert validate_sqlite_database_file(sqlite_file) == sqlite_file.resolve()
    with sqlite3.connect(sqlite_file) as connection:
        connection.execute("PRAGMA foreign_keys = OFF")
        if defect == "partial_unique":
            connection.execute("DROP INDEX uq_message_event")
            connection.execute(
                "CREATE UNIQUE INDEX uq_message_event "
                "ON message (group_id, bot_id, message_id, time, user_id) WHERE message_id > 0"
            )
            connection.execute(
                """
                INSERT INTO message (
                    group_id, user_id, bot_id, raw_message, is_plain_text, plain_text, keywords,
                    sender_name, message_id, reply_to_message_id, suppressed_by_rage, time
                ) VALUES (1, 2, 3, 'partial-index', 1, '', '', '', 0, NULL, 0, 1)
                """
            )
            connection.execute(
                """
                INSERT INTO message (
                    group_id, user_id, bot_id, raw_message, is_plain_text, plain_text, keywords,
                    sender_name, message_id, reply_to_message_id, suppressed_by_rage, time
                ) VALUES (1, 4, 3, 'partial-index-duplicate', 1, '', '', '', 0, NULL, 0, 1)
                """
            )
        elif defect == "foreign_key":
            connection.execute("DROP TABLE context_answer_message")
            connection.execute(
                """
                CREATE TABLE context_answer_message (
                    id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
                    answer_id BIGINT NOT NULL,
                    message TEXT NOT NULL
                )
                """
            )
            connection.execute("INSERT INTO context_answer_message (answer_id, message) VALUES (999999, 'orphan')")
        elif defect == "text_primary_key_not_null":
            table = Base.metadata.tables["sticker_label"]
            ddl = str(CreateTable(table).compile(dialect=dialect()))
            assert "content_hash TEXT NOT NULL" in ddl
            connection.execute("DROP TABLE sticker_label")
            connection.execute(ddl.replace("content_hash TEXT NOT NULL", "content_hash TEXT", 1))
            connection.execute(
                """
                INSERT INTO sticker_label (content_hash, is_sticker, confidence, prompt_version, labeled_at, label_json)
                VALUES (NULL, 1, 1.0, 1, 1, '{}')
                """
            )
        elif defect == "autoincrement":
            table = Base.metadata.tables["schema_migrations"]
            ddl = str(CreateTable(table).compile(dialect=dialect()))
            assert "AUTOINCREMENT" in ddl.upper()
            connection.execute("DROP TABLE schema_migrations")
            connection.execute(ddl.replace(" AUTOINCREMENT", ""))
        else:
            table = Base.metadata.tables["context"]
            ddl = str(CreateTable(table).compile(dialect=dialect()))
            assert "keywords TEXT NOT NULL" in ddl
            connection.execute("DROP TABLE context")
            connection.execute(ddl.replace("keywords TEXT NOT NULL", "keywords TEXT", 1))
            connection.execute(
                """
                INSERT INTO context (id, keywords, keywords_hash, time, trigger_count, clear_time)
                VALUES (1, NULL, 'nullable-keywords', 1, 1, 0)
                """
            )

    with pytest.raises(RuntimeError, match="schema version .* is incomplete"):
        validate_sqlite_database_file(sqlite_file)

    with sqlite3.connect(sqlite_file) as connection:
        if defect == "partial_unique":
            assert connection.execute("SELECT COUNT(*) FROM message WHERE message_id = 0").fetchone()[0] == 2
        elif defect == "foreign_key":
            assert connection.execute(
                "SELECT message FROM context_answer_message WHERE answer_id = 999999"
            ).fetchone() == ("orphan",)
        elif defect == "text_primary_key_not_null":
            assert connection.execute("SELECT content_hash FROM sticker_label").fetchone() == (None,)
        elif defect == "autoincrement":
            ddl = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations'"
            ).fetchone()[0]
            assert "AUTOINCREMENT" not in ddl.upper()
        else:
            assert connection.execute(
                "SELECT keywords FROM context WHERE keywords_hash = 'nullable-keywords'"
            ).fetchone() == (None,)


def test_sqlite_rowid_primary_key_exception_excludes_other_primary_keys(tmp_path) -> None:
    from sqlalchemy import create_engine
    from sqlalchemy.engine import URL

    from pallas.core.foundation.db.sqlite_storage import _sqlite_rowid_alias_primary_key_columns

    path = tmp_path / "primary-keys.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.executescript(
            """
            CREATE TABLE rowid_alias (id INTEGER PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE text_primary_key (id TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE composite_primary_key (number INTEGER, name TEXT, PRIMARY KEY(number, name));
            CREATE TABLE integer_primary_key_desc (id INTEGER PRIMARY KEY DESC, value TEXT);
            CREATE TABLE integer_without_rowid (id INTEGER PRIMARY KEY, value TEXT) WITHOUT ROWID;
            """
        )

    engine = create_engine(URL.create("sqlite", database=str(path)))
    try:
        with engine.connect() as connection:
            assert _sqlite_rowid_alias_primary_key_columns(connection, "rowid_alias") == {"id"}
            assert _sqlite_rowid_alias_primary_key_columns(connection, "text_primary_key") == set()
            assert _sqlite_rowid_alias_primary_key_columns(connection, "composite_primary_key") == set()
            assert _sqlite_rowid_alias_primary_key_columns(connection, "integer_primary_key_desc") == set()
            assert _sqlite_rowid_alias_primary_key_columns(connection, "integer_without_rowid") == set()
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_sqlite_refuses_to_adopt_an_unrecognized_database(tmp_path) -> None:
    path = tmp_path / "existing.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE private_data (value TEXT)")
        connection.execute("INSERT INTO private_data VALUES ('preserve-me')")

    with pytest.raises(RuntimeError, match="not a Pallas"):
        await init_sqlite_storage(path)

    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT value FROM private_data").fetchone() == ("preserve-me",)


@pytest.mark.asyncio
async def test_sqlite_refuses_to_adopt_an_existing_empty_database(tmp_path) -> None:
    path = tmp_path / "empty.sqlite3"
    with sqlite3.connect(path):
        pass
    original_size = path.stat().st_size

    with pytest.raises(RuntimeError, match="Stop all Pallas processes"):
        await init_sqlite_storage(path)

    assert path.stat().st_size == original_size
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA application_id").fetchone()[0] == 0
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 0


def test_sqlite_storage_imports_without_fcntl_and_simulates_windows_lock(tmp_path) -> None:
    worker = """
import importlib.abc
import sys
import types
from pathlib import Path

class BlockFcntl(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname == "fcntl":
            raise ModuleNotFoundError("fcntl disabled for this test")

sys.modules.pop("fcntl", None)
sys.meta_path.insert(0, BlockFcntl())

from pallas.core.foundation import fs_lock
fs_lock.sys = types.SimpleNamespace(platform="win32")
calls = []
fs_lock._acquire_win32_lock = lambda fd: calls.append("acquire")
fs_lock._release_win32_lock = lambda fd: calls.append("release")

from pallas.core.foundation.db.sqlite_storage import _prepare_sqlite_file

database = Path(sys.argv[1])
assert _prepare_sqlite_file(database) == database.resolve()
assert calls == ["acquire", "release"]
"""
    repository_root = Path(__file__).resolve().parents[3]
    result = subprocess.run(
        [sys.executable, "-c", worker, str(tmp_path / "simulated-windows.sqlite3")],
        cwd=repository_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_sqlite_database_path_is_a_real_file_under_project_data(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr("pallas.core.foundation.db.sqlite_storage.PROJECT_ROOT", tmp_path)
    assert sqlite_database_path() == (tmp_path / "data" / "pallas.sqlite3").resolve()


@pytest.mark.asyncio
async def test_sqlite_refuses_symlink_database_path(tmp_path) -> None:
    target = tmp_path / "existing.sqlite3"
    target.touch()
    link = tmp_path / "pallas.sqlite3"
    link.symlink_to(target)

    with pytest.raises(RuntimeError, match="symlink"):
        await init_sqlite_storage(link)

    assert target.stat().st_size == 0


@pytest.mark.asyncio
async def test_sqlite_concurrent_init_serializes_global_engine(tmp_path, monkeypatch) -> None:
    import pallas.core.foundation.db.sqlite_storage as storage

    monkeypatch.setattr(storage, "_lifecycle_lock", asyncio.Lock())
    first_path = tmp_path / "first.sqlite3"
    second_path = tmp_path / "second.sqlite3"
    first_entered = threading.Event()
    release_first = threading.Event()
    second_entered = threading.Event()
    prepare = storage._prepare_sqlite_file

    def delayed_prepare(path):
        resolved = Path(path).resolve()
        if resolved == first_path.resolve():
            first_entered.set()
            if not release_first.wait(5):
                raise TimeoutError("test did not release the first SQLite initializer")
        elif resolved == second_path.resolve():
            second_entered.set()
        return prepare(path)

    monkeypatch.setattr(storage, "_prepare_sqlite_file", delayed_prepare)
    first_task = asyncio.create_task(storage.init_sqlite_storage(first_path))
    second_task = None
    try:
        assert await asyncio.to_thread(first_entered.wait, 5)
        second_task = asyncio.create_task(storage.init_sqlite_storage(second_path))
        second_entered_early = await asyncio.to_thread(second_entered.wait, 0.2)
    finally:
        release_first.set()

    assert second_task is not None
    results = await asyncio.gather(first_task, second_task, return_exceptions=True)
    final_database_path = storage.sqlite_engine().url.database
    await storage.dispose_sqlite_storage()
    assert not second_entered_early
    assert all(not isinstance(result, BaseException) for result in results), results
    assert final_database_path == str(second_path.resolve())


def test_sqlite_cross_process_init_refuses_a_second_active_runtime(tmp_path) -> None:
    worker = """
import os
import sqlite3
import sys
import time
from pathlib import Path

import asyncio
import pallas.core.foundation.db.sqlite_storage as storage

os.environ["PALLAS_BOT_ROLE"] = "unified"
database = Path(sys.argv[1])
control = Path(sys.argv[2])
role = sys.argv[3]
original_validate = storage._validate_sqlite_file

def validate(path):
    if role == "second":
        (control / "second-preflight").touch()
    original_validate(path)
    if role == "first":
        sqlite3.connect(path).close()
        (control / "first-paused").touch()
        deadline = time.monotonic() + 10
        while not (control / "release-first").exists():
            if time.monotonic() >= deadline:
                raise TimeoutError("test did not release the first initializer")
            time.sleep(0.01)

storage._validate_sqlite_file = validate
(control / f"{role}-started").touch()

async def main():
    await storage.init_sqlite_storage(database)
    await storage.dispose_sqlite_storage()

asyncio.run(main())
"""
    database = tmp_path / "concurrent.sqlite3"
    control = tmp_path / "control"
    control.mkdir()
    repository_root = Path(__file__).resolve().parents[3]

    def start_worker(role: str) -> subprocess.Popen:
        return subprocess.Popen(
            [sys.executable, "-c", worker, str(database), str(control), role],
            cwd=repository_root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def wait_for_file(path: Path, timeout: float = 10) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if path.exists():
                return True
            time.sleep(0.01)
        return path.exists()

    first = start_worker("first")
    second = None
    try:
        assert wait_for_file(control / "first-paused")
        second = start_worker("second")
        assert wait_for_file(control / "second-started")
        raced_preflight = wait_for_file(control / "second-preflight", timeout=1)
    finally:
        (control / "release-first").touch()
        for process in (first, second):
            if process is None:
                continue
            try:
                process.communicate(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()

    first_output = first.communicate()
    second_output = second.communicate() if second is not None else ("", "")
    assert not raced_preflight, "second process entered preflight before the first marked the database"
    assert first.returncode == 0, first_output
    assert second is not None
    assert second.returncode != 0, second_output
    assert "active [bot] runtime" in second_output[1]
    with sqlite3.connect(database) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 6


def test_sqlite_bot_and_work_runtimes_coexist_across_processes(tmp_path) -> None:
    worker = """
import asyncio
import os
import sys
from pallas.core.foundation.db.sqlite_storage import dispose_sqlite_storage, init_sqlite_storage

os.environ["PALLAS_BOT_ROLE"] = sys.argv[2]

async def main():
    await init_sqlite_storage(sys.argv[1])
    print(sys.argv[2] + "-ready", flush=True)
    await asyncio.to_thread(sys.stdin.readline)
    await dispose_sqlite_storage()

asyncio.run(main())
"""
    database = tmp_path / "bot-work.sqlite3"
    processes: list[subprocess.Popen] = []
    repository_root = Path(__file__).resolve().parents[3]

    try:
        for role in ("unified", "work"):
            process = subprocess.Popen(
                [sys.executable, "-u", "-c", worker, str(database), role],
                cwd=repository_root,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            processes.append(process)
            assert process.stdout is not None
            ready, _, _ = io_select.select([process.stdout], [], [], 15)
            if not ready:
                _, stderr = process.communicate(timeout=15)
                pytest.fail(f"{role} process did not initialize SQLite: {stderr}")
            output = process.stdout.readline().strip()
            if output != f"{role}-ready":
                _, stderr = process.communicate(timeout=15)
                pytest.fail(f"{role} process exited before becoming ready: {output}\n{stderr}")
    finally:
        for process in processes:
            if process.poll() is None:
                assert process.stdin is not None
                process.stdin.write("stop\n")
                process.stdin.flush()
        outputs = [process.communicate(timeout=15) for process in processes]

    for process, output in zip(processes, outputs, strict=True):
        assert process.returncode == 0, output
    assert database.is_file()


async def test_registered_sqlite_backend_initializes_and_restarts_with_real_file(tmp_path, monkeypatch) -> None:
    from pallas.core.foundation import db
    from pallas.core.foundation.db import runtime, sqlite_storage

    monkeypatch.setattr(db, "get_db_backend", lambda: "sqlite")
    monkeypatch.setattr(sqlite_storage, "PROJECT_ROOT", tmp_path)
    await db.init_sqlite_db()
    try:
        assert db.runtime_storage_ready() is True
        config_repo = db.make_bot_config_repository()
        _, created = await config_repo.get_or_create(3023094357, admins=[3023094357])
        assert created is True
    finally:
        await dispose_sqlite_storage()

    await db.init_sqlite_db()
    try:
        config = await db.make_bot_config_repository().get(3023094357, ignore_cache=True)
        assert config is not None
        assert config.admins == [3023094357]
        monkeypatch.setattr(runtime, "get_db_backend", lambda: "sqlite")
        assert runtime.require_supported_db_backend("sqlite") == "sqlite"
    finally:
        await dispose_sqlite_storage()


def test_registered_sqlite_runtime_persists_across_process_restart(tmp_path) -> None:
    database = tmp_path / "data" / "pallas.sqlite3"
    worker = """
import asyncio
import sys
from pathlib import Path

from pallas.core.foundation import db
import pallas.core.foundation.db.sqlite_storage as storage

database = Path(sys.argv[1])
storage.PROJECT_ROOT = database.parent.parent

async def main():
    await db.init_sqlite_db()
    try:
        repository = db.make_bot_config_repository()
        if sys.argv[2] == "write":
            _, created = await repository.get_or_create(3023094357, admins=[3023094357])
            assert created
        else:
            config = await repository.get(3023094357, ignore_cache=True)
            assert config is not None and config.admins == [3023094357]
        assert db.runtime_storage_ready()
    finally:
        await storage.dispose_sqlite_storage()

asyncio.run(main())
"""
    repository_root = Path(__file__).resolve().parents[3]
    env = {**os.environ, "DB_BACKEND": "sqlite"}

    for mode in ("write", "read"):
        result = subprocess.run(
            [sys.executable, "-c", worker, str(database), mode],
            cwd=repository_root,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr

from __future__ import annotations

from contextlib import asynccontextmanager

import pytest
from sqlalchemy import create_engine, inspect
from sqlalchemy.dialects.postgresql import dialect as postgresql_dialect
from sqlalchemy.orm import Session

from pallas.core.foundation.db.repository_pg import Base
from pallas.core.foundation.db.sticker_library_repository import StickerLibraryRepository


def test_repository_can_be_constructed_without_initializing_database() -> None:
    assert StickerLibraryRepository() is not None


def test_postgresql_upsert_statement_updates_conflicting_content_hash() -> None:
    record = {
        "content_hash": "a" * 64,
        "source": "manual",
        "created_at": 1,
        "updated_at": 2,
        "use_count": 3,
        "last_used_at": 4,
        "last_group_id": 5,
        "source_group_id": 6,
        "source_user_id": 7,
        "enabled": True,
        "label_json": {"caption": "猫猫"},
    }

    statement = StickerLibraryRepository.upsert_statement(record, dialect_name="postgresql")

    sql = str(statement.compile(dialect=postgresql_dialect()))
    assert "ON CONFLICT (content_hash) DO UPDATE" in sql
    assert "label_json = excluded.label_json" in sql
    assert "use_count = excluded.use_count" in sql


class AsyncSqliteSession:
    def __init__(self, session: Session) -> None:
        self._session = session
        self.bind = session.bind

    async def get(self, *args, **kwargs):
        return self._session.get(*args, **kwargs)

    async def execute(self, *args, **kwargs):
        return self._session.execute(*args, **kwargs)

    def get_bind(self):
        return self._session.get_bind()

    async def commit(self) -> None:
        self._session.commit()


@asynccontextmanager
async def sqlite_session_scope(engine):
    with Session(engine) as session:
        yield AsyncSqliteSession(session)


@pytest.fixture
def sqlite_repository():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    yield StickerLibraryRepository(lambda: sqlite_session_scope(engine)), engine
    engine.dispose()


@pytest.mark.asyncio
async def test_sqlite_repository_round_trips_metadata_without_media_fields(sqlite_repository) -> None:
    repository, engine = sqlite_repository
    record = {
        "content_hash": "c" * 64,
        "source": "manual",
        "created_at": 10,
        "updated_at": 10,
        "use_count": 0,
        "last_used_at": 0,
        "last_group_id": 0,
        "source_group_id": 1,
        "source_user_id": 2,
        "enabled": True,
        "label_json": {"caption": "猫猫", "emotions": ["开心"]},
    }

    await repository.upsert(record)

    assert await repository.get(record["content_hash"]) == record
    assert await repository.list_all() == [record]
    assert await repository.count() == 1
    columns = {column["name"] for column in inspect(engine).get_columns("sticker_library")}
    assert {"image", "image_bytes", "blob_data", "cq_code"}.isdisjoint(columns)


@pytest.mark.asyncio
async def test_sqlite_repository_updates_label_marks_usage_and_removes(sqlite_repository) -> None:
    repository, _ = sqlite_repository
    content_hash = "d" * 64
    await repository.upsert({
        "content_hash": content_hash,
        "source": "auto",
        "created_at": 10,
        "updated_at": 10,
        "enabled": True,
        "label_json": None,
    })

    assert await repository.update_label(content_hash, {"caption": "新标签"}) is True
    assert await repository.mark_used(content_hash, group_id=9, user_id=8, now=100) is True
    record = await repository.get(content_hash)
    assert record is not None
    assert record["label_json"] == {"caption": "新标签"}
    assert record["use_count"] == 1
    assert record["last_used_at"] == 100
    assert record["last_group_id"] == 9
    assert await repository.remove(content_hash) is True
    assert await repository.get(content_hash) is None


@pytest.mark.asyncio
async def test_mongo_repository_matches_sticker_library_contract(beanie_fixture) -> None:
    from pallas.core.foundation.db.modules import StickerLibraryItem
    from pallas.core.foundation.db.repository_impl import MongoStickerLibraryRepository

    repository = MongoStickerLibraryRepository()
    content_hash = "e" * 64
    record = {
        "content_hash": content_hash,
        "source": "auto",
        "created_at": 10,
        "updated_at": 10,
        "use_count": 0,
        "last_used_at": 0,
        "last_group_id": 0,
        "source_group_id": 1,
        "source_user_id": 2,
        "enabled": True,
        "label_json": {"caption": "猫猫"},
    }

    await repository.upsert(record)

    assert await repository.get(content_hash) == record
    assert await repository.list_all() == [record]
    assert await repository.count() == 1
    assert await repository.update_label(content_hash, {"caption": "更新"}) is True
    assert await repository.mark_used(content_hash, group_id=7, now=20) is True
    updated = await repository.get(content_hash)
    assert updated is not None
    assert updated["label_json"] == {"caption": "更新"}
    assert updated["use_count"] == 1
    assert updated["last_group_id"] == 7
    raw = await StickerLibraryItem.get_pymongo_collection().find_one({"content_hash": content_hash})
    assert raw is not None
    assert {"image", "image_bytes", "blob_data", "cq_code"}.isdisjoint(raw)
    assert await repository.remove(content_hash) is True
    assert await repository.get(content_hash) is None


def test_sticker_library_repository_factory_selects_mongo(monkeypatch: pytest.MonkeyPatch) -> None:
    import pallas.core.foundation.db as db
    from pallas.core.foundation.db.repository_impl import MongoStickerLibraryRepository

    monkeypatch.setattr(db, "get_db_backend", lambda: "mongodb")

    assert isinstance(db.make_sticker_library_repository(), MongoStickerLibraryRepository)

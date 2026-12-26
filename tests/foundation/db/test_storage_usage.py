from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager, closing
from unittest.mock import AsyncMock, patch

import pytest
from pymongo.errors import OperationFailure

from pallas.core.foundation.db import storage_usage as usage


def test_sqlite_files_and_managed_table_indexes(tmp_path):
    path = tmp_path / "pallas.sqlite3"
    with closing(sqlite3.connect(path)) as connection:
        connection.executescript(
            """
            PRAGMA journal_mode=WAL;
            CREATE TABLE message(id INTEGER PRIMARY KEY, body TEXT);
            CREATE INDEX message_body ON message(body);
            CREATE TABLE llm_memory_entry(id INTEGER PRIMARY KEY, body TEXT);
            CREATE TABLE unrelated(id INTEGER PRIMARY KEY, body TEXT);
            INSERT INTO message(body) VALUES (hex(randomblob(15000)));
            INSERT INTO unrelated(body) VALUES (hex(randomblob(50000)));
            """
        )
        connection.commit()
        expected = dict(
            connection.execute(
                """
            SELECT s.tbl_name, SUM(d.pgsize)
            FROM dbstat d JOIN sqlite_schema s ON s.name = d.name
            WHERE s.type IN ('table', 'index') GROUP BY s.tbl_name
            """
            )
        )
        snapshot = usage.sqlite_storage_usage(path, ("message", "llm_memory_entry"))
        assert {row.name: row.size_bytes for row in snapshot.tables} == {
            name: expected[name] for name in ("message", "llm_memory_entry")
        }
        assert snapshot.tables_complete
        assert snapshot.known_table_bytes == expected["message"] + expected["llm_memory_entry"]
        assert snapshot.sqlite_files is not None
        assert snapshot.sqlite_files.wal_bytes > 0
        assert snapshot.total_bytes == sum(
            item.stat().st_size
            for item in (path, path.with_name(path.name + "-wal"), path.with_name(path.name + "-shm"))
        )
        assert snapshot.total_bytes > snapshot.known_table_bytes


def test_sqlite_unavailable_dbstat_preserves_file_total(tmp_path):
    path = tmp_path / "pallas.sqlite3"
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("CREATE TABLE message(id INTEGER PRIMARY KEY)")
        connection.commit()
    with patch.object(usage.sqlite3, "connect", side_effect=sqlite3.OperationalError("no dbstat")):
        snapshot = usage.sqlite_storage_usage(path, ("message",))
    assert snapshot.total_bytes == path.stat().st_size
    assert snapshot.known_table_bytes is None
    assert snapshot.tables[0].size_bytes is None
    assert not snapshot.tables_complete


@pytest.mark.asyncio
async def test_postgres_scopes_query_to_registered_tables(monkeypatch):
    from pallas.core.foundation.db import repository_pg

    names = usage.managed_sql_tables()
    assert {"message", "llm_memory_entry", "sticker_library"}.issubset(names)
    session = AsyncMock()
    session.execute.return_value = [("message", 4096), ("llm_memory_entry", None), ("other", 888)]

    @asynccontextmanager
    async def session_factory(*, read_only=False):
        assert read_only
        yield session

    monkeypatch.setattr(repository_pg, "get_session", session_factory)
    sizes = await usage.postgres_object_sizes(("message", "llm_memory_entry"))
    assert sizes == {"message": 4096, "llm_memory_entry": None}
    statement, parameters = session.execute.await_args.args
    assert "pg_total_relation_size" in str(statement)
    assert parameters == {"names": ["message", "llm_memory_entry"]}
    snapshot = usage.collect_usage("postgresql", sizes)
    assert snapshot.total_bytes is None
    assert snapshot.known_table_bytes == 4096
    assert not snapshot.tables_complete


@pytest.mark.asyncio
async def test_mongo_collection_storage_counts_indexes_not_logical_bytes():
    async def command(command, name, **_kwargs):
        assert command == "collStats"
        if name == "message":
            return {"storageSize": 4096, "totalIndexSize": 1024, "size": 123456}
        if name == "llm_memory_entry":
            return {"totalSize": 2048, "size": 987654}
        if name == "missing":
            raise OperationFailure("missing", code=26)
        if name == "denied":
            raise OperationFailure("unauthorized", code=13)
        return {"size": 99}

    database = AsyncMock()
    database.command.side_effect = command
    sizes = await usage.mongo_object_sizes(database, ("message", "llm_memory_entry", "missing", "denied", "logical"))
    assert sizes == {"message": 5120, "llm_memory_entry": 2048, "missing": 0, "denied": None, "logical": None}
    assert {call.args[1] for call in database.command.await_args_list} == set(sizes)
    snapshot = usage.collect_usage("mongodb", sizes)
    assert snapshot.total_bytes is None
    assert snapshot.known_table_bytes == 7168
    assert not snapshot.tables_complete
    complete = usage.collect_usage("mongodb", {"message": 5120, "missing": 0})
    assert complete.total_bytes == 5120
    assert complete.tables_complete


def test_storage_route_cache_separate_from_overview_and_sanitizes_errors(monkeypatch, webui_modules):
    from fastapi import APIRouter, FastAPI
    from fastapi.testclient import TestClient

    from packages.pb_webui import console_read_cache
    from packages.pb_webui.config import Config
    from packages.pb_webui.db_api import register_db_router
    from pallas.core.foundation import db

    monkeypatch.setattr(db, "get_db_backend", lambda: "postgresql")
    loader = AsyncMock(return_value=usage.collect_usage("postgresql", {"message": 4096}))
    monkeypatch.setattr(usage, "database_storage_usage", loader)
    console_read_cache.clear_extended_read_cache()
    app = FastAPI()
    router = APIRouter()
    register_db_router(router, x="/api", plugin_config=Config())
    app.include_router(router)
    try:
        with TestClient(app) as client:
            first = client.get("/api/db/storage")
            assert first.status_code == 200, first.text
            assert first.json()["data"]["total_bytes"] == 4096
            assert client.get("/api/db/storage").json() == first.json()
            loader.assert_awaited_once()
            console_read_cache.clear_extended_read_cache()
            loader.side_effect = RuntimeError("postgresql://sensitive-password@host")
            errored = client.get("/api/db/storage")
            assert errored.status_code == 503
            assert "sensitive-password" not in errored.text
    finally:
        console_read_cache.clear_extended_read_cache()

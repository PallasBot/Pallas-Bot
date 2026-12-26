"""Read-only physical storage statistics for the current Bot database."""

from __future__ import annotations

import asyncio
import sqlite3
import stat
import time
from contextlib import closing
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, Field
from pymongo.errors import OperationFailure, PyMongoError
from sqlalchemy import text

from .runtime import get_db_backend

if TYPE_CHECKING:
    from pathlib import Path

_PROBE_TIMEOUT = 5.0
_SQLITE_STAT_TIMEOUT = 2.5


class DbStorageObject(BaseModel):
    name: str
    size_bytes: int | None = Field(ge=0)


class DbSqliteFiles(BaseModel):
    database_bytes: int = Field(ge=0)
    wal_bytes: int = Field(ge=0)
    shm_bytes: int = Field(ge=0)


class DbStorageUsage(BaseModel):
    backend: Literal["sqlite", "postgresql", "mongodb"]
    scope: Literal["sqlite_files", "managed_objects"]
    total_bytes: int | None = Field(ge=0)
    known_table_bytes: int | None = Field(ge=0)
    tables_complete: bool
    measured_at: float
    tables: list[DbStorageObject]
    sqlite_files: DbSqliteFiles | None = None


def normalize_size(value: object) -> int | None:
    return int(value) if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def collect_usage(
    backend: Literal["sqlite", "postgresql", "mongodb"],
    sizes: dict[str, int | None],
    *,
    sqlite_files: DbSqliteFiles | None = None,
) -> DbStorageUsage:
    tables = [DbStorageObject(name=name, size_bytes=size) for name, size in sorted(sizes.items())]
    known = [table.size_bytes for table in tables if table.size_bytes is not None]
    subtotal = sum(known) if known else None
    complete = bool(tables) and len(known) == len(tables)
    total = subtotal if complete else None
    if sqlite_files is not None:
        total = sqlite_files.database_bytes + sqlite_files.wal_bytes + sqlite_files.shm_bytes
    return DbStorageUsage(
        backend=backend,
        scope="sqlite_files" if backend == "sqlite" else "managed_objects",
        total_bytes=total,
        known_table_bytes=subtotal,
        tables_complete=complete,
        measured_at=time.time(),
        tables=tables,
        sqlite_files=sqlite_files,
    )


def managed_sql_tables() -> tuple[str, ...]:
    from .repository_pg.schema import Base

    return tuple(sorted(table.name for table in Base.metadata.tables.values()))


async def postgres_object_sizes(names: tuple[str, ...]) -> dict[str, int | None]:
    from .repository_pg import get_session

    sizes: dict[str, int | None] = dict.fromkeys(names)
    async with asyncio.timeout(_PROBE_TIMEOUT), get_session(read_only=True) as session:
        rows = await session.execute(
            text(
                """
                SELECT target.name,
                       CASE WHEN c.relkind = 'r' THEN pg_total_relation_size(c.oid) END AS size_bytes
                FROM unnest(CAST(:names AS text[])) AS target(name)
                LEFT JOIN pg_class AS c ON c.oid = to_regclass(target.name)
                """
            ),
            {"names": list(names)},
        )
        for name, size in rows:
            if name in sizes:
                sizes[name] = normalize_size(size)
    return sizes


async def mongo_collection_size(database, name: str) -> int | None:
    try:
        async with asyncio.timeout(2.0):
            stats = await database.command("collStats", name, scale=1, maxTimeMS=1500)
    except OperationFailure as exc:
        return 0 if exc.code == 26 else None  # NamespaceNotFound
    except (PyMongoError, TimeoutError):
        return None
    total = normalize_size(stats.get("totalSize"))
    if total is not None:
        return total
    data = normalize_size(stats.get("storageSize"))
    indexes = normalize_size(stats.get("totalIndexSize"))
    return data + indexes if data is not None and indexes is not None else None


async def mongo_object_sizes(database, names: tuple[str, ...]) -> dict[str, int | None]:
    sizes: dict[str, int | None] = dict.fromkeys(names)
    limit = asyncio.Semaphore(4)

    async def probe(name: str) -> None:
        async with limit:
            sizes[name] = await mongo_collection_size(database, name)

    # Keep completed results if the overall budget expires; unsampled objects remain unknown.
    try:
        async with asyncio.timeout(_PROBE_TIMEOUT):
            await asyncio.gather(*(probe(name) for name in names))
    except TimeoutError:
        pass
    return sizes


def sqlite_regular_file_size(path: Path, *, optional: bool = False) -> int:
    try:
        info = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        if optional:
            return 0
        raise
    if not stat.S_ISREG(info.st_mode):
        raise OSError("SQLite storage component is not a regular file")
    return info.st_size


def sqlite_storage_usage(path: Path, names: tuple[str, ...]) -> DbStorageUsage:
    sqlite_regular_file_size(path)
    sizes: dict[str, int | None] = dict.fromkeys(names)
    # Use an independent read-only connection and a progress deadline: dbstat
    # is optional in SQLite builds and can visit many pages on large databases.
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.5)) as connection:
            deadline = time.monotonic() + _SQLITE_STAT_TIMEOUT
            connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            placeholders = ",".join("?" for _ in names)
            rows = connection.execute(
                f"""
                SELECT s.tbl_name, SUM(d.pgsize)
                FROM dbstat AS d JOIN main.sqlite_schema AS s ON s.name = d.name
                WHERE d.aggregate = 1 AND s.type IN ('table', 'index')
                    AND s.tbl_name IN ({placeholders})
                GROUP BY s.tbl_name
                """,
                names,
            ).fetchall()
            for name, size in rows:
                sizes[name] = normalize_size(size)
    except sqlite3.Error:
        # The database file total remains available even without table statistics.
        pass
    files = DbSqliteFiles(
        database_bytes=sqlite_regular_file_size(path),
        wal_bytes=sqlite_regular_file_size(path.with_name(path.name + "-wal"), optional=True),
        shm_bytes=sqlite_regular_file_size(path.with_name(path.name + "-shm"), optional=True),
    )
    return collect_usage("sqlite", sizes, sqlite_files=files)


async def database_storage_usage() -> DbStorageUsage:
    backend = get_db_backend()
    if backend == "sqlite":
        from .sqlite_storage import is_sqlite_initialized, sqlite_database_path

        if not is_sqlite_initialized():
            raise RuntimeError("SQLite storage is not initialized")
        return await asyncio.to_thread(sqlite_storage_usage, sqlite_database_path(), managed_sql_tables())
    if backend == "postgresql":
        return collect_usage("postgresql", await postgres_object_sizes(managed_sql_tables()))
    if backend == "mongodb":
        from . import MONGO_DOCUMENT_MODELS, BotConfigModule

        database = BotConfigModule.get_pymongo_collection().database
        names = tuple(sorted({model.get_pymongo_collection().name for model in MONGO_DOCUMENT_MODELS}))
        return collect_usage("mongodb", await mongo_object_sizes(database, names))
    raise RuntimeError("unsupported database backend")

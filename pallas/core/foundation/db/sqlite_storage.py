"""SQLite engine for explicitly configured single-host runtimes."""

from __future__ import annotations

import asyncio
import os
import sqlite3
from contextlib import ExitStack, asynccontextmanager, contextmanager
from pathlib import Path

from sqlalchemy import URL, create_engine, event, inspect
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.schema import UniqueConstraint

from pallas.core.foundation.fs_lock import interprocess_file_lock, try_interprocess_file_lock
from pallas.core.foundation.paths import PROJECT_ROOT

_APPLICATION_ID = 0x50414C4C
_SCHEMA_VERSION = 6
_SQLITE_MIGRATIONS = frozenset({2, 3, 4, 5})
_SQLITE_RUNTIME_ROLES = ("bot", "work")
_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None
_database_path: Path | None = None
_runtime_lock_context = None
_runtime_role: str | None = None
_lifecycle_lock = asyncio.Lock()


def sqlite_database_path() -> Path:
    if _database_path is not None:
        return _database_path
    return PROJECT_ROOT / "data" / "pallas.sqlite3"


def sqlite_engine() -> AsyncEngine:
    if _engine is None:
        raise RuntimeError("SQLite storage is not initialized")
    return _engine


def is_sqlite_initialized() -> bool:
    return _session_factory is not None


def resolve_sqlite_requested_path(path: str | Path | None = None) -> tuple[Path, Path]:
    requested = Path(path).expanduser() if path is not None else PROJECT_ROOT / "data" / "pallas.sqlite3"
    if requested.is_symlink():
        raise RuntimeError("refusing to use a symlink as the Pallas SQLite database")
    return requested, requested.resolve()


def sqlite_process_role(role: str | None = None) -> str:
    selected = str(role if role is not None else os.environ.get("PALLAS_BOT_ROLE", "bot")).strip().lower()
    if selected in {"hub", "worker"}:
        raise RuntimeError("SQLite is single-host only and cannot start in shard mode")
    if selected == "work":
        return "work"
    if selected in {"", "bot", "unified"}:
        return "bot"
    raise RuntimeError(f"unsupported SQLite process role: {selected}")


def sqlite_runtime_lock_path(path: str | Path | None, role: str) -> Path:
    if role not in _SQLITE_RUNTIME_ROLES:
        raise ValueError(f"invalid SQLite runtime lock role: {role}")
    _, resolved = resolve_sqlite_requested_path(path)
    return resolved.with_name(f".{resolved.name}.runtime.{role}.lock")


@contextmanager
def sqlite_runtime_file_lock(path: str | Path, *, roles: tuple[str, ...] = _SQLITE_RUNTIME_ROLES):
    with ExitStack() as stack:
        for role in roles:
            acquired = stack.enter_context(try_interprocess_file_lock(sqlite_runtime_lock_path(path, role)))
            if not acquired:
                raise RuntimeError(f"refusing SQLite operation while an active [{role}] runtime is running")
        yield


def _acquire_sqlite_runtime_lock(path: str | Path, role: str):
    lock_context = sqlite_runtime_file_lock(path, roles=(role,))
    lock_context.__enter__()
    return lock_context


def _validate_sqlite_file(path: Path) -> None:
    if path.is_symlink():
        raise RuntimeError("refusing to initialize a symlink as the Pallas SQLite database")
    if not path.exists():
        return
    try:
        with sqlite3.connect(path) as connection:
            state = _validate_sqlite_identity(connection)
    except sqlite3.DatabaseError as exc:
        raise RuntimeError("existing file is not a Pallas SQLite database") from exc
    if state == "blank":
        raise RuntimeError(
            "refusing to adopt an existing unmarked SQLite database; it may be a user database or an interrupted "
            "Pallas bootstrap. Stop all Pallas processes, copy the database and any adjacent -wal/-shm files "
            "together, and inspect the copies. Only if confirmed to be bootstrap residue, move the originals "
            "aside without deleting them and retry; if ownership is uncertain, leave them untouched and use "
            "a different database path."
        )


def _validate_sqlite_identity(connection) -> str:
    execute = connection.exec_driver_sql if hasattr(connection, "exec_driver_sql") else connection.execute
    application_id = int(execute("PRAGMA application_id").fetchone()[0])
    version = int(execute("PRAGMA user_version").fetchone()[0])
    has_objects = execute("SELECT 1 FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' LIMIT 1").fetchone() is not None
    if application_id == 0 and version == 0 and not has_objects:
        return "blank"
    if application_id != _APPLICATION_ID:
        raise RuntimeError("refusing to adopt a database that is not a Pallas SQLite database")
    if version == 0:
        if has_objects:
            raise RuntimeError("Pallas SQLite database has an incomplete schema bootstrap")
        return "bootstrap"
    if version > _SCHEMA_VERSION:
        raise RuntimeError(f"SQLite schema version [{version}] is newer than supported [{_SCHEMA_VERSION}]")
    if not has_objects:
        raise RuntimeError("Pallas SQLite database has an incomplete schema")
    if version != _SCHEMA_VERSION:
        if version in _SQLITE_MIGRATIONS:
            return "migrate"
        raise RuntimeError(f"SQLite schema version [{version}] has no migration to [{_SCHEMA_VERSION}]")
    return "current"


def _migrate_sqlite_schema(connection) -> None:
    version = int(connection.exec_driver_sql("PRAGMA user_version").fetchone()[0])
    if version not in _SQLITE_MIGRATIONS:
        raise RuntimeError(f"unsupported SQLite migration from [{version}] to [{_SCHEMA_VERSION}]")
    from pallas.core.foundation.db.repository_pg.schema import StickerLibraryRow

    if version == 2:
        StickerLibraryRow.__table__.create(connection, checkfirst=True)
    if "scrub_blocked" not in {col["name"] for col in inspect(connection).get_columns("message")}:
        connection.exec_driver_sql("ALTER TABLE message ADD COLUMN scrub_blocked BOOLEAN")
    if "subject_user_id" not in {col["name"] for col in inspect(connection).get_columns("llm_memory_entry")}:
        connection.exec_driver_sql("ALTER TABLE llm_memory_entry ADD COLUMN subject_user_id BIGINT")
    connection.exec_driver_sql(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_message_event ON message (group_id, bot_id, message_id, time, user_id)"
    )
    connection.exec_driver_sql("DROP INDEX IF EXISTS uq_message_group_bot_message_id")
    connection.exec_driver_sql(f"PRAGMA user_version = {_SCHEMA_VERSION}")


def _sqlite_foreign_key_signature(local_columns, referred_schema, referred_table, referred_columns, options):
    options = options or {}

    def action(key):
        value = str(options.get(key) or "").strip().upper()
        return None if value in {"", "NO ACTION"} else value

    deferrable = bool(options.get("deferrable"))
    initially = str(options.get("initially") or "IMMEDIATE").strip().upper()
    return (
        tuple(local_columns or ()),
        referred_schema,
        referred_table,
        tuple(referred_columns or ()),
        action("ondelete"),
        action("onupdate"),
        deferrable,
        initially if deferrable else "IMMEDIATE",
    )


def _missing_sqlite_unique_constraints(inspector, table) -> list[str]:
    expected = {
        frozenset(column.name for column in constraint.columns)
        for constraint in table.constraints
        if isinstance(constraint, UniqueConstraint)
    }
    expected.update(frozenset(column.name for column in index.columns) for index in table.indexes if index.unique)
    actual = {
        frozenset(constraint.get("column_names") or ()) for constraint in inspector.get_unique_constraints(table.name)
    }
    actual.update(
        frozenset(index.get("column_names") or ())
        for index in inspector.get_indexes(table.name)
        if index.get("unique") and (index.get("dialect_options") or {}).get("sqlite_where") is None
    )
    return [f"{table.name} UNIQUE({', '.join(sorted(columns))})" for columns in expected - actual]


def _missing_sqlite_foreign_keys(inspector, table) -> list[str]:
    expected = {
        _sqlite_foreign_key_signature(
            [element.parent.name for element in constraint.elements],
            constraint.referred_table.schema,
            constraint.referred_table.name,
            [element.column.name for element in constraint.elements],
            {
                "ondelete": constraint.ondelete,
                "onupdate": constraint.onupdate,
                "deferrable": constraint.deferrable,
                "initially": constraint.initially,
            },
        )
        for constraint in table.foreign_key_constraints
    }
    actual = {
        _sqlite_foreign_key_signature(
            foreign_key.get("constrained_columns"),
            foreign_key.get("referred_schema"),
            foreign_key.get("referred_table"),
            foreign_key.get("referred_columns"),
            foreign_key.get("options"),
        )
        for foreign_key in inspector.get_foreign_keys(table.name)
    }
    missing = []
    for local_columns, referred_schema, referred_table, referred_columns, *_ in expected - actual:
        target = f"{referred_schema}.{referred_table}" if referred_schema else referred_table
        missing.append(
            f"{table.name} FOREIGN KEY({', '.join(local_columns)}) REFERENCES {target}({', '.join(referred_columns)})"
        )
    return missing


def _sqlite_rowid_alias_primary_key_columns(connection, table_name: str) -> set[str]:
    quoted_name = connection.dialect.identifier_preparer.quote(table_name)
    columns = connection.exec_driver_sql(f"PRAGMA table_info({quoted_name})").all()
    primary_key = [column for column in columns if column[5]]
    if len(primary_key) != 1 or str(primary_key[0][2]).strip().upper() != "INTEGER":
        return set()
    indexes = connection.exec_driver_sql(f"PRAGMA index_list({quoted_name})").all()
    if any(len(index) > 3 and index[3] == "pk" for index in indexes):
        return set()
    return {str(primary_key[0][1])}


def _validate_current_schema(connection) -> None:
    from pallas.core.foundation.db.repository_pg.schema import Base

    inspector = inspect(connection)
    existing_tables = set(inspector.get_table_names())
    missing = []
    for table in Base.metadata.sorted_tables:
        if table.name not in existing_tables:
            missing.append(table.name)
            continue
        actual_columns = {column["name"]: column for column in inspector.get_columns(table.name)}
        missing_columns = set(table.columns.keys()) - set(actual_columns)
        if missing_columns:
            missing.append(f"{table.name}({', '.join(sorted(missing_columns))})")
            continue

        expected_primary_key = tuple(column.name for column in table.primary_key.columns)
        actual_primary_key = tuple(inspector.get_pk_constraint(table.name).get("constrained_columns") or ())
        if expected_primary_key != actual_primary_key:
            missing.append(f"{table.name} PRIMARY KEY({', '.join(expected_primary_key)})")

        if table.dialect_kwargs.get("sqlite_autoincrement"):
            ddl = connection.exec_driver_sql(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
                (table.name,),
            ).scalar_one_or_none()
            if not ddl or "AUTOINCREMENT" not in ddl.upper():
                missing.append(f"{table.name} AUTOINCREMENT")

        # Only a true INTEGER PRIMARY KEY rowid alias gets SQLite's nullable-reflection exception.
        rowid_alias_columns = _sqlite_rowid_alias_primary_key_columns(connection, table.name)
        nullable_columns = {
            column.name for column in table.columns if not column.nullable and column.name not in rowid_alias_columns
        }
        nullable_columns.intersection_update(
            name for name, column in actual_columns.items() if column.get("nullable", True)
        )
        missing.extend(f"{table.name}.{name} NOT NULL" for name in sorted(nullable_columns))
        missing.extend(_missing_sqlite_unique_constraints(inspector, table))
        missing.extend(_missing_sqlite_foreign_keys(inspector, table))
    if missing:
        raise RuntimeError(
            f"SQLite schema version [{_SCHEMA_VERSION}] is incomplete; missing columns or constraints "
            f"{', '.join(missing)}; "
            "refusing startup without an explicit migration"
        )


def validate_sqlite_database_file(path: str | Path) -> Path:
    resolved = Path(path).expanduser().resolve()
    if Path(path).expanduser().is_symlink():
        raise RuntimeError("refusing to use a symlink as the Pallas SQLite database")
    if not resolved.is_file():
        raise FileNotFoundError(f"SQLite database does not exist: {resolved}")
    _validate_sqlite_file(resolved)
    engine = create_engine(URL.create("sqlite", database=str(resolved)), connect_args={"timeout": 5})
    try:
        with engine.connect() as connection:
            if _validate_sqlite_identity(connection) != "current":
                raise RuntimeError("SQLite database does not have the current Pallas schema")
            _validate_current_schema(connection)
    finally:
        engine.dispose()
    return resolved


def _prepare_sqlite_file(path: str | Path | None) -> Path:
    requested, resolved = resolve_sqlite_requested_path(path)
    resolved.parent.mkdir(parents=True, exist_ok=True)
    lock_path = resolved.with_name(f".{resolved.name}.init.lock")
    # Keep the lock file in place so concurrent initializers share the same inode.
    with interprocess_file_lock(lock_path):
        if requested.is_symlink():
            raise RuntimeError("refusing to initialize a symlink as the Pallas SQLite database")
        if requested.resolve() != resolved:
            raise RuntimeError("SQLite database path changed during initialization")
        _validate_sqlite_file(requested)
        with sqlite3.connect(resolved) as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA busy_timeout = 5000")
            connection.execute("BEGIN IMMEDIATE")
            try:
                state = _validate_sqlite_identity(connection)
                if state == "blank":
                    connection.execute(f"PRAGMA application_id = {_APPLICATION_ID}")
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
    return resolved


async def init_sqlite_storage(path: str | Path | None = None, *, role: str | None = None) -> None:
    """Initialize a fresh or current-version file; schema upgrades require an explicit migration."""
    selected_role = sqlite_process_role(role)
    async with _lifecycle_lock:
        await _init_sqlite_storage(path, selected_role)


async def _init_sqlite_storage(path: str | Path | None, role: str) -> None:
    global _database_path, _engine, _runtime_lock_context, _runtime_role, _session_factory

    requested, resolved = await asyncio.to_thread(resolve_sqlite_requested_path, path)
    if _session_factory is not None:
        if _database_path == resolved:
            if _runtime_role != role:
                raise RuntimeError(f"SQLite storage is already initialized for [{_runtime_role}] role")
            return
    runtime_lock_context = _acquire_sqlite_runtime_lock(resolved, role)

    engine = None
    try:
        resolved = await asyncio.to_thread(_prepare_sqlite_file, requested)
        engine = create_async_engine(
            URL.create("sqlite+aiosqlite", database=str(resolved)),
            connect_args={"timeout": 5},
        )

        @event.listens_for(engine.sync_engine, "connect")
        def configure_sqlite_connection(connection, _record) -> None:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 5000")

        from pallas.core.foundation.db.repository_pg.schema import Base

        async with engine.connect() as connection:
            await connection.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                state = await connection.run_sync(_validate_sqlite_identity)
                if state == "bootstrap":
                    await connection.run_sync(Base.metadata.create_all)
                    await connection.exec_driver_sql(f"PRAGMA user_version = {_SCHEMA_VERSION}")
                elif state == "migrate":
                    await connection.run_sync(_migrate_sqlite_schema)
                    await connection.run_sync(_validate_current_schema)
                elif state == "current":
                    await connection.run_sync(_validate_current_schema)
                else:
                    raise RuntimeError("SQLite database identity changed during initialization")
                await connection.commit()
            except BaseException:
                await connection.rollback()
                raise
    except BaseException:
        try:
            if engine is not None:
                await engine.dispose()
        finally:
            runtime_lock_context.__exit__(None, None, None)
        raise

    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    if _session_factory is not None:
        try:
            await _dispose_sqlite_storage()
        except BaseException:
            try:
                await engine.dispose()
            finally:
                runtime_lock_context.__exit__(None, None, None)
            raise
    _database_path = resolved
    _engine = engine
    _session_factory = session_factory
    _runtime_lock_context = runtime_lock_context
    _runtime_role = role


@asynccontextmanager
async def get_sqlite_session():
    if _session_factory is None:
        raise RuntimeError("SQLite storage is not initialized")
    session = _session_factory()
    try:
        yield session
    except BaseException:
        await session.rollback()
        raise
    finally:
        await session.close()


async def dispose_sqlite_storage() -> None:
    async with _lifecycle_lock:
        await _dispose_sqlite_storage()


async def _dispose_sqlite_storage() -> None:
    global _database_path, _engine, _runtime_lock_context, _runtime_role, _session_factory
    engine = _engine
    runtime_lock_context = _runtime_lock_context
    if engine is not None:
        await engine.dispose()
    _database_path = None
    _engine = None
    _session_factory = None
    _runtime_lock_context = None
    _runtime_role = None
    if runtime_lock_context is not None:
        runtime_lock_context.__exit__(None, None, None)

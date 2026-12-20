"""SQLite Bot/Group/User config repository."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert

from pallas.core.foundation.db.repository_pg.lifecycle import _strip_null_deep
from pallas.core.foundation.db.repository_pg.schema import BotConfigRow, GroupConfigRow, UserConfigRow
from pallas.core.foundation.db.sqlite_storage import get_sqlite_session

_CONFIG_TABLE_MAP: dict[str, tuple[type, str]] = {
    "bot_config": (BotConfigRow, "account"),
    "group_config": (GroupConfigRow, "group_id"),
    "user_config": (UserConfigRow, "user_id"),
}


class SqliteConfigRepository:
    def __init__(self, table: str, primary_key: str | None = None) -> None:
        try:
            self._row_class, self._pk_field = _CONFIG_TABLE_MAP[table]
        except KeyError as exc:
            raise ValueError(f"Unknown config table: {table}") from exc
        if primary_key is not None and primary_key != self._pk_field:
            raise ValueError(f"primary_key {primary_key!r} does not match {table}")

    def _validate_fields(self, fields: dict[str, Any]) -> None:
        unknown = fields.keys() - self._row_class.__table__.columns.keys()
        if unknown:
            raise ValueError(f"unknown config fields: {sorted(unknown)}")

    async def get(self, key_id: int, *, ignore_cache: bool = False) -> Any | None:
        async with get_sqlite_session() as session:
            row = (
                await session.execute(
                    select(self._row_class).where(getattr(self._row_class, self._pk_field) == int(key_id))
                )
            ).scalar_one_or_none()
            if row is not None:
                session.expunge(row)
            return row

    async def list_scrub_extras(self) -> list[Any]:
        key = getattr(self._row_class, self._pk_field)
        async with get_sqlite_session() as session:
            result = await session.execute(select(key, self._row_class.message_scrub_extra))
            return list(result)

    async def list_all(self) -> list[Any]:
        async with get_sqlite_session() as session:
            rows = list((await session.execute(select(self._row_class))).scalars().all())
            for row in rows:
                session.expunge(row)
            return rows

    async def get_or_create(self, key_id: int, **defaults: Any) -> tuple[Any, bool]:
        self._validate_fields(defaults)
        values = {self._pk_field: int(key_id), **_strip_null_deep(defaults)}
        async with get_sqlite_session() as session:
            result = await session.execute(
                insert(self._row_class).values(**values).on_conflict_do_nothing(index_elements=[self._pk_field])
            )
            await session.commit()
            row = (
                await session.execute(
                    select(self._row_class).where(getattr(self._row_class, self._pk_field) == int(key_id))
                )
            ).scalar_one()
            session.expunge(row)
            return row, bool(result.rowcount)

    async def upsert_field(self, key_id: int, field: str, value: Any) -> None:
        await self.upsert_fields(key_id, {field: value})

    async def upsert_fields(self, key_id: int, fields: dict[str, Any]) -> None:
        if not fields:
            return
        self._validate_fields(fields)
        cleaned = _strip_null_deep(fields)
        stmt = insert(self._row_class).values(**{self._pk_field: int(key_id), **cleaned})
        stmt = stmt.on_conflict_do_update(
            index_elements=[self._pk_field],
            set_={field: getattr(stmt.excluded, field) for field in cleaned},
        )
        async with get_sqlite_session() as session:
            await session.execute(stmt)
            await session.commit()

    async def invalidate_cache(self) -> None:
        return None

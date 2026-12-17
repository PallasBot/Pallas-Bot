"""持久表情库元数据的 PostgreSQL / SQLite 仓储。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from pallas.core.foundation.db.repository_pg import StickerLibraryRow, get_session

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

_COLUMNS = (
    "content_hash",
    "source",
    "created_at",
    "updated_at",
    "use_count",
    "last_used_at",
    "last_group_id",
    "source_group_id",
    "source_user_id",
    "enabled",
    "label_json",
)


def sticker_library_record(values: dict[str, Any]) -> dict[str, Any]:
    return {
        "content_hash": str(values.get("content_hash") or ""),
        "source": str(values.get("source") or "auto")[:32],
        "created_at": int(values.get("created_at") or 0),
        "updated_at": int(values.get("updated_at") or 0),
        "use_count": int(values.get("use_count") or 0),
        "last_used_at": int(values.get("last_used_at") or 0),
        "last_group_id": int(values.get("last_group_id") or 0),
        "source_group_id": int(values.get("source_group_id") or 0),
        "source_user_id": int(values.get("source_user_id") or 0),
        "enabled": bool(values.get("enabled", True)),
        "label_json": values.get("label_json") if isinstance(values.get("label_json"), dict) else None,
    }


class StickerLibraryRepository:
    """只持久化表情元数据，不接收图片二进制。"""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession] | None = None) -> None:
        self._session_factory = session_factory

    def session(self):
        return self._session_factory() if self._session_factory is not None else get_session()

    @staticmethod
    def _row_to_record(row: StickerLibraryRow) -> dict[str, Any]:
        return sticker_library_record({
            "content_hash": row.content_hash,
            "source": row.source,
            "created_at": row.created_at,
            "updated_at": row.updated_at,
            "use_count": row.use_count,
            "last_used_at": row.last_used_at,
            "last_group_id": row.last_group_id,
            "source_group_id": row.source_group_id,
            "source_user_id": row.source_user_id,
            "enabled": row.enabled,
            "label_json": row.label_json,
        })

    @staticmethod
    def upsert_statement(record: dict[str, Any], *, dialect_name: str):
        values = sticker_library_record(record)
        if dialect_name == "postgresql":
            stmt = pg_insert(StickerLibraryRow).values(**values)
        elif dialect_name == "sqlite":
            stmt = sqlite_insert(StickerLibraryRow).values(**values)
        else:
            raise RuntimeError(f"unsupported sticker library dialect: {dialect_name}")
        return stmt.on_conflict_do_update(
            index_elements=["content_hash"],
            set_={column: stmt.excluded[column] for column in _COLUMNS if column != "content_hash"},
        )

    async def get(self, content_hash: str) -> dict[str, Any] | None:
        async with self.session() as session:
            row = await session.get(StickerLibraryRow, str(content_hash or ""))
            return self._row_to_record(row) if row is not None else None

    async def list_all(self) -> list[dict[str, Any]]:
        async with self.session() as session:
            rows = (
                (await session.execute(select(StickerLibraryRow).order_by(StickerLibraryRow.created_at.desc())))
                .scalars()
                .all()
            )
            return [self._row_to_record(row) for row in rows]

    async def upsert(self, record: dict[str, Any]) -> dict[str, Any]:
        values = sticker_library_record(record)
        async with self.session() as session:
            dialect_name = session.get_bind().dialect.name
            await session.execute(self.upsert_statement(values, dialect_name=dialect_name))
            await session.commit()
        return values

    async def update_label(self, content_hash: str, label_json: dict[str, Any] | None) -> bool:
        async with self.session() as session:
            result = await session.execute(
                update(StickerLibraryRow)
                .where(StickerLibraryRow.content_hash == str(content_hash or ""))
                .values(label_json=label_json)
            )
            await session.commit()
        return bool(result.rowcount)

    async def mark_used(
        self,
        content_hash: str,
        *,
        group_id: int = 0,
        user_id: int = 0,
        now: int = 0,
    ) -> bool:
        del user_id
        values: dict[str, Any] = {
            "use_count": StickerLibraryRow.use_count + 1,
            "updated_at": int(now or 0),
        }
        if now:
            values["last_used_at"] = int(now)
        if group_id:
            values["last_group_id"] = int(group_id)
        async with self.session() as session:
            result = await session.execute(
                update(StickerLibraryRow)
                .where(StickerLibraryRow.content_hash == str(content_hash or ""))
                .values(**values)
            )
            await session.commit()
        return bool(result.rowcount)

    async def remove(self, content_hash: str) -> bool:
        async with self.session() as session:
            result = await session.execute(
                delete(StickerLibraryRow).where(StickerLibraryRow.content_hash == str(content_hash or ""))
            )
            await session.commit()
        return bool(result.rowcount)

    async def count(self) -> int:
        async with self.session() as session:
            return int((await session.execute(select(func.count()).select_from(StickerLibraryRow))).scalar_one())

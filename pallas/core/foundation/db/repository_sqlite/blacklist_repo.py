"""SQLite blacklist repository."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert

from pallas.core.foundation.db.repository_pg.blacklist_repo import row_to_blacklist
from pallas.core.foundation.db.repository_pg.lifecycle import _strip_null_deep
from pallas.core.foundation.db.repository_pg.schema import BlackListRow
from pallas.core.foundation.db.sqlite_storage import get_sqlite_session


class SqliteBlackListRepository:
    async def find_all(self):
        async with get_sqlite_session() as session:
            rows = (await session.execute(select(BlackListRow))).scalars().all()
            return [row_to_blacklist(row) for row in rows]

    async def upsert_answers(self, group_id: int, answers: list[str]) -> None:
        stmt = insert(BlackListRow).values(
            group_id=int(group_id),
            answers=_strip_null_deep(answers),
            answers_reserve=[],
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["group_id"],
            set_={"answers": stmt.excluded.answers},
        )
        async with get_sqlite_session() as session:
            await session.execute(stmt)
            await session.commit()

    async def upsert_answers_reserve(self, group_id: int, answers: list[str]) -> None:
        stmt = insert(BlackListRow).values(
            group_id=int(group_id),
            answers=[],
            answers_reserve=_strip_null_deep(answers),
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["group_id"],
            set_={"answers_reserve": stmt.excluded.answers_reserve},
        )
        async with get_sqlite_session() as session:
            await session.execute(stmt)
            await session.commit()

    async def upsert_many_blacklist(self, entries) -> None:
        if not entries:
            return
        values = [
            {
                "group_id": int(entry.group_id),
                "answers": _strip_null_deep(list(entry.answers)),
                "answers_reserve": _strip_null_deep(list(entry.answers_reserve)),
            }
            for entry in entries
        ]
        stmt = insert(BlackListRow).values(values)
        stmt = stmt.on_conflict_do_update(
            index_elements=["group_id"],
            set_={"answers": stmt.excluded.answers, "answers_reserve": stmt.excluded.answers_reserve},
        )
        async with get_sqlite_session() as session:
            await session.execute(stmt)
            await session.commit()

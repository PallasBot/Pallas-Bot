"""SQLite message repository."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import aliased

from pallas.core.foundation.db.repository_pg.lifecycle import _s
from pallas.core.foundation.db.repository_pg.message_repo import latest_message_copies, row_to_message
from pallas.core.foundation.db.repository_pg.schema import MESSAGE_EVENT_KEY, MessageRow
from pallas.core.foundation.db.sqlite_storage import get_sqlite_session

if TYPE_CHECKING:
    from pallas.core.foundation.db.modules import Message


class SqliteMessageRepository:
    _BULK_BATCH_SIZE = 1000

    async def find_recent_in_group(
        self,
        group_id: int,
        *,
        before_time: int | None = None,
        before_message_id: int | None = None,
        user_id: int | None = None,
        limit: int = 8,
    ) -> list[Message]:
        stmt = select(MessageRow).where(MessageRow.group_id == int(group_id))
        if before_time is not None:
            if before_message_id is None:
                stmt = stmt.where(MessageRow.time < int(before_time))
            else:
                stmt = stmt.where(
                    or_(
                        MessageRow.time < int(before_time),
                        and_(MessageRow.time == int(before_time), MessageRow.message_id < int(before_message_id)),
                    )
                )
        if user_id is not None:
            stmt = stmt.where(MessageRow.user_id == int(user_id))
        stmt = stmt.order_by(
            MessageRow.time.desc(),
            MessageRow.message_id.desc().nullsfirst(),
        ).limit(max(1, min(int(limit), 32)))
        async with get_sqlite_session() as session:
            rows = list((await session.execute(stmt)).scalars().all())
        rows.reverse()
        return [row_to_message(row) for row in rows]

    async def find_recent_distinct_in_group(
        self,
        group_id: int,
        *,
        before_time: int | None = None,
        before_message_id: int | None = None,
        since_time: int | None = None,
        user_id: int | None = None,
        limit: int = 128,
    ) -> list[Message]:
        partition_key = case((MessageRow.message_id.is_(None), MessageRow.id), else_=MessageRow.message_id)
        ranked = select(
            MessageRow,
            func
            .row_number()
            .over(
                partition_by=(MessageRow.message_id, partition_key, MessageRow.time, MessageRow.user_id),
                order_by=MessageRow.id.desc(),
            )
            .label("_message_rank"),
        ).where(MessageRow.group_id == int(group_id))
        if before_time is not None:
            if before_message_id is None:
                ranked = ranked.where(MessageRow.time < int(before_time))
            else:
                ranked = ranked.where(
                    or_(
                        MessageRow.time < int(before_time),
                        and_(MessageRow.time == int(before_time), MessageRow.message_id < int(before_message_id)),
                    )
                )
        if since_time is not None:
            ranked = ranked.where(MessageRow.time >= int(since_time))
        if user_id is not None:
            ranked = ranked.where(MessageRow.user_id == int(user_id))
        subquery = ranked.subquery()
        ranked_message = aliased(MessageRow, subquery)
        stmt = (
            select(ranked_message)
            .where(subquery.c._message_rank == 1)
            .order_by(
                ranked_message.time.desc(),
                ranked_message.message_id.desc().nullslast(),
                ranked_message.id.desc(),
            )
            .limit(max(1, min(int(limit), 256)))
        )
        async with get_sqlite_session() as session:
            rows = list((await session.execute(stmt)).scalars().all())
        rows.reverse()
        return [row_to_message(row) for row in rows]

    async def find_by_message_ids(self, group_id: int, message_ids: list[int]) -> list[Message]:
        ids = {int(value) for value in message_ids if value is not None}
        if not ids:
            return []
        stmt = select(MessageRow).where(
            MessageRow.group_id == int(group_id),
            MessageRow.message_id.in_(ids),
        )
        async with get_sqlite_session() as session:
            rows = list((await session.execute(stmt)).scalars().all())
        return latest_message_copies(rows)

    async def list_group_messages_after(
        self,
        group_id: int,
        *,
        after_time: int,
        after_message_id: int | None = None,
        limit: int = 2000,
    ) -> list[Message]:
        stmt = select(MessageRow).where(MessageRow.group_id == int(group_id))
        if after_message_id is None:
            stmt = stmt.where(MessageRow.time > int(after_time))
        else:
            stmt = stmt.where(
                or_(
                    MessageRow.time > int(after_time),
                    and_(MessageRow.time == int(after_time), MessageRow.message_id > int(after_message_id)),
                )
            )
        stmt = stmt.order_by(MessageRow.time, MessageRow.message_id.asc().nullslast()).limit(
            max(1, min(int(limit), 4096))
        )
        async with get_sqlite_session() as session:
            rows = list((await session.execute(stmt)).scalars().all())
        return [row_to_message(row) for row in rows]

    async def list_recent_group_ids_for_bot(self, bot_id: int, *, since_time: int, limit: int = 128) -> list[int]:
        stmt = (
            select(MessageRow.group_id)
            .where(MessageRow.bot_id == int(bot_id), MessageRow.time >= int(since_time))
            .distinct()
            .order_by(MessageRow.group_id)
            .limit(max(1, min(int(limit), 512)))
        )
        async with get_sqlite_session() as session:
            return [int(row[0]) for row in (await session.execute(stmt)).all()]

    async def list_recent_bot_ids_for_group(self, group_id: int, *, since_time: int, limit: int = 32) -> list[int]:
        stmt = (
            select(MessageRow.bot_id)
            .where(MessageRow.group_id == int(group_id), MessageRow.time >= int(since_time))
            .distinct()
            .order_by(MessageRow.bot_id)
            .limit(max(1, min(int(limit), 128)))
        )
        async with get_sqlite_session() as session:
            return [int(row[0]) for row in (await session.execute(stmt)).all()]

    async def bulk_insert(self, messages: list[Message]) -> None:
        if not messages:
            return
        async with get_sqlite_session() as session:
            for start in range(0, len(messages), self._BULK_BATCH_SIZE):
                values = [
                    {
                        "group_id": message.group_id,
                        "user_id": message.user_id,
                        "bot_id": message.bot_id,
                        "raw_message": _s(message.raw_message) or "",
                        "is_plain_text": message.is_plain_text,
                        "plain_text": _s(message.plain_text) or "",
                        "keywords": _s(message.keywords) or "",
                        "sender_name": _s(message.sender_name) or "",
                        "message_id": message.message_id,
                        "reply_to_message_id": message.reply_to_message_id,
                        "suppressed_by_rage": bool(getattr(message, "suppressed_by_rage", False)),
                        "scrub_blocked": getattr(message, "scrub_blocked", None),
                        "time": message.time,
                    }
                    for message in messages[start : start + self._BULK_BATCH_SIZE]
                ]
                stmt = insert(MessageRow).on_conflict_do_nothing(index_elements=MESSAGE_EVENT_KEY)
                await session.execute(stmt, values)
            await session.commit()

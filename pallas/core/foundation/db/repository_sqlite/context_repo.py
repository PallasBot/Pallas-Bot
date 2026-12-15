"""SQLite corpus context repository."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import delete, or_, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from pallas.core.foundation.db.repository import ContextRepositoryExistenceMixin
from pallas.core.foundation.db.repository_pg.context_repo import (
    _LOAD_RELATED,
    _insert_answers_batched,
    _insert_bans_batched,
    build_reply_context,
    build_reply_message_query,
    delete_context_answer_orphans,
    keywords_hash,
    row_to_context,
)
from pallas.core.foundation.db.repository_pg.lifecycle import (
    _s,
    cached_reply_query_snapshot,
    clear_reply_query_snapshot_cache,
)
from pallas.core.foundation.db.repository_pg.schema import (
    ContextAnswerMessageRow,
    ContextAnswerRow,
    ContextBanRow,
    ContextRow,
)
from pallas.core.foundation.db.sqlite_storage import get_sqlite_session

if TYPE_CHECKING:
    from pallas.core.foundation.db.modules import Answer, Ban, Context


class SqliteContextRepository(ContextRepositoryExistenceMixin):
    _DELETE_EXPIRED_CHUNK = 1000
    _CLEANUP_CHUNK = 500

    async def find_by_keywords(self, keywords: str) -> Context | None:
        stmt = select(ContextRow).options(*_LOAD_RELATED).where(ContextRow.keywords_hash == keywords_hash(keywords))
        async with get_sqlite_session() as session:
            row = (await session.execute(stmt)).scalar_one_or_none()
            return row_to_context(row) if row is not None else None

    async def find_by_keywords_for_reply(self, keywords: str) -> Context | None:
        return await cached_reply_query_snapshot(keywords, self._find_by_keywords_for_reply_uncached)

    async def _find_by_keywords_for_reply_uncached(self, keywords: str) -> Context | None:
        from pallas.product.corpus.reply_perf_config import reply_query_caps

        msg_cap, answer_cap = reply_query_caps(keywords)
        async with get_sqlite_session() as session:
            context = (
                await session.execute(select(ContextRow).where(ContextRow.keywords_hash == keywords_hash(keywords)))
            ).scalar_one_or_none()
            if context is None:
                return None

            answers = list(
                (
                    await session.execute(
                        select(ContextAnswerRow)
                        .where(ContextAnswerRow.context_id == context.id)
                        .order_by(
                            ContextAnswerRow.count.desc(), ContextAnswerRow.time.desc(), ContextAnswerRow.id.desc()
                        )
                        .limit(answer_cap)
                    )
                )
                .scalars()
                .all()
            )
            bans = list(
                (
                    await session.execute(
                        select(ContextBanRow).where(ContextBanRow.context_id == context.id).order_by(ContextBanRow.id)
                    )
                )
                .scalars()
                .all()
            )
            reply_messages: dict[int, list[str]] = {}
            if answers:
                answer_ids = [int(answer.id) for answer in answers]
                rows = (await session.execute(build_reply_message_query(answer_ids, msg_cap))).all()
                for answer_id, message, _ in rows:
                    reply_messages.setdefault(int(answer_id), []).append(str(message))

        return build_reply_context(
            keywords=context.keywords,
            time_value=context.time,
            trigger_count=context.trigger_count,
            clear_time=context.clear_time,
            answer_rows=answers,
            ban_rows=bans,
            reply_messages=reply_messages,
        )

    async def save(self, context: Context) -> None:
        context_hash = keywords_hash(context.keywords)
        async with get_sqlite_session() as session:
            row = (
                await session.execute(select(ContextRow).where(ContextRow.keywords_hash == context_hash))
            ).scalar_one_or_none()
            if row is None:
                row = ContextRow(
                    keywords=_s(context.keywords) or "",
                    keywords_hash=context_hash,
                    time=context.time,
                    trigger_count=context.trigger_count,
                    clear_time=context.clear_time,
                )
                session.add(row)
                await session.flush()
            else:
                row.time = context.time
                row.trigger_count = context.trigger_count
                row.clear_time = context.clear_time
                await session.execute(delete(ContextAnswerRow).where(ContextAnswerRow.context_id == row.id))
                await session.execute(delete(ContextBanRow).where(ContextBanRow.context_id == row.id))

            await _insert_answers_batched(session, row.id, context.answers)
            await _insert_bans_batched(session, row.id, context.ban)
            await session.commit()
        await clear_reply_query_snapshot_cache(context.keywords)

    async def insert(self, context: Context) -> None:
        context_hash = keywords_hash(context.keywords)
        try:
            async with get_sqlite_session() as session:
                row = ContextRow(
                    keywords=_s(context.keywords) or "",
                    keywords_hash=context_hash,
                    time=context.time,
                    trigger_count=context.trigger_count,
                    clear_time=context.clear_time,
                )
                session.add(row)
                await session.flush()
                await _insert_answers_batched(session, row.id, context.answers)
                await _insert_bans_batched(session, row.id, context.ban)
                await session.commit()
        except IntegrityError:
            return
        await clear_reply_query_snapshot_cache(context.keywords)

    async def delete_expired(self, expiration: int, threshold: int) -> None:
        deleted_any = False
        while True:
            ids = (
                select(ContextRow.id)
                .where(ContextRow.time < expiration, ContextRow.trigger_count < threshold)
                .order_by(ContextRow.id)
                .limit(self._DELETE_EXPIRED_CHUNK)
            )
            async with get_sqlite_session() as session:
                result = await session.execute(delete(ContextRow).where(ContextRow.id.in_(ids)))
                await session.commit()
            deleted = int(result.rowcount or 0)
            deleted_any = deleted_any or deleted > 0
            if deleted < self._DELETE_EXPIRED_CHUNK:
                break
        if deleted_any:
            await clear_reply_query_snapshot_cache(None)

    async def find_for_cleanup(self, trigger_threshold: int, expiration: int) -> list[Context]:
        results: list[Context] = []
        last_id = 0
        while True:
            async with get_sqlite_session() as session:
                rows = list(
                    (
                        await session.execute(
                            select(ContextRow)
                            .options(*_LOAD_RELATED)
                            .where(
                                or_(
                                    ContextRow.trigger_count > trigger_threshold,
                                    ContextRow.clear_time < expiration,
                                ),
                                ContextRow.id > last_id,
                            )
                            .order_by(ContextRow.id)
                            .limit(self._CLEANUP_CHUNK)
                        )
                    )
                    .scalars()
                    .all()
                )
            if not rows:
                break
            results.extend(row_to_context(row) for row in rows)
            last_id = int(rows[-1].id)
            if len(rows) < self._CLEANUP_CHUNK:
                break
        return results

    async def upsert_answer(
        self,
        keywords: str,
        group_id: int,
        answer_keywords: str,
        answer_time: int,
        message: str,
        append_on_existing: bool,
    ) -> None:
        from pallas.product.llm.corpus_contamination import reject_corpus_learn_message

        message = _s(message) or ""
        if reject_corpus_learn_message(message, source="sqlite_upsert_answer"):
            return

        context_hash = keywords_hash(keywords)
        answer_keywords = _s(answer_keywords) or ""
        answer_hash = keywords_hash(answer_keywords)
        async with get_sqlite_session() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            context_id = (
                await session.execute(select(ContextRow.id).where(ContextRow.keywords_hash == context_hash))
            ).scalar_one_or_none()
            if context_id is None:
                await session.commit()
                return

            answer = (
                await session.execute(
                    select(ContextAnswerRow).where(
                        ContextAnswerRow.context_id == context_id,
                        ContextAnswerRow.group_id == int(group_id),
                        ContextAnswerRow.keywords_hash == answer_hash,
                    )
                )
            ).scalar_one_or_none()
            created = answer is None
            if answer is None:
                answer = ContextAnswerRow(
                    context_id=context_id,
                    keywords=answer_keywords,
                    keywords_hash=answer_hash,
                    group_id=int(group_id),
                    count=1,
                    time=int(answer_time),
                )
                session.add(answer)
                await session.flush()
            else:
                answer.count += 1
                answer.time = int(answer_time)

            if created or append_on_existing:
                session.add(ContextAnswerMessageRow(answer_id=answer.id, message=message))
            await session.execute(
                update(ContextRow)
                .where(ContextRow.id == context_id)
                .values(trigger_count=ContextRow.trigger_count + 1, time=int(answer_time))
            )
            await session.commit()
        await clear_reply_query_snapshot_cache(keywords)

    async def learn_answer(
        self,
        *,
        keywords: str,
        group_id: int,
        answer_keywords: str,
        answer_time: int,
        message: str,
        append_on_existing: bool,
    ) -> bool:
        from pallas.product.llm.corpus_contamination import reject_corpus_learn_message

        message = _s(message) or ""
        if reject_corpus_learn_message(message, source="sqlite_learn_answer"):
            return False

        context_keywords = _s(keywords) or ""
        context_hash = keywords_hash(keywords)
        answer_keywords = _s(answer_keywords) or ""
        answer_hash = keywords_hash(answer_keywords)
        async with get_sqlite_session() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            context = (
                await session.execute(select(ContextRow).where(ContextRow.keywords_hash == context_hash))
            ).scalar_one_or_none()
            context_created = context is None
            if context is None:
                context = ContextRow(
                    keywords=context_keywords,
                    keywords_hash=context_hash,
                    time=int(answer_time),
                    trigger_count=1,
                    clear_time=0,
                )
                session.add(context)
                await session.flush()
            else:
                context.time = int(answer_time)
                context.trigger_count += 1

            answer = (
                await session.execute(
                    select(ContextAnswerRow).where(
                        ContextAnswerRow.context_id == context.id,
                        ContextAnswerRow.group_id == int(group_id),
                        ContextAnswerRow.keywords_hash == answer_hash,
                    )
                )
            ).scalar_one_or_none()
            answer_created = answer is None
            if answer is None:
                answer = ContextAnswerRow(
                    context_id=context.id,
                    keywords=answer_keywords,
                    keywords_hash=answer_hash,
                    group_id=int(group_id),
                    count=1,
                    time=int(answer_time),
                )
                session.add(answer)
                await session.flush()
            else:
                answer.count += 1
                answer.time = int(answer_time)

            if answer_created or append_on_existing:
                session.add(ContextAnswerMessageRow(answer_id=answer.id, message=message))
            await session.commit()
        await clear_reply_query_snapshot_cache(keywords)
        return context_created

    async def replace_answers(self, keywords: str, answers: list[Answer], clear_time: int) -> None:
        context_hash = keywords_hash(keywords)
        async with get_sqlite_session() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            context = (
                await session.execute(select(ContextRow).where(ContextRow.keywords_hash == context_hash))
            ).scalar_one_or_none()
            if context is None:
                await session.commit()
                return

            kept_ids = []
            for answer in answers:
                answer_keywords = _s(answer.keywords) or ""
                answer_hash = keywords_hash(answer_keywords)
                row = (
                    await session.execute(
                        select(ContextAnswerRow).where(
                            ContextAnswerRow.context_id == context.id,
                            ContextAnswerRow.group_id == int(answer.group_id),
                            ContextAnswerRow.keywords_hash == answer_hash,
                        )
                    )
                ).scalar_one_or_none()
                if row is None:
                    row = ContextAnswerRow(
                        context_id=context.id,
                        keywords=answer_keywords,
                        keywords_hash=answer_hash,
                        group_id=int(answer.group_id),
                        count=int(answer.count),
                        time=int(answer.time),
                    )
                    session.add(row)
                    await session.flush()
                else:
                    row.keywords = answer_keywords
                    row.count = int(answer.count)
                    row.time = int(answer.time)
                kept_ids.append(int(row.id))
                await session.execute(
                    delete(ContextAnswerMessageRow).where(ContextAnswerMessageRow.answer_id == row.id)
                )
                session.add_all(
                    ContextAnswerMessageRow(answer_id=row.id, message=_s(message) or "") for message in answer.messages
                )
            await delete_context_answer_orphans(session, ctx_id=int(context.id), kept_ids=kept_ids)
            context.clear_time = int(clear_time)
            await session.commit()
        await clear_reply_query_snapshot_cache(keywords)

    async def append_ban(self, keywords: str, ban: Ban) -> None:
        context_hash = keywords_hash(keywords)
        async with get_sqlite_session() as session:
            context_id = (
                await session.execute(select(ContextRow.id).where(ContextRow.keywords_hash == context_hash))
            ).scalar_one_or_none()
            if context_id is None:
                return
            session.add(
                ContextBanRow(
                    context_id=context_id,
                    keywords=_s(ban.keywords) or "",
                    group_id=int(ban.group_id),
                    reason=_s(ban.reason) or "",
                    time=int(ban.time),
                )
            )
            await session.commit()
        await clear_reply_query_snapshot_cache(keywords)

    async def find_ban_reply_target(self, group_id: int, reply_message: str) -> tuple[str, str] | None:
        stmt = (
            select(ContextRow.keywords, ContextAnswerRow.keywords)
            .join(ContextAnswerRow, ContextAnswerRow.context_id == ContextRow.id)
            .join(ContextAnswerMessageRow, ContextAnswerMessageRow.answer_id == ContextAnswerRow.id)
            .where(
                ContextAnswerRow.group_id == int(group_id),
                ContextAnswerMessageRow.message == _s(reply_message),
            )
            .order_by(ContextAnswerRow.time.desc(), ContextAnswerMessageRow.id.desc())
            .limit(1)
        )
        async with get_sqlite_session() as session:
            row = (await session.execute(stmt)).one_or_none()
        if row is None:
            return None
        return str(row[0]), str(row[1])

    async def list_answers_for_group_since(self, group_id: int, cutoff_time: int) -> list[Answer]:
        from pallas.core.foundation.db.modules import Answer

        stmt = (
            select(ContextAnswerRow)
            .where(ContextAnswerRow.group_id == int(group_id), ContextAnswerRow.time >= int(cutoff_time))
            .options(selectinload(ContextAnswerRow.messages))
        )
        async with get_sqlite_session() as session:
            rows = list((await session.execute(stmt)).scalars().all())
            return [
                Answer.model_construct(
                    keywords=str(row.keywords),
                    group_id=int(row.group_id),
                    count=int(row.count),
                    time=int(row.time),
                    messages=[str(message.message) for message in row.messages],
                )
                for row in rows
            ]

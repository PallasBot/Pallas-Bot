"""SQLite persistent work queue for single-host/internal use."""

from __future__ import annotations

import time
import uuid
from typing import TYPE_CHECKING

from sqlalchemy import case, delete, func, or_, select, update
from sqlalchemy.dialects.sqlite import insert

from pallas.core.foundation.db.repository_pg.schema import BackgroundJobRow
from pallas.core.foundation.db.sqlite_storage import get_sqlite_session, sqlite_engine
from pallas.core.platform.work_jobs.models import WorkJob, normalize_work_job_payload
from pallas.core.platform.work_jobs.store import _job_matches, normalize_priority_tiers

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping


def _row_to_job(row) -> WorkJob:
    return WorkJob(
        id=str(row["id"]),
        kind=str(row["kind"]),
        payload=dict(row["payload"] or {}),
        idempotency_key=str(row["idempotency_key"]),
        created_at=float(row["created_at"]),
        attempts=int(row["attempts"]),
        lease_id=row["lease_id"],
    )


def _sqlite_job_matches(
    job: WorkJob,
    *,
    kinds: frozenset[str] | None,
    exclude_kinds: frozenset[str] | None,
    bot_owner_ids: frozenset[int] | None,
) -> bool:
    if not _job_matches(job, kinds=kinds, exclude_kinds=exclude_kinds, bot_owner_ids=None):
        return False
    if bot_owner_ids is None:
        return True
    raw_owner = job.payload.get("bot_qq")
    if isinstance(raw_owner, int) and not isinstance(raw_owner, bool):
        owner = raw_owner
    elif isinstance(raw_owner, str):
        # PG compares extracted JSON text; Mongo's numeric $in does not match strings.
        return raw_owner in {str(owner_id) for owner_id in bot_owner_ids}
    else:
        return False
    return owner in bot_owner_ids


class SqliteWorkJobStore:
    def __init__(
        self,
        *,
        completion_retention: Mapping[str, str] | None = None,
        notify_completed: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self._completion_retention = completion_retention or {}
        self._notify_completed = notify_completed

    def _values(self, job: WorkJob) -> dict[str, object]:
        return {
            "id": job.id,
            "kind": job.kind,
            "payload": normalize_work_job_payload(job.payload),
            "idempotency_key": job.idempotency_key,
            "status": "pending",
            "attempts": job.attempts,
            "available_at": job.created_at,
            "created_at": job.created_at,
        }

    async def enqueue(self, job: WorkJob) -> WorkJob:
        stmt = (
            insert(BackgroundJobRow)
            .values(**self._values(job))
            .on_conflict_do_nothing(index_elements=["idempotency_key"])
        )
        async with get_sqlite_session() as session:
            await session.execute(stmt)
            row = (
                await session.execute(
                    select(BackgroundJobRow).where(BackgroundJobRow.idempotency_key == job.idempotency_key)
                )
            ).scalar_one()
            await session.commit()
            return _row_to_job(row.__dict__)

    async def requeue_terminal(self, job: WorkJob) -> tuple[WorkJob, bool]:
        stmt = insert(BackgroundJobRow).values(**self._values(job))
        stmt = stmt.on_conflict_do_update(
            index_elements=["idempotency_key"],
            set_={
                "id": stmt.excluded.id,
                "kind": stmt.excluded.kind,
                "payload": stmt.excluded.payload,
                "status": "pending",
                "attempts": stmt.excluded.attempts,
                "available_at": stmt.excluded.available_at,
                "created_at": stmt.excluded.created_at,
                "finished_at": None,
                "last_error": None,
                "lease_owner": None,
                "lease_id": None,
                "leased_until": None,
            },
            where=BackgroundJobRow.status.in_(("done", "dead_letter")),
        )
        async with get_sqlite_session() as session:
            result = await session.execute(stmt)
            row = (
                await session.execute(
                    select(BackgroundJobRow).where(BackgroundJobRow.idempotency_key == job.idempotency_key)
                )
            ).scalar_one()
            await session.commit()
            return _row_to_job(row.__dict__), bool(result.rowcount)

    async def enqueue_many(self, jobs: list[WorkJob]) -> list[WorkJob]:
        if not jobs:
            return []
        stmt = insert(BackgroundJobRow).on_conflict_do_nothing(index_elements=["idempotency_key"])
        keys = [job.idempotency_key for job in jobs]
        async with get_sqlite_session() as session:
            await session.execute(stmt, [self._values(job) for job in jobs])
            rows = (
                await session.execute(select(BackgroundJobRow).where(BackgroundJobRow.idempotency_key.in_(keys)))
            ).scalars()
            by_key = {row.idempotency_key: _row_to_job(row.__dict__) for row in rows}
            await session.commit()
            return [by_key[key] for key in keys if key in by_key]

    async def claim(
        self,
        *,
        owner: str,
        lease_sec: float,
        kinds: frozenset[str] | None = None,
        exclude_kinds: frozenset[str] | None = None,
        bot_owner_ids: frozenset[int] | None = None,
        priority_tiers: tuple[frozenset[str], ...] | None = None,
    ) -> WorkJob | None:
        jobs = await self.claim_many(
            owner=owner,
            lease_sec=lease_sec,
            limit=1,
            kinds=kinds,
            exclude_kinds=exclude_kinds,
            bot_owner_ids=bot_owner_ids,
            priority_tiers=priority_tiers,
        )
        return jobs[0] if jobs else None

    async def claim_many(
        self,
        *,
        owner: str,
        lease_sec: float,
        limit: int,
        kinds: frozenset[str] | None = None,
        exclude_kinds: frozenset[str] | None = None,
        bot_owner_ids: frozenset[int] | None = None,
        priority_tiers: tuple[frozenset[str], ...] | None = None,
    ) -> list[WorkJob]:
        batch_limit = max(1, int(limit))
        tiers = normalize_priority_tiers(priority_tiers, kinds=kinds, exclude_kinds=exclude_kinds)
        rank = {kind: index for index, tier in enumerate(tiers) for kind in tier}
        now = time.time()
        lease_until = now + max(1.0, float(lease_sec))
        table = BackgroundJobRow.__table__
        claimable = or_(
            table.c.status == "pending",
            (table.c.status == "leased") & (table.c.leased_until < now),
        )
        stmt = (
            select(table)
            .where(table.c.finished_at.is_(None), table.c.available_at <= now, claimable)
            .order_by(table.c.created_at, table.c.id)
        )
        claimed: list[WorkJob] = []
        async with sqlite_engine().connect() as connection:
            await connection.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                candidates = (await connection.execute(stmt)).mappings().all()
                candidates = [
                    row
                    for row in candidates
                    if _sqlite_job_matches(
                        WorkJob(
                            str(row["id"]),
                            str(row["kind"]),
                            dict(row["payload"] or {}),
                            str(row["idempotency_key"]),
                            float(row["created_at"]),
                            int(row["attempts"]),
                            row["lease_id"],
                        ),
                        kinds=kinds,
                        exclude_kinds=exclude_kinds,
                        bot_owner_ids=bot_owner_ids,
                    )
                ]
                candidates = sorted(
                    candidates,
                    key=lambda row: (rank.get(str(row["kind"]), len(rank)), row["created_at"], row["id"]),
                )
                for row in candidates:
                    if len(claimed) >= batch_limit:
                        break
                    lease_id = uuid.uuid4().hex
                    updated = await connection.execute(
                        update(table)
                        .where(
                            table.c.id == row["id"],
                            table.c.finished_at.is_(None),
                            table.c.available_at <= now,
                            claimable,
                        )
                        .values(
                            status="leased",
                            lease_owner=str(owner),
                            lease_id=lease_id,
                            leased_until=lease_until,
                            attempts=table.c.attempts + 1,
                        )
                    )
                    if updated.rowcount:
                        claimed.append(
                            WorkJob(
                                id=str(row["id"]),
                                kind=str(row["kind"]),
                                payload=dict(row["payload"] or {}),
                                idempotency_key=str(row["idempotency_key"]),
                                created_at=float(row["created_at"]),
                                attempts=int(row["attempts"]) + 1,
                                lease_id=lease_id,
                            )
                        )
                await connection.commit()
            except BaseException:
                await connection.rollback()
                raise
        return claimed

    async def renew(self, *, job_id: str, owner: str, lease_id: str, lease_sec: float) -> bool:
        now = time.time()
        stmt = (
            update(BackgroundJobRow)
            .where(
                BackgroundJobRow.id == job_id,
                BackgroundJobRow.lease_owner == owner,
                BackgroundJobRow.lease_id == lease_id,
                BackgroundJobRow.leased_until > now,
            )
            .values(leased_until=now + max(1.0, float(lease_sec)))
        )
        async with get_sqlite_session() as session:
            result = await session.execute(stmt)
            await session.commit()
            return bool(result.rowcount)

    async def complete(self, *, job_id: str, owner: str, lease_id: str) -> bool:
        return await self._release(job_id=job_id, owner=owner, lease_id=lease_id, completed=True, retry_after_sec=0)

    async def complete_many(self, *, jobs: list[WorkJob], owner: str) -> int:
        if not jobs:
            return 0
        updated = 0
        now = time.time()
        async with get_sqlite_session() as session:
            for job in jobs:
                match = (
                    BackgroundJobRow.id == job.id,
                    BackgroundJobRow.lease_owner == owner,
                    BackgroundJobRow.lease_id == job.lease_id,
                )
                if job.kind in self._completion_retention:
                    result = await session.execute(
                        update(BackgroundJobRow)
                        .where(*match)
                        .values(
                            status=self._completion_retention[job.kind],
                            finished_at=now,
                            lease_owner=None,
                            lease_id=None,
                            leased_until=None,
                        )
                    )
                else:
                    result = await session.execute(delete(BackgroundJobRow).where(*match))
                updated += int(result.rowcount or 0)
            await session.commit()
        if updated and self._notify_completed is not None:
            await self._notify_completed()
        return updated

    async def fail(self, *, job_id: str, owner: str, lease_id: str, retry_after_sec: float) -> bool:
        return await self._release(
            job_id=job_id,
            owner=owner,
            lease_id=lease_id,
            completed=False,
            retry_after_sec=retry_after_sec,
        )

    async def dead_letter(self, *, job_id: str, owner: str, lease_id: str, reason: str) -> bool:
        stmt = (
            update(BackgroundJobRow)
            .where(
                BackgroundJobRow.id == job_id,
                BackgroundJobRow.lease_owner == owner,
                BackgroundJobRow.lease_id == lease_id,
            )
            .values(
                status="dead_letter",
                lease_owner=None,
                lease_id=None,
                leased_until=None,
                last_error=reason[:2000],
            )
        )
        async with get_sqlite_session() as session:
            result = await session.execute(stmt)
            await session.commit()
            return bool(result.rowcount)

    async def _release(
        self,
        *,
        job_id: str,
        owner: str,
        lease_id: str,
        completed: bool,
        retry_after_sec: float,
    ) -> bool:
        match = (
            BackgroundJobRow.id == job_id,
            BackgroundJobRow.lease_owner == owner,
            BackgroundJobRow.lease_id == lease_id,
        )
        async with get_sqlite_session() as session:
            if completed:
                row = (await session.execute(select(BackgroundJobRow.kind).where(*match))).scalar_one_or_none()
                if row is not None and row in self._completion_retention:
                    result = await session.execute(
                        update(BackgroundJobRow)
                        .where(*match)
                        .values(
                            status=self._completion_retention[row],
                            finished_at=time.time(),
                            lease_owner=None,
                            lease_id=None,
                            leased_until=None,
                        )
                    )
                    await session.commit()
                    completed = bool(result.rowcount)
                    if completed and self._notify_completed is not None:
                        await self._notify_completed()
                    return completed
                result = await session.execute(delete(BackgroundJobRow).where(*match))
            else:
                now = time.time()
                result = await session.execute(
                    update(BackgroundJobRow)
                    .where(*match)
                    .values(
                        status="pending",
                        lease_owner=None,
                        lease_id=None,
                        leased_until=None,
                        finished_at=None,
                        available_at=now + max(0.0, retry_after_sec),
                    )
                )
            await session.commit()
            return bool(result.rowcount)

    async def stats(self) -> dict[str, float | int | None]:
        now = time.time()
        pending = BackgroundJobRow.status == "pending"
        stmt = select(
            func.sum(case((pending & BackgroundJobRow.finished_at.is_(None), 1), else_=0)).label("pending"),
            func.sum(
                case(
                    ((BackgroundJobRow.status == "leased") & BackgroundJobRow.finished_at.is_(None), 1),
                    else_=0,
                )
            ).label("leased"),
            func.min(
                case(
                    (pending & BackgroundJobRow.finished_at.is_(None), BackgroundJobRow.created_at),
                    else_=None,
                )
            ).label("oldest_pending"),
            func.max(BackgroundJobRow.attempts).label("max_attempts"),
            func.sum(case((BackgroundJobRow.status == "dead_letter", 1), else_=0)).label("dead_lettered"),
        )
        async with get_sqlite_session() as session:
            row = (await session.execute(stmt)).one()
        oldest = float(row.oldest_pending) if row.oldest_pending is not None else None
        return {
            "pending": int(row.pending or 0),
            "leased": int(row.leased or 0),
            "oldest_pending_age_sec": round(max(0.0, now - oldest), 3) if oldest is not None else None,
            "max_attempts": int(row.max_attempts or 0),
            "dead_lettered": int(row.dead_lettered or 0),
        }

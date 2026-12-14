"""SQLite admin identity and ACL repositories."""

from __future__ import annotations

import time
from typing import Any

from sqlalchemy import and_, delete, or_, select, text
from sqlalchemy.dialects.sqlite import insert

from pallas.core.foundation.db.repository_pg.admin_repo import row_to_admin_member, row_to_pallas_acl
from pallas.core.foundation.db.repository_pg.schema import AdminMemberRow, PallasACLRow, SchemaMigrationRow
from pallas.core.foundation.db.sqlite_storage import get_sqlite_session


class SqliteAdminRepository:
    async def is_admin(self, user_id: int, *, bot_id: int | None = None) -> bool:
        stmt = select(AdminMemberRow.id).where(AdminMemberRow.user_id == int(user_id))
        if bot_id is None:
            stmt = stmt.where(AdminMemberRow.scope == "all")
        else:
            stmt = stmt.where(
                or_(
                    AdminMemberRow.scope == "all",
                    and_(AdminMemberRow.scope == "bot", AdminMemberRow.bot_id == int(bot_id)),
                )
            )
        async with get_sqlite_session() as session:
            return (await session.execute(stmt.limit(1))).scalar_one_or_none() is not None

    async def upsert_member(
        self,
        *,
        user_id: int,
        scope: str,
        bot_id: int | None = None,
        note: str | None = None,
    ) -> Any:
        now = int(time.time())
        scope = scope if scope in {"bot", "all"} else "bot"
        bot_id = int(bot_id) if scope == "bot" and bot_id is not None else None
        match = [
            AdminMemberRow.scope == scope,
            AdminMemberRow.user_id == int(user_id),
            AdminMemberRow.bot_id == bot_id if bot_id is not None else AdminMemberRow.bot_id.is_(None),
        ]
        async with get_sqlite_session() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            row = (await session.execute(select(AdminMemberRow).where(*match))).scalar_one_or_none()
            if row is None:
                row = AdminMemberRow(
                    scope=scope,
                    bot_id=bot_id,
                    user_id=int(user_id),
                    note=note,
                    created_at=now,
                    updated_at=now,
                )
                session.add(row)
            else:
                row.note = note
                row.updated_at = now
            await session.commit()
            session.expunge(row)
            return row_to_admin_member(row)

    async def remove_member(self, *, user_id: int, scope: str, bot_id: int | None = None) -> int:
        scope = scope if scope in {"bot", "all"} else "bot"
        bot_id = int(bot_id) if scope == "bot" and bot_id is not None else None
        stmt = delete(AdminMemberRow).where(
            AdminMemberRow.user_id == int(user_id),
            AdminMemberRow.scope == scope,
            AdminMemberRow.bot_id == bot_id if bot_id is not None else AdminMemberRow.bot_id.is_(None),
        )
        async with get_sqlite_session() as session:
            result = await session.execute(stmt)
            await session.commit()
            return int(result.rowcount or 0)

    async def delete_member(self, member_id: Any) -> int:
        try:
            member_id = int(member_id)
        except (TypeError, ValueError):
            return 0
        async with get_sqlite_session() as session:
            result = await session.execute(delete(AdminMemberRow).where(AdminMemberRow.id == member_id))
            await session.commit()
            return int(result.rowcount or 0)

    async def list_members(self, *, scope: str | None = None, bot_id: int | None = None) -> list[Any]:
        stmt = select(AdminMemberRow)
        if scope is not None:
            stmt = stmt.where(AdminMemberRow.scope == scope)
        if bot_id is not None:
            stmt = stmt.where(AdminMemberRow.bot_id == int(bot_id))
        async with get_sqlite_session() as session:
            rows = list((await session.execute(stmt)).scalars().all())
            return [row_to_admin_member(row) for row in rows]

    async def has_user(self, user_id: int) -> bool:
        stmt = select(AdminMemberRow.id).where(AdminMemberRow.user_id == int(user_id)).limit(1)
        async with get_sqlite_session() as session:
            return (await session.execute(stmt)).scalar_one_or_none() is not None

    async def list_admin_user_ids(self, *, bot_id: int | None) -> list[int]:
        stmt = select(AdminMemberRow.user_id)
        if bot_id is None:
            stmt = stmt.where(AdminMemberRow.scope == "all")
        else:
            stmt = stmt.where(
                or_(
                    AdminMemberRow.scope == "all",
                    and_(AdminMemberRow.scope == "bot", AdminMemberRow.bot_id == int(bot_id)),
                )
            )
        async with get_sqlite_session() as session:
            rows = (await session.execute(stmt)).scalars().all()
            return [int(user_id) for user_id in rows]


class SqliteAclRepository:
    async def list_rules(
        self,
        *,
        action: str | None = None,
        target: str | None = None,
        role: str | None = None,
        subject: str | None = None,
    ) -> list[Any]:
        stmt = select(PallasACLRow)
        for field, value in (
            (PallasACLRow.action, action),
            (PallasACLRow.target, target),
            (PallasACLRow.role, role),
            (PallasACLRow.subject, subject),
        ):
            if value is not None:
                stmt = stmt.where(field == value)
        async with get_sqlite_session() as session:
            rows = (await session.execute(stmt)).scalars().all()
            return [row_to_pallas_acl(row) for row in rows]

    async def list_all(self) -> list[Any]:
        return await self.list_rules()

    async def list_matching_rules(self, *, action: str, target: str | None = None) -> list[Any]:
        stmt = select(PallasACLRow).where(PallasACLRow.action == action)
        if target is not None:
            stmt = stmt.where(or_(PallasACLRow.target == "*", PallasACLRow.target == target))
        async with get_sqlite_session() as session:
            rows = (await session.execute(stmt)).scalars().all()
            return [row_to_pallas_acl(row) for row in rows]

    async def upsert_rule(
        self,
        *,
        role: str,
        subject: str | None,
        action: str,
        target_scope: str,
        target: str,
        effect: str,
        priority: int,
        source: str,
    ) -> Any:
        now = int(time.time())
        values = {
            "role": role,
            "subject": subject,
            "action": action,
            "target_scope": target_scope,
            "target": target,
            "effect": effect,
            "priority": int(priority),
            "source": source,
            "created_at": now,
            "updated_at": now,
        }
        async with get_sqlite_session() as session:
            await session.execute(text("BEGIN IMMEDIATE"))
            row = (
                await session.execute(
                    select(PallasACLRow).where(
                        PallasACLRow.role == role,
                        PallasACLRow.subject == subject if subject is not None else PallasACLRow.subject.is_(None),
                        PallasACLRow.action == action,
                        PallasACLRow.target_scope == target_scope,
                        PallasACLRow.target == target,
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                row = PallasACLRow(**values)
                session.add(row)
            else:
                row.effect = effect
                row.priority = int(priority)
                row.source = source
                row.updated_at = now
            await session.commit()
            session.expunge(row)
            return row_to_pallas_acl(row)

    async def delete_rule(self, rule_id: Any) -> int:
        try:
            rule_id = int(rule_id)
        except (TypeError, ValueError):
            return 0
        async with get_sqlite_session() as session:
            result = await session.execute(delete(PallasACLRow).where(PallasACLRow.id == rule_id))
            await session.commit()
            return int(result.rowcount or 0)

    async def delete_by_signature(
        self,
        *,
        role: str,
        subject: str | None,
        action: str,
        target_scope: str,
        target: str,
    ) -> int:
        stmt = delete(PallasACLRow).where(
            PallasACLRow.role == role,
            PallasACLRow.subject == subject if subject is not None else PallasACLRow.subject.is_(None),
            PallasACLRow.action == action,
            PallasACLRow.target_scope == target_scope,
            PallasACLRow.target == target,
        )
        async with get_sqlite_session() as session:
            result = await session.execute(stmt)
            await session.commit()
            return int(result.rowcount or 0)

    async def list_group_block_targets(self) -> set[str]:
        async with get_sqlite_session() as session:
            rows = (
                (await session.execute(select(PallasACLRow.target).where(PallasACLRow.target.like("group:%"))))
                .scalars()
                .all()
            )
            return {target for target in rows if target}

    async def has_run_step(self, step: str) -> bool:
        async with get_sqlite_session() as session:
            return (
                await session.execute(select(SchemaMigrationRow.id).where(SchemaMigrationRow.step == step).limit(1))
            ).scalar_one_or_none() is not None

    async def mark_run_step(self, step: str) -> None:
        stmt = insert(SchemaMigrationRow).values(step=step, applied_at=int(time.time()))
        stmt = stmt.on_conflict_do_update(
            index_elements=["step"],
            set_={"applied_at": stmt.excluded.applied_at},
        )
        async with get_sqlite_session() as session:
            await session.execute(stmt)
            await session.commit()

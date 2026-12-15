"""Pallas-Bot 控制台 API 用的数据读取/概览，与具体 HTTP 层解耦。"""

from __future__ import annotations

import asyncio
from typing import Any

from pallas.core.foundation.db import get_db_backend

# 防止误扫全表拖垮进程；超出部分由 API 文档说明需用其它工具
_BOT_LIST_CAP = 10_000
_GROUP_LIST_CAP = 10_000
_USER_LIST_CAP = 10_000


def _jsonable_sing_progress(obj: Any) -> Any:
    if obj is None:
        return None
    if hasattr(obj, "model_dump"):
        return obj.model_dump()
    if isinstance(obj, dict):
        return obj
    return str(obj)


def bot_config_to_public(doc_or_row: Any, *, include_audit: bool = False) -> dict[str, Any]:
    """统一 Mongo Document 与 PG Row 的 JSON 形态。"""
    raw_persona = dict(doc_or_row.persona) if getattr(doc_or_row, "persona", None) else None
    data = {
        "account": int(doc_or_row.account),
        "admins": list(doc_or_row.admins or []),
        "auto_accept_friend": bool(getattr(doc_or_row, "auto_accept_friend", False)),
        "auto_accept_group": bool(getattr(doc_or_row, "auto_accept_group", False)),
        "security": bool(getattr(doc_or_row, "security", False)),
        "taken_name": dict(doc_or_row.taken_name or {}),
        "drunk": dict(doc_or_row.drunk or {}),
        "disabled_plugins": list(doc_or_row.disabled_plugins or []),
        "community_roster_show_qq": bool(getattr(doc_or_row, "community_roster_show_qq", True)),
        "persona": raw_persona,
        "account_profile_effective": _effective_account_profile(int(doc_or_row.account), raw_persona),
        "group_style_enabled": bool(getattr(doc_or_row, "group_style_enabled", True)),
    }
    if include_audit:
        data["disabled_plugins_audit"] = list(getattr(doc_or_row, "disabled_plugins_audit", None) or [])
    return data


def _effective_account_profile(account: int, raw_persona: dict[str, Any] | None) -> dict[str, Any]:
    from pallas.product.persona.account_profile import resolve_account_persona_profile

    return resolve_account_persona_profile(raw_persona, int(account)).model_dump(mode="json")


async def bot_community_roster_show_qq_by_accounts(account_ids: list[int]) -> dict[int, bool]:
    """批量读取牛牛是否允许在社区名册展示 QQ；未建配置行视为 True。"""
    ids = sorted({int(x) for x in account_ids if int(x) > 0})
    if not ids:
        return {}
    backend = (get_db_backend() or "").lower()
    if _is_pg_backend(backend):
        from sqlalchemy import select

        from pallas.core.foundation.db.repository_pg import BotConfigRow, get_session

        async with get_session(read_only=True) as session:
            result = await session.execute(
                select(BotConfigRow.account, BotConfigRow.community_roster_show_qq).where(BotConfigRow.account.in_(ids))
            )
            out = {int(a): True for a in ids}
            for account, show_qq in result.all():
                out[int(account)] = bool(show_qq)
            return out
    if backend == "sqlite":
        from sqlalchemy import select

        from pallas.core.foundation.db.repository_pg.schema import BotConfigRow
        from pallas.core.foundation.db.sqlite_storage import get_sqlite_session

        async with get_sqlite_session() as session:
            result = await session.execute(
                select(BotConfigRow.account, BotConfigRow.community_roster_show_qq).where(BotConfigRow.account.in_(ids))
            )
            out = {int(a): True for a in ids}
            for account, show_qq in result.all():
                out[int(account)] = bool(show_qq)
            return out
    if backend != "mongodb":
        raise ValueError(f"不支持的 DB 后端: {backend}")
    from beanie.operators import In

    from pallas.core.foundation.db.modules import BotConfigModule

    out = {int(a): True for a in ids}
    docs = await BotConfigModule.find(In(BotConfigModule.account, ids)).to_list()
    for doc in docs:
        out[int(doc.account)] = bool(getattr(doc, "community_roster_show_qq", True))
    return out


def group_config_to_public(doc_or_row: Any, *, include_audit: bool = False) -> dict[str, Any]:
    from pallas.product.persona.compile_group_style import compile_group_style_snapshot

    sp = getattr(doc_or_row, "sing_progress", None)
    style_profile_raw = getattr(doc_or_row, "style_profile", None)
    bu = getattr(doc_or_row, "blocked_user_ids", None) or []
    blocked: list[int] = []
    for x in bu:
        try:
            blocked.append(int(x))
        except (TypeError, ValueError):
            continue
    snapshot = compile_group_style_snapshot(style_profile_raw if isinstance(style_profile_raw, dict) else None)
    data = {
        "group_id": int(doc_or_row.group_id),
        "roulette_mode": int(getattr(doc_or_row, "roulette_mode", 1)),
        "banned": bool(getattr(doc_or_row, "banned", False)),
        "sing_progress": _jsonable_sing_progress(sp),
        "disabled_plugins": list(doc_or_row.disabled_plugins or []),
        "blocked_user_ids": sorted(set(blocked)),
        "message_scrub_extra": list(getattr(doc_or_row, "message_scrub_extra", None) or []),
        "style_profile_snapshot": snapshot,
    }
    if include_audit:
        data["disabled_plugins_audit"] = list(getattr(doc_or_row, "disabled_plugins_audit", None) or [])
    return data


def user_config_to_public(doc_or_row: Any) -> dict[str, Any]:
    if isinstance(doc_or_row, tuple):
        doc_or_row = doc_or_row[0]
    return {
        "user_id": int(doc_or_row.user_id),
        "banned": bool(getattr(doc_or_row, "banned", False)),
        "banned_by": str(getattr(doc_or_row, "banned_by", "") or ""),
        "banned_at": int(getattr(doc_or_row, "banned_at", 0) or 0),
    }


def _is_pg_backend(name: str) -> bool:
    n = (name or "").lower()
    return n in ("postgresql", "postgres", "pg")


async def _pg_exact_row_count(model: type) -> int:
    from sqlalchemy import func, select

    from pallas.core.foundation.db.repository_pg import get_session

    async with get_session(read_only=True) as session:
        count = (await session.execute(select(func.count()).select_from(model))).scalar_one()
        return int(count)


async def _pg_estimate_row_count(model: type) -> int:
    from sqlalchemy import text

    from pallas.core.foundation.db.repository_pg import get_session

    table = getattr(model, "__table__", None)
    table_name = getattr(table, "name", None)
    if not table_name:
        return await _pg_exact_row_count(model)

    async with get_session(read_only=True) as session:
        estimate = (
            await session.execute(
                text("SELECT reltuples FROM pg_class WHERE oid = to_regclass(:table_name)"),
                {"table_name": table_name},
            )
        ).scalar_one_or_none()

    if estimate is None:
        return await _pg_exact_row_count(model)
    return max(0, int(float(estimate)))


async def list_all_bot_configs_public() -> list[dict[str, Any]]:
    backend = get_db_backend()
    if backend == "mongodb":
        from pallas.core.foundation.db.modules import BotConfigModule

        docs = await BotConfigModule.find().limit(_BOT_LIST_CAP).to_list()
        return [bot_config_to_public(d) for d in docs]
    if _is_pg_backend(backend):
        from sqlalchemy import select

        from pallas.core.foundation.db.repository_pg import BotConfigRow, get_session

        async with get_session(read_only=True) as session:
            result = await session.execute(select(BotConfigRow).limit(_BOT_LIST_CAP))
            rows = list(result.scalars().all())
        return [bot_config_to_public(r) for r in rows]
    if backend == "sqlite":
        from sqlalchemy import select

        from pallas.core.foundation.db.repository_pg.schema import BotConfigRow
        from pallas.core.foundation.db.sqlite_storage import get_sqlite_session

        async with get_sqlite_session() as session:
            result = await session.execute(select(BotConfigRow).limit(_BOT_LIST_CAP))
            rows = list(result.scalars().all())
        return [bot_config_to_public(row) for row in rows]
    raise ValueError(f"不支持的 DB 后端: {backend}")


async def list_group_configs_public(limit: int) -> list[dict[str, Any]]:
    cap = max(1, min(limit, _GROUP_LIST_CAP))
    backend = get_db_backend()
    if backend == "mongodb":
        from pallas.core.foundation.db.modules import GroupConfigModule

        docs = await GroupConfigModule.find().limit(cap).to_list()
        return [group_config_to_public(d) for d in docs]
    if _is_pg_backend(backend):
        from sqlalchemy import select

        from pallas.core.foundation.db.repository_pg import GroupConfigRow, get_session

        async with get_session(read_only=True) as session:
            result = await session.execute(select(GroupConfigRow).limit(cap))
            rows = list(result.scalars().all())
        return [group_config_to_public(r) for r in rows]
    if backend == "sqlite":
        from sqlalchemy import select

        from pallas.core.foundation.db.repository_pg.schema import GroupConfigRow
        from pallas.core.foundation.db.sqlite_storage import get_sqlite_session

        async with get_sqlite_session() as session:
            result = await session.execute(select(GroupConfigRow).limit(cap))
            rows = list(result.scalars().all())
        return [group_config_to_public(row) for row in rows]
    raise ValueError(f"不支持的 DB 后端: {backend}")


async def list_user_configs_public(limit: int) -> list[dict[str, Any]]:
    cap = max(1, min(limit, _USER_LIST_CAP))
    backend = get_db_backend()
    if backend == "mongodb":
        from pallas.core.foundation.db.modules import UserConfigModule

        docs = await UserConfigModule.find().limit(cap).to_list()
        return [user_config_to_public(d) for d in docs]
    if _is_pg_backend(backend):
        from sqlalchemy import select

        from pallas.core.foundation.db.repository_pg import UserConfigRow, get_session

        async with get_session(read_only=True) as session:
            result = await session.execute(select(UserConfigRow).limit(cap))
            rows = list(result.scalars().all())
        return [user_config_to_public(r) for r in rows]
    if backend == "sqlite":
        from sqlalchemy import select

        from pallas.core.foundation.db.repository_pg.schema import UserConfigRow
        from pallas.core.foundation.db.sqlite_storage import get_sqlite_session

        async with get_sqlite_session() as session:
            result = await session.execute(select(UserConfigRow).limit(cap))
            rows = list(result.scalars().all())
        return [user_config_to_public(row) for row in rows]
    raise ValueError(f"不支持的 DB 后端: {backend}")


async def list_group_configs_by_ids_public(group_ids: list[int]) -> dict[int, dict[str, Any]]:
    """按 group_id 列表批量读取群配置，返回 {group_id: config_dict}，用于按账号过滤群列表。"""
    if not group_ids:
        return {}
    ids = group_ids[:_GROUP_LIST_CAP]
    backend = get_db_backend()
    if backend == "mongodb":
        from pallas.core.foundation.db.modules import GroupConfigModule

        docs = await GroupConfigModule.find({"group_id": {"$in": ids}}).to_list()
        return {int(d.group_id): group_config_to_public(d) for d in docs}
    if _is_pg_backend(backend):
        from sqlalchemy import select

        from pallas.core.foundation.db.repository_pg import GroupConfigRow, get_session

        async with get_session(read_only=True) as session:
            result = await session.execute(select(GroupConfigRow).where(GroupConfigRow.group_id.in_(ids)))
            rows = list(result.scalars().all())
        return {int(r.group_id): group_config_to_public(r) for r in rows}
    if backend == "sqlite":
        from sqlalchemy import select

        from pallas.core.foundation.db.repository_pg.schema import GroupConfigRow
        from pallas.core.foundation.db.sqlite_storage import get_sqlite_session

        async with get_sqlite_session() as session:
            result = await session.execute(select(GroupConfigRow).where(GroupConfigRow.group_id.in_(ids)))
            rows = list(result.scalars().all())
        return {int(row.group_id): group_config_to_public(row) for row in rows}
    raise ValueError(f"不支持的 DB 后端: {backend}")


async def database_overview() -> dict[str, Any]:
    """只读元数据 + 行数估计，供管理页概览"""
    backend = get_db_backend()
    if backend == "mongodb":
        from pallas.core.foundation.db.modules import (
            BlackList,
            BlacklistAudit,
            BotConfigModule,
            Context,
            GroupConfigModule,
            ImageCache,
            Message,
            UserConfigModule,
        )

        async def _cnt(model: type, *, estimated: bool) -> int:
            coll = model.get_pymongo_collection()
            if estimated:
                return int(await coll.estimated_document_count())
            return int(await coll.count_documents({}))

        mongo_specs: list[tuple[str, str, type, bool]] = [
            ("config", "BotConfigModule", BotConfigModule, False),
            ("group_config", "GroupConfigModule", GroupConfigModule, False),
            ("user_config", "UserConfigModule", UserConfigModule, False),
            ("message", "Message", Message, True),
            ("context", "Context", Context, True),
            ("blacklist", "BlackList", BlackList, False),
            ("blacklist_audit", "BlacklistAudit", BlacklistAudit, False),
            ("image_cache", "ImageCache", ImageCache, True),
        ]
        counts = await asyncio.gather(*(_cnt(m, estimated=est) for _, _, m, est in mongo_specs))
        return {
            "backend": "mongodb",
            "collections": [
                {
                    "name": name,
                    "document": doc,
                    "count": count,
                    "count_estimated": estimated,
                }
                for (name, doc, _, estimated), count in zip(mongo_specs, counts, strict=True)
            ],
        }
    if _is_pg_backend(backend):
        from pallas.core.foundation.db.repository_pg import (
            BlacklistAuditRow,
            BlackListRow,
            BotConfigRow,
            ContextAnswerMessageRow,
            ContextAnswerRow,
            ContextBanRow,
            ContextRow,
            GroupConfigRow,
            ImageCacheRow,
            MessageRow,
            UserConfigRow,
        )

        tables: list[tuple[str, type, bool]] = [
            ("bot_config", BotConfigRow, False),
            ("group_config", GroupConfigRow, False),
            ("user_config", UserConfigRow, False),
            ("message", MessageRow, True),
            ("context", ContextRow, True),
            ("context_answer", ContextAnswerRow, True),
            ("context_answer_message", ContextAnswerMessageRow, True),
            ("context_ban", ContextBanRow, True),
            ("blacklist", BlackListRow, False),
            ("blacklist_audit", BlacklistAuditRow, False),
            ("image_cache", ImageCacheRow, True),
        ]

        counts = await asyncio.gather(
            *(
                _pg_estimate_row_count(model) if estimated else _pg_exact_row_count(model)
                for _, model, estimated in tables
            )
        )
        out = [
            {"table": name, "count": count, "count_estimated": estimated}
            for (name, _, estimated), count in zip(tables, counts, strict=True)
        ]
        return {"backend": "postgres", "tables": out}
    if backend == "sqlite":
        from sqlalchemy import func, select

        from pallas.core.foundation.db.repository_pg import (
            BlacklistAuditRow,
            BlackListRow,
            BotConfigRow,
            ContextAnswerMessageRow,
            ContextAnswerRow,
            ContextBanRow,
            ContextRow,
            GroupConfigRow,
            ImageCacheRow,
            MessageRow,
            UserConfigRow,
        )
        from pallas.core.foundation.db.sqlite_storage import get_sqlite_session

        tables: list[tuple[str, type]] = [
            ("bot_config", BotConfigRow),
            ("group_config", GroupConfigRow),
            ("user_config", UserConfigRow),
            ("message", MessageRow),
            ("context", ContextRow),
            ("context_answer", ContextAnswerRow),
            ("context_answer_message", ContextAnswerMessageRow),
            ("context_ban", ContextBanRow),
            ("blacklist", BlackListRow),
            ("blacklist_audit", BlacklistAuditRow),
            ("image_cache", ImageCacheRow),
        ]

        async with get_sqlite_session() as session:
            counts = []
            for _, model in tables:
                count = (await session.execute(select(func.count()).select_from(model))).scalar_one()
                counts.append(int(count))
        return {
            "backend": "sqlite",
            "tables": [
                {"table": name, "count": count, "count_estimated": False}
                for (name, _), count in zip(tables, counts, strict=True)
            ],
        }
    return {"backend": backend, "note": "未实现该后端的概览"}


# 控制台只读浏览白名单（大表仅概览，不做分页浏览）
_BROWSEABLE_TABLES = frozenset({"bot_config", "group_config", "user_config", "blacklist", "blacklist_audit"})
_OVERVIEW_ONLY_TABLES = frozenset({
    "message",
    "context",
    "context_answer",
    "context_answer_message",
    "context_ban",
    "image_cache",
})
_TABLE_ROW_PAGE_MAX = 100


async def database_health_view() -> dict[str, Any]:
    """控制台健康摘要：先短探测再返回快照。"""
    from pallas.core.foundation.db.db_health import probe_runtime_db_health
    from pallas.core.foundation.db.low_priority_writer import low_priority_writers_snapshot
    from pallas.core.foundation.db.schema_observability import schema_observability_snapshot
    from pallas.core.foundation.db.schema_registry import list_pg_schema_ensure_steps

    snap = await probe_runtime_db_health()
    data = snap.as_dict()
    data["backend"] = get_db_backend()
    data["updated_at_unix"] = snap.updated_at
    schema = schema_observability_snapshot()
    schema["registered_steps"] = list_pg_schema_ensure_steps() if data["backend"] != "sqlite" else []
    data["schema"] = schema
    data["low_priority_writers"] = low_priority_writers_snapshot()
    return data


async def database_tables_view() -> dict[str, Any]:
    """表白名单元数据 + 行数（复用 overview）。"""
    overview = await database_overview()
    backend = overview.get("backend")
    items: list[dict[str, Any]] = []
    if backend == "mongodb":
        for c in overview.get("collections") or []:
            name = str(c.get("name") or "")
            items.append({
                "name": name,
                "count": c.get("count"),
                "count_estimated": bool(c.get("count_estimated")),
                "browseable": name in _BROWSEABLE_TABLES,
                "overview_only": name in _OVERVIEW_ONLY_TABLES,
            })
    elif backend in {"postgres", "sqlite"}:
        for t in overview.get("tables") or []:
            name = str(t.get("table") or "")
            items.append({
                "name": name,
                "count": t.get("count"),
                "count_estimated": bool(t.get("count_estimated")),
                "browseable": name in _BROWSEABLE_TABLES,
                "overview_only": name in _OVERVIEW_ONLY_TABLES,
            })
    return {"backend": backend, "tables": items}


def normalize_console_table_name(table: str) -> str:
    name = (table or "").strip().lower()
    aliases = {
        "config": "bot_config",
        "bot_config": "bot_config",
        "group_config": "group_config",
        "user_config": "user_config",
        "blacklist": "blacklist",
        "blacklist_audit": "blacklist_audit",
    }
    if name not in aliases:
        raise ValueError(f"表不在只读白名单: {table}")
    return aliases[name]


async def list_console_table_rows(
    table: str,
    *,
    offset: int = 0,
    limit: int = 50,
) -> dict[str, Any]:
    """白名单表分页只读；大表拒绝。"""
    name = normalize_console_table_name(table)
    if name in _OVERVIEW_ONLY_TABLES:
        raise ValueError(f"表 {name} 仅支持概览，不支持分页浏览")
    if name not in _BROWSEABLE_TABLES:
        raise ValueError(f"表不在只读白名单: {table}")

    off = max(0, int(offset))
    lim = max(1, min(int(limit), _TABLE_ROW_PAGE_MAX))
    backend = get_db_backend()

    if name == "bot_config":
        rows = await list_all_bot_configs_public()
        page = rows[off : off + lim]
        return {"table": name, "offset": off, "limit": lim, "total": len(rows), "rows": page}
    if name == "group_config":
        rows = await list_group_configs_public(_GROUP_LIST_CAP)
        page = rows[off : off + lim]
        return {"table": name, "offset": off, "limit": lim, "total": len(rows), "rows": page}
    if name == "user_config":
        rows = await list_user_configs_public(_USER_LIST_CAP)
        page = rows[off : off + lim]
        return {"table": name, "offset": off, "limit": lim, "total": len(rows), "rows": page}
    if name == "blacklist":
        return await _list_blacklist_rows_public(offset=off, limit=lim, backend=backend)
    if name == "blacklist_audit":
        return await _list_blacklist_audit_rows_public(offset=off, limit=lim, backend=backend)

    raise ValueError(f"表不在只读白名单: {table}")


async def _list_blacklist_rows_public(*, offset: int, limit: int, backend: str) -> dict[str, Any]:
    if _is_pg_backend(backend):
        from sqlalchemy import func, select

        from pallas.core.foundation.db.repository_pg import BlackListRow, get_session

        async with get_session(read_only=True) as session:
            total = int((await session.execute(select(func.count()).select_from(BlackListRow))).scalar_one())
            result = await session.execute(
                select(BlackListRow).order_by(BlackListRow.group_id).offset(offset).limit(limit)
            )
            rows = [
                {
                    "group_id": int(r.group_id),
                    "answers_count": len(r.answers or []),
                    "answers_reserve_count": len(getattr(r, "answers_reserve", None) or []),
                }
                for r in result.scalars().all()
            ]
        return {"table": "blacklist", "offset": offset, "limit": limit, "total": total, "rows": rows}

    if backend == "sqlite":
        from sqlalchemy import func, select

        from pallas.core.foundation.db.repository_pg.schema import BlackListRow
        from pallas.core.foundation.db.sqlite_storage import get_sqlite_session

        async with get_sqlite_session() as session:
            total = int((await session.execute(select(func.count()).select_from(BlackListRow))).scalar_one())
            result = await session.execute(
                select(BlackListRow).order_by(BlackListRow.group_id).offset(offset).limit(limit)
            )
            rows = [
                {
                    "group_id": int(row.group_id),
                    "answers_count": len(row.answers or []),
                    "answers_reserve_count": len(getattr(row, "answers_reserve", None) or []),
                }
                for row in result.scalars().all()
            ]
        return {"table": "blacklist", "offset": offset, "limit": limit, "total": total, "rows": rows}
    if backend != "mongodb":
        raise ValueError(f"不支持的 DB 后端: {backend}")

    from pallas.core.foundation.db.modules import BlackList

    total = int(await BlackList.find_all().count())
    docs = await BlackList.find_all().skip(offset).limit(limit).to_list()
    rows = [
        {
            "group_id": int(d.group_id),
            "answers_count": len(d.answers or []),
            "answers_reserve_count": len(getattr(d, "answers_reserve", None) or []),
        }
        for d in docs
    ]
    return {"table": "blacklist", "offset": offset, "limit": limit, "total": total, "rows": rows}


def _blacklist_audit_row_public(row: Any) -> dict[str, Any]:
    audit_id = getattr(row, "id", None)
    if isinstance(audit_id, int):
        public_id: int | str = int(audit_id)
    else:
        public_id = str(audit_id) if audit_id is not None else ""
    raw_group_id = getattr(row, "group_id", None)
    return {
        "id": public_id,
        "target_type": str(getattr(row, "target_type", "") or ""),
        "target_id": int(getattr(row, "target_id", 0) or 0),
        "group_id": int(raw_group_id) if raw_group_id is not None else None,
        "action": str(getattr(row, "action", "") or ""),
        "operator": str(getattr(row, "operator", "") or ""),
        "reason": str(getattr(row, "reason", "") or ""),
        "created_at": int(getattr(row, "created_at", 0) or 0),
    }


async def _list_blacklist_audit_rows_public(*, offset: int, limit: int, backend: str) -> dict[str, Any]:
    if _is_pg_backend(backend):
        from sqlalchemy import func, select

        from pallas.core.foundation.db.repository_pg import BlacklistAuditRow, get_session

        async with get_session(read_only=True) as session:
            total = int((await session.execute(select(func.count()).select_from(BlacklistAuditRow))).scalar_one())
            result = await session.execute(
                select(BlacklistAuditRow)
                .order_by(BlacklistAuditRow.created_at.desc(), BlacklistAuditRow.id.desc())
                .offset(offset)
                .limit(limit)
            )
            rows = [_blacklist_audit_row_public(row) for row in result.scalars().all()]
        return {"table": "blacklist_audit", "offset": offset, "limit": limit, "total": total, "rows": rows}
    if backend == "sqlite":
        from sqlalchemy import func, select

        from pallas.core.foundation.db.repository_pg.schema import BlacklistAuditRow
        from pallas.core.foundation.db.sqlite_storage import get_sqlite_session

        async with get_sqlite_session() as session:
            total = int((await session.execute(select(func.count()).select_from(BlacklistAuditRow))).scalar_one())
            result = await session.execute(
                select(BlacklistAuditRow)
                .order_by(BlacklistAuditRow.created_at.desc(), BlacklistAuditRow.id.desc())
                .offset(offset)
                .limit(limit)
            )
            rows = [_blacklist_audit_row_public(row) for row in result.scalars().all()]
        return {"table": "blacklist_audit", "offset": offset, "limit": limit, "total": total, "rows": rows}

    if backend != "mongodb":
        raise ValueError(f"不支持的 DB 后端: {backend}")

    from pallas.core.foundation.db.modules import BlacklistAudit

    total = int(await BlacklistAudit.find_all().count())
    docs = await BlacklistAudit.find_all().sort([("created_at", -1), ("_id", -1)]).skip(offset).limit(limit).to_list()
    rows = [_blacklist_audit_row_public(doc) for doc in docs]
    return {"table": "blacklist_audit", "offset": offset, "limit": limit, "total": total, "rows": rows}


_MONGO_AGG_COLLECTIONS: dict[str, type] = {}
_SAFE_AGG_OPS = frozenset({"$match", "$project", "$sort", "$limit", "$skip"})


def _mongo_agg_models() -> dict[str, type]:
    if _MONGO_AGG_COLLECTIONS:
        return _MONGO_AGG_COLLECTIONS
    from pallas.core.foundation.db.modules import (
        BlackList,
        BlacklistAudit,
        BotConfigModule,
        Context,
        GroupConfigModule,
        ImageCache,
        Message,
        UserConfigModule,
    )

    _MONGO_AGG_COLLECTIONS.update({
        "config": BotConfigModule,
        "group_config": GroupConfigModule,
        "user_config": UserConfigModule,
        "message": Message,
        "context": Context,
        "blacklist": BlackList,
        "blacklist_audit": BlacklistAudit,
        "image_cache": ImageCache,
    })
    return _MONGO_AGG_COLLECTIONS


def _validate_mongo_aggregate_pipeline(pipeline: list[Any]) -> None:
    if len(pipeline) > 16:
        raise ValueError("pipeline 阶段数不得超过 16")
    for i, stage in enumerate(pipeline):
        if not isinstance(stage, dict):
            raise ValueError(f"阶段 {i} 必须为 JSON 对象")
        if len(stage) != 1:
            raise ValueError(f"阶段 {i} 只能包含一个顶层操作符（如仅 $match）")
        op = next(iter(stage))
        if op not in _SAFE_AGG_OPS:
            raise ValueError(f"不允许的聚合阶段: {op}（仅允许 $match/$project/$sort/$limit/$skip）")
        if op == "$limit":
            lim = stage["$limit"]
            if not isinstance(lim, int) or not (1 <= lim <= 500):
                raise ValueError("$limit 须为 1..500 的整数")
        if op == "$skip":
            sk = stage["$skip"]
            if not isinstance(sk, int) or not (0 <= sk <= 100_000):
                raise ValueError("$skip 须为 0..100000 的整数")


async def mongo_aggregate_console(*, collection: str, pipeline: list[Any]) -> list[dict[str, Any]]:
    """控制台用受限 aggregate"""
    backend = get_db_backend()
    if backend != "mongodb":
        raise ValueError("当前数据库后端不是 MongoDB，不支持 aggregate 管道")
    name = (collection or "").strip()
    models = _mongo_agg_models()
    if name not in models:
        raise ValueError("集合名不在允许列表（与概览页各集合一致）")
    _validate_mongo_aggregate_pipeline(pipeline)
    coll = models[name].get_pymongo_collection()
    capped: list[Any] = list(pipeline) + [{"$limit": 200}]
    cursor = coll.aggregate(capped, allowDiskUse=False)
    out: list[dict[str, Any]] = []
    n = 0
    async for doc in cursor:
        out.append(dict(doc))
        n += 1
        if n >= 200:
            break
    return out


def pallas_protocol_snapshot() -> dict[str, Any] | None:
    """
    pallas_protocol 插件已 **由 NoneBot 加载** 时返回元数据 + 账号列表；未加载为 None。
    不直接 import 插件包，避免在未加载时执行其 __init__ 重复挂路由。
    合法模块名取自插件注册表，contract 子模块按已加载模块名动态导入。
    """
    import importlib

    from nonebot import get_loaded_plugins

    from pallas.core.platform.bot_runtime.plugin_matrix import PROTOCOL_MODULE_NAMES

    for p in get_loaded_plugins():
        mod = getattr(p, "module", None)
        mname = getattr(mod, "__name__", "")
        if mname not in PROTOCOL_MODULE_NAMES:
            continue
        cfg = getattr(mod, "plugin_config", None)
        mgr = getattr(mod, "manager", None)
        if cfg is None or mgr is None:
            return None
        contract = importlib.import_module(f"{mname}.contract")
        resolve_public_mount_path = contract.resolve_public_mount_path

        path = resolve_public_mount_path(
            path_override=str(getattr(cfg, "pallas_protocol_webui_path", "") or ""),
            implementation_slug=str(getattr(cfg, "pallas_protocol_web_implementation", "") or ""),
        )
        try:
            accounts = mgr.list_accounts()
        except Exception:  # noqa: BLE001
            accounts = []
        try:
            from pallas.console.webui.console_login import is_console_auth_configured

            auth_ok = is_console_auth_configured()
        except Exception:  # noqa: BLE001
            auth_ok = False
        return {
            "plugin": "pb_protocol",
            "webui_enabled": bool(getattr(cfg, "pallas_protocol_webui_enabled", False)),
            "webui_path": path,
            "console_auth_configured": auth_ok,
            "accounts": accounts,
        }
    return None

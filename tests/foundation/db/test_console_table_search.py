from __future__ import annotations

import pytest

from pallas.core.foundation.db import pallas_console_data as data


async def check_audit_search():
    # A newer nonmatch precedes older matches: filtering must happen before pagination.
    page = await data.list_console_table_rows("blacklist_audit", q=" 10001 ", limit=1)
    assert page["query"] == "10001"
    assert page["total"] == 2
    assert page["rows"][0]["reason"] == "literal %_ reason"
    older = await data.list_console_table_rows("blacklist_audit", q="10001", offset=1, limit=1)
    assert older["rows"][0]["target_id"] == 10001
    literal = await data.list_console_table_rows("blacklist_audit", q="%_")
    assert literal["total"] == 1
    assert literal["rows"][0]["reason"] == "literal %_ reason"
    assert (await data.list_console_table_rows("blacklist_audit", q="SYSTEM:RAGE"))["total"] == 1
    assert (await data.list_console_table_rows("blacklist_audit", q="["))["total"] == 0
    assert (await data.list_console_table_rows("blacklist_audit", q="解禁"))["total"] == 1
    latest = await data.latest_blacklist_audit_rows("user::10001,group_user:10001:10002")
    assert [(row["target_id"], row["action"]) for row in latest] == [(10002, "unban"), (10001, "ban")]
    with pytest.raises(ValueError, match="无效"):
        await data.latest_blacklist_audit_rows("group_user::10002")


AUDIT_ROWS = [
    {
        "target_type": "user",
        "target_id": 10001,
        "action": "ban",
        "operator": "webui",
        "reason": "old reason",
        "created_at": 1,
    },
    {
        "target_type": "group_user",
        "target_id": 10002,
        "group_id": 10001,
        "action": "unban",
        "operator": "system:rage",
        "reason": "literal %_ reason",
        "created_at": 2,
    },
    {
        "target_type": "group",
        "target_id": 10003,
        "action": "ban",
        "operator": "webui",
        "reason": "literal ab reason",
        "created_at": 3,
    },
]


@pytest.mark.asyncio
async def test_sqlite_search_before_pagination(monkeypatch, tmp_path):
    from pallas.core.foundation.db.repository_pg.schema import BlacklistAuditRow, BlackListRow
    from pallas.core.foundation.db.sqlite_storage import (
        dispose_sqlite_storage,
        get_sqlite_session,
        init_sqlite_storage,
    )

    monkeypatch.setattr(data, "get_db_backend", lambda: "sqlite")
    await init_sqlite_storage(tmp_path / "search.sqlite3")
    try:
        async with get_sqlite_session() as session:
            session.add_all(BlacklistAuditRow(**row) for row in AUDIT_ROWS)
            session.add_all([BlackListRow(group_id=10001), BlackListRow(group_id=10002)])
            await session.commit()
        await check_audit_search()
        result = await data.list_console_table_rows("blacklist", q="10002")
        assert result["total"] == 1
        assert result["rows"][0]["group_id"] == 10002
    finally:
        await dispose_sqlite_storage()


@pytest.mark.asyncio
async def test_mongo_search_before_pagination(beanie_fixture, monkeypatch):
    from pallas.core.foundation.db.modules import BlackList, BlacklistAudit

    monkeypatch.setattr(data, "get_db_backend", lambda: "mongodb")
    for row in AUDIT_ROWS:
        await BlacklistAudit(**row).insert()
    await BlackList(group_id=10001).insert()
    await BlackList(group_id=10002).insert()
    # mongomock_motor exposes a synchronous aggregate cursor factory;
    # production AsyncMongoClient (Beanie 2) awaits that factory.
    collection = BlacklistAudit.get_pymongo_collection()
    motor_aggregate = collection.aggregate

    async def aggregate(*args, **kwargs):
        return motor_aggregate(*args, **kwargs)

    monkeypatch.setattr(collection, "aggregate", aggregate)
    await check_audit_search()
    result = await data.list_console_table_rows("blacklist", q="10002")
    assert result["total"] == 1
    assert result["rows"][0]["group_id"] == 10002


@pytest.mark.asyncio
async def test_config_search_filters_public_rows_before_paging(monkeypatch):
    async def rows(_limit):
        return [{"user_id": 1, "banned": False}, {"user_id": 2, "banned": True}]

    monkeypatch.setattr(data, "list_user_configs_public", rows)
    result = await data.list_console_table_rows("user_config", q="true", limit=1)
    assert result["rows"] == [{"user_id": 2, "banned": True}]
    with pytest.raises(ValueError, match="白名单"):
        await data.list_console_table_rows("message", q="private")

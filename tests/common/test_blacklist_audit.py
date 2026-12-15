from __future__ import annotations

import inspect

import pytest


@pytest.fixture
async def sqlite_audit_runtime(tmp_path, monkeypatch):
    import pallas.core.foundation.db as db
    from pallas.core.foundation.db import blacklist_audit as audit
    from pallas.core.foundation.db import pallas_console_data, runtime, sqlite_storage

    monkeypatch.setattr(db, "get_db_backend", lambda: "sqlite")
    monkeypatch.setattr(runtime, "get_db_backend", lambda: "sqlite")
    monkeypatch.setattr(audit, "get_db_backend", lambda: "sqlite")
    monkeypatch.setattr(pallas_console_data, "get_db_backend", lambda: "sqlite")
    monkeypatch.setattr(sqlite_storage, "PROJECT_ROOT", tmp_path)
    await sqlite_storage.dispose_sqlite_storage()
    await db.init_sqlite_db()
    yield
    await sqlite_storage.dispose_sqlite_storage()


@pytest.mark.asyncio
async def test_group_blacklist_operations_keep_audit_history(beanie_fixture):
    from pallas.core.foundation.config import GroupConfig

    assert "operator" in inspect.signature(GroupConfig.ban).parameters
    from pallas.core.foundation.db.modules import BlacklistAudit

    group = GroupConfig(7001)
    await group.ban(operator="u:3023094357", reason="手动拉黑群")
    await group.add_blocked_users(
        [123456],
        operator="system:rage",
        reason="持续对 Bot 辱骂/脏话攻击（多次触发静默）",
    )
    await group.unban(operator="webui", reason="WebUI 解除群封禁")

    rows = await BlacklistAudit.find_all().sort("created_at").to_list()
    assert [(row.target_type, row.action, row.operator) for row in rows] == [
        ("group", "ban", "u:3023094357"),
        ("group_user", "ban", "system:rage"),
        ("group", "unban", "webui"),
    ]
    assert rows[1].group_id == 7001
    assert rows[1].target_id == 123456
    assert rows[1].reason == "持续对 Bot 辱骂/脏话攻击（多次触发静默）"


@pytest.mark.asyncio
async def test_console_can_browse_blacklist_audit_rows(beanie_fixture):
    from pallas.core.foundation.db.blacklist_audit import record_blacklist_audit
    from pallas.core.foundation.db.pallas_console_data import list_console_table_rows

    await record_blacklist_audit(
        target_type="group_user",
        target_id=123456,
        group_id=7001,
        action="ban",
        operator="system:rage",
        reason="脏话自动拉黑",
        created_at=100,
    )

    data = await list_console_table_rows("blacklist_audit")
    assert data["total"] == 1
    assert data["rows"] == [
        {
            "id": data["rows"][0]["id"],
            "target_type": "group_user",
            "target_id": 123456,
            "group_id": 7001,
            "action": "ban",
            "operator": "system:rage",
            "reason": "脏话自动拉黑",
            "created_at": 100,
        }
    ]


@pytest.mark.asyncio
async def test_global_user_blacklist_audit_keeps_reason(beanie_fixture):
    from pallas.core.foundation.config import UserConfig
    from pallas.core.foundation.db.modules import BlacklistAudit

    await UserConfig(765432).ban(operator="u:3023094357", reason="命令拉黑用户")

    row = await BlacklistAudit.find_one(BlacklistAudit.target_type == "user")
    assert row is not None
    assert row.target_id == 765432
    assert row.group_id is None
    assert row.reason == "命令拉黑用户"


@pytest.mark.asyncio
async def test_sqlite_blacklist_operations_write_and_browse_audit_rows(sqlite_audit_runtime) -> None:
    from pallas.core.foundation.config import GroupConfig, UserConfig
    from pallas.core.foundation.db.pallas_console_data import list_console_table_rows

    await UserConfig(765433).ban(operator="u:3023094357", reason="SQLite user audit")
    await GroupConfig(7002).add_blocked_users(
        [123457],
        operator="system:sqlite-test",
        reason="SQLite group audit",
    )

    result = await list_console_table_rows("blacklist_audit")

    assert result["total"] == 2
    assert [
        (row["target_type"], row["target_id"], row["group_id"], row["operator"], row["reason"])
        for row in result["rows"]
    ] == [
        ("group_user", 123457, 7002, "system:sqlite-test", "SQLite group audit"),
        ("user", 765433, None, "u:3023094357", "SQLite user audit"),
    ]

from __future__ import annotations

import os
from unittest.mock import AsyncMock, Mock

import pytest


@pytest.fixture
async def sqlite_console_database(tmp_path):
    from pallas.core.foundation.db import sqlite_storage
    from pallas.core.foundation.db.repository_pg.schema import (
        BlacklistAuditRow,
        BlackListRow,
        BotConfigRow,
        GroupConfigRow,
        UserConfigRow,
    )

    database = tmp_path / "console.sqlite3"
    await sqlite_storage.init_sqlite_storage(database)
    async with sqlite_storage.get_sqlite_session() as session:
        session.add_all([
            BotConfigRow(account=10001, admins=[10002], community_roster_show_qq=False),
            GroupConfigRow(group_id=20001, blocked_user_ids=[10003]),
            UserConfigRow(user_id=10003, banned=True, banned_by="10001", banned_at=123),
            BlackListRow(group_id=20001, answers=["answer"], answers_reserve=[]),
            BlacklistAuditRow(
                target_type="user",
                target_id=10003,
                group_id=20001,
                action="ban",
                reason="test",
                operator="10001",
                created_at=456,
            ),
        ])
        await session.commit()

    try:
        yield database
    finally:
        await sqlite_storage.dispose_sqlite_storage()


@pytest.mark.asyncio
async def test_sqlite_backend_view_and_probe_use_the_real_database_file(sqlite_console_database, monkeypatch) -> None:
    from pallas.core.foundation.db import backend_config

    monkeypatch.setattr(backend_config, "_raw", lambda key, default="": "sqlite" if key == "DB_BACKEND" else default)
    monkeypatch.setattr(backend_config, "get_db_backend", lambda: "sqlite")

    view = backend_config.build_backend_config_view()
    probe = await backend_config.probe_db_backend({"backend": "sqlite"})

    assert view["active_backend"] == "sqlite"
    assert view["backend"] == "sqlite"
    assert view["sqlite"]["path"] == str(sqlite_console_database.resolve())
    assert view["sqlite"]["exists"] is True
    assert view["sqlite"]["selectable"] is True
    assert probe["ok"] is True
    assert "sqlite" in probe["detail"].lower()


@pytest.mark.asyncio
async def test_sqlite_probe_accepts_missing_file_for_fresh_switch(tmp_path, monkeypatch) -> None:
    from pallas.core.foundation.db import backend_config, sqlite_storage

    missing = tmp_path / "data" / "pallas.sqlite3"
    monkeypatch.setattr(sqlite_storage, "sqlite_database_path", lambda: missing)

    result = await backend_config.probe_db_backend({"backend": "sqlite"})

    assert result["ok"] is True
    assert "新建" in result["detail"]
    assert not missing.exists()


@pytest.mark.asyncio
async def test_sqlite_probe_rejects_invalid_file_without_rewriting_it(
    sqlite_console_database, monkeypatch, tmp_path
) -> None:
    from pallas.core.foundation.db import backend_config, sqlite_storage

    invalid_file = tmp_path / "not-pallas.sqlite3"
    original_contents = b"not a Pallas database"
    invalid_file.write_bytes(original_contents)
    monkeypatch.setattr(sqlite_storage, "sqlite_database_path", lambda: invalid_file)

    result = await backend_config.probe_db_backend({"backend": "sqlite"})

    assert result["ok"] is False
    assert invalid_file.read_bytes() == original_contents


def test_sqlite_is_allowed_for_backend_selection_and_probe() -> None:
    from packages.pb_webui.db_api import _DbBackendBody, _DbBackendProbeBody

    assert _DbBackendBody.model_validate({"backend": "sqlite"}).backend == "sqlite"
    assert _DbBackendProbeBody.model_validate({"backend": "sqlite"}).backend == "sqlite"


@pytest.mark.asyncio
async def test_sqlite_console_data_reads_the_real_database_file(sqlite_console_database, monkeypatch) -> None:
    from pallas.core.foundation.db import pallas_console_data

    monkeypatch.setattr(pallas_console_data, "get_db_backend", lambda: "sqlite")

    bots = await pallas_console_data.list_all_bot_configs_public()
    roster = await pallas_console_data.bot_community_roster_show_qq_by_accounts([10001, 10004])
    groups = await pallas_console_data.list_group_configs_by_ids_public([20001])
    users = await pallas_console_data.list_user_configs_public(10)
    overview = await pallas_console_data.database_overview()
    tables = await pallas_console_data.database_tables_view()
    bot_rows = await pallas_console_data.list_console_table_rows("bot_config")
    blacklist_rows = await pallas_console_data.list_console_table_rows("blacklist")
    audit_rows = await pallas_console_data.list_console_table_rows("blacklist_audit")

    assert bots[0]["account"] == 10001
    assert roster == {10001: False, 10004: True}
    assert groups[20001]["group_id"] == 20001
    assert users[0]["user_id"] == 10003
    assert overview["backend"] == "sqlite"
    assert {table["table"] for table in overview["tables"]} >= {"bot_config", "group_config", "user_config"}
    assert {table["name"] for table in tables["tables"]} >= {"bot_config", "blacklist", "blacklist_audit"}
    assert bot_rows["rows"][0]["account"] == 10001
    assert blacklist_rows["rows"][0]["group_id"] == 20001
    assert audit_rows["rows"][0]["target_id"] == 10003


@pytest.mark.asyncio
async def test_sqlite_console_health_probes_the_initialized_database(sqlite_console_database, monkeypatch) -> None:
    from pallas.core.foundation.db import pallas_console_data
    from pallas.core.foundation.db.db_health import reset_db_health_for_tests

    monkeypatch.setattr(pallas_console_data, "get_db_backend", lambda: "sqlite")
    monkeypatch.setattr("pallas.core.foundation.db.get_db_backend", lambda: "sqlite")
    reset_db_health_for_tests()
    health = await pallas_console_data.database_health_view()

    assert health["backend"] == "sqlite"
    assert health["status"] == "healthy"


@pytest.mark.asyncio
async def test_sqlite_database_switch_to_pg_requires_restart_without_rebinding(
    sqlite_console_database, monkeypatch
) -> None:
    from pallas.core.foundation.db import runtime_rebind

    dispose_pg = AsyncMock()
    init_db = AsyncMock()
    apply_settings = Mock()
    monkeypatch.setattr(runtime_rebind, "get_db_backend", lambda: "sqlite")
    monkeypatch.setattr(
        "pallas.core.foundation.config.repo_settings.apply_repo_settings_to_environ",
        apply_settings,
    )
    monkeypatch.setattr("pallas.core.foundation.db.repository_pg.dispose_pg", dispose_pg)
    monkeypatch.setattr("pallas.core.foundation.db.init_db", init_db)
    monkeypatch.setenv("DB_BACKEND", "sqlite")

    result = await runtime_rebind.try_rebind_runtime_backend("postgresql")

    assert result["ok"] is False
    assert result["hot_ready"] is False
    assert result["restart_required"] is True
    assert result["previous"] == "sqlite"
    assert result["backend"] == "postgresql"
    dispose_pg.assert_not_awaited()
    init_db.assert_not_awaited()
    apply_settings.assert_not_called()
    assert os.environ["DB_BACKEND"] == "sqlite"


@pytest.mark.asyncio
async def test_sqlite_lifecycle_api_catalog_and_policies(sqlite_console_database, monkeypatch) -> None:
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from packages.pb_webui import db_lifecycle_api
    from packages.pb_webui.config import Config

    monkeypatch.setattr("pallas.core.foundation.db.runtime.get_db_backend", lambda: "sqlite")
    monkeypatch.setattr(db_lifecycle_api, "_service", None)
    app = FastAPI()
    db_lifecycle_api.register_db_lifecycle_router(app, x="/pallas/api", plugin_config=Config())

    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    ) as client:
        catalog = await client.get("/pallas/api/db/lifecycle/catalog")
        policies = await client.get("/pallas/api/db/lifecycle/policies")

    assert catalog.status_code == 200
    assert catalog.json()["data"]["backend"] == "sqlite"
    assert policies.status_code == 200

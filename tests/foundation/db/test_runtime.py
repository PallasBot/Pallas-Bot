from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from pallas.core.foundation.db.runtime import (
    get_db_backend,
    is_mongodb_backend,
    is_postgresql_backend,
    normalize_db_backend_name,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("mongodb", "mongodb"),
        ("mongo", "mongodb"),
        ("postgresql", "postgresql"),
        ("pg", "postgresql"),
        ("POSTGRES", "postgresql"),
        ("", "postgresql"),
    ],
)
def test_normalize_db_backend_name(raw: object, expected: str) -> None:
    assert normalize_db_backend_name(raw) == expected


def test_get_db_backend_defaults_to_postgresql(monkeypatch: pytest.MonkeyPatch) -> None:
    assert normalize_db_backend_name(None) == "postgresql"
    monkeypatch.delenv("DB_BACKEND", raising=False)
    monkeypatch.setattr(
        "nonebot.get_driver",
        lambda: SimpleNamespace(config=SimpleNamespace()),
    )
    assert get_db_backend() == "postgresql"


def test_backend_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_BACKEND", "postgresql")
    assert is_postgresql_backend()
    assert not is_mongodb_backend()


def test_cfg_bool_parses_common_truthy() -> None:
    from pallas.core.foundation.db import _cfg_bool

    with patch("pallas.core.foundation.db._cfg", side_effect=lambda key, default="": "true"):
        assert _cfg_bool("PG_AUTO_CREATE_DB") is True
    with patch("pallas.core.foundation.db._cfg", side_effect=lambda key, default="": "0"):
        assert _cfg_bool("PG_AUTO_CREATE_DB") is False


@pytest.mark.asyncio
async def test_pg_read_session_closes_when_acquisition_cancelled(monkeypatch):
    import asyncio

    from pallas.core.foundation.db.repository_pg import lifecycle

    session = AsyncMock()
    session.connection.side_effect = asyncio.CancelledError
    monkeypatch.setattr(lifecycle, "_session_factory", lambda: session)
    with pytest.raises(asyncio.CancelledError):
        async with lifecycle.get_session(read_only=True):
            pytest.fail("connection acquisition failed")
    session.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_pg_session_diagnostics_do_not_block_cleanup(monkeypatch):
    from pallas.core.foundation.db import pool_diagnostics
    from pallas.core.foundation.db.repository_pg import lifecycle

    session = AsyncMock()
    monkeypatch.setattr(lifecycle, "_session_factory", lambda: session)
    clock = MagicMock(side_effect=[0, 0.001, 0, 1])
    monkeypatch.setattr(lifecycle, "time", SimpleNamespace(monotonic=clock))
    lookup = MagicMock(side_effect=OSError("stat failed"))
    monkeypatch.setattr(pool_diagnostics, "repo_env_raw_value", lookup)
    async with lifecycle.get_session():
        pass
    lookup.assert_not_called()
    async with lifecycle.get_session():
        pass
    lookup.assert_called_once()
    assert session.close.await_count == 2


@pytest.mark.asyncio
async def test_try_enable_pg_stat_statements_failure_does_not_raise() -> None:
    from pallas.core.foundation.db.repository_pg import try_enable_pg_stat_statements

    engine = MagicMock()
    begin_cm = AsyncMock()
    begin_cm.__aenter__.side_effect = RuntimeError("permission denied to create extension")
    begin_cm.__aexit__.return_value = None
    engine.begin.return_value = begin_cm

    assert await try_enable_pg_stat_statements(engine) is False


@pytest.mark.asyncio
async def test_init_postgresql_skips_auto_create_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.core.foundation import db as db_mod

    values = {
        "PG_HOST": "127.0.0.1",
        "PG_PORT": "5432",
        "PG_USER": "pallas",
        "PG_PASSWORD": "pallas",
        "PG_DB": "PallasBot",
        "PG_POOL_SIZE": "2",
        "PG_MAX_OVERFLOW": "1",
        "PG_POOL_RECYCLE": "1800",
        "PG_AUTO_CREATE_DB": "false",
    }
    monkeypatch.setattr(db_mod, "_cfg", lambda key, default="": values.get(key, default))

    urls: list[str] = []

    def fake_create_async_engine(url, **kwargs):
        urls.append(str(url))
        engine = MagicMock()
        engine.dispose = AsyncMock()
        return engine

    with (
        patch("sqlalchemy.ext.asyncio.create_async_engine", side_effect=fake_create_async_engine),
        patch("pallas.core.foundation.db.repository_pg.init_pg", new_callable=AsyncMock) as init_pg,
        patch(
            "pallas.core.foundation.db.repository_pg.try_enable_pg_stat_statements",
            new_callable=AsyncMock,
            return_value=False,
        ) as try_enable_pg_statements,
        patch("nonebot.get_driver", side_effect=RuntimeError("no driver")),
    ):
        await db_mod.init_postgresql_db()
        init_pg.assert_awaited_once()
        try_enable_pg_statements.assert_not_awaited()

    assert all("/postgres" not in url for url in urls)
    assert any(url.endswith("/PallasBot") for url in urls)


@pytest.mark.asyncio
async def test_init_postgresql_enables_pg_stat_statements_only_when_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pallas.core.foundation import db as db_mod

    values = {
        "PG_HOST": "127.0.0.1",
        "PG_PORT": "5432",
        "PG_USER": "pallas",
        "PG_PASSWORD": "pallas",
        "PG_DB": "PallasBot",
        "PG_STAT_STATEMENTS_ENABLED": "true",
    }
    monkeypatch.setattr(db_mod, "_cfg", lambda key, default="": values.get(key, default))

    def fake_create_async_engine(*_args, **_kwargs):
        engine = MagicMock()
        engine.dispose = AsyncMock()
        return engine

    with (
        patch("sqlalchemy.ext.asyncio.create_async_engine", side_effect=fake_create_async_engine),
        patch("pallas.core.foundation.db.repository_pg.init_pg", new_callable=AsyncMock),
        patch(
            "pallas.core.foundation.db.repository_pg.try_enable_pg_stat_statements",
            new_callable=AsyncMock,
            return_value=True,
        ) as try_enable_pg_statements,
        patch("nonebot.get_driver", side_effect=RuntimeError("no driver")),
    ):
        await db_mod.init_postgresql_db()

    try_enable_pg_statements.assert_awaited_once()

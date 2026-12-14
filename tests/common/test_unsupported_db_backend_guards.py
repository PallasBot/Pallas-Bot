from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest


@pytest.mark.asyncio
async def test_public_init_db_requires_explicit_sqlite_configuration(tmp_path, monkeypatch) -> None:
    import pallas.core.foundation.db as db
    from pallas.core.foundation.db import sqlite_storage

    monkeypatch.setattr(db, "get_db_backend", lambda: "postgresql")
    monkeypatch.setattr("pallas.core.foundation.db.runtime.get_db_backend", lambda: "postgresql")
    monkeypatch.setattr(sqlite_storage, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr("pallas.core.platform.shard.startup_guard.sharding_enabled", lambda: False)

    with pytest.raises(RuntimeError, match="explicit DB_BACKEND=sqlite"):
        await db.init_db("sqlite")

    assert not (tmp_path / "data" / "pallas.sqlite3").exists()


@pytest.mark.asyncio
async def test_runtime_rebind_rejects_sqlite_before_disposing_or_mutating_backend(monkeypatch) -> None:
    from pallas.core.foundation.db import runtime_rebind as mod

    dispose_pg = AsyncMock()
    init_db = AsyncMock()
    apply_settings = Mock()
    monkeypatch.setattr(mod, "get_db_backend", lambda: "postgresql")
    monkeypatch.setattr(
        "pallas.core.foundation.config.repo_settings.apply_repo_settings_to_environ",
        apply_settings,
    )
    monkeypatch.setattr("pallas.core.foundation.db.repository_pg.dispose_pg", dispose_pg)
    monkeypatch.setattr("pallas.core.foundation.db.init_db", init_db)
    monkeypatch.setattr(
        "pallas.core.foundation.db.db_health.probe_runtime_db_health",
        AsyncMock(return_value=SimpleNamespace(status="healthy")),
    )
    monkeypatch.setenv("DB_BACKEND", "postgresql")

    result = await mod.try_rebind_runtime_backend("sqlite")

    assert result["ok"] is False
    assert result["restart_required"] is True
    assert result["backend"] == "sqlite"
    assert result["error_type"] == "RuntimeError"
    dispose_pg.assert_not_awaited()
    init_db.assert_not_awaited()
    apply_settings.assert_not_called()
    assert os.environ["DB_BACKEND"] == "postgresql"


def test_sqlite_core_repository_factories_are_registered_when_configured(monkeypatch) -> None:
    import pallas.core.foundation.db as db

    monkeypatch.setattr(db, "get_db_backend", lambda: "sqlite")
    monkeypatch.setattr("pallas.core.foundation.db.runtime.get_db_backend", lambda: "sqlite")
    monkeypatch.setattr("pallas.core.platform.shard.startup_guard.sharding_enabled", lambda: False)
    for factory in (
        db.make_local_context_repository,
        db.make_message_repository,
        db.make_blacklist_repository,
        db.make_bot_config_repository,
        db.make_group_config_repository,
        db.make_user_config_repository,
        db.make_image_cache_repository,
        db.make_admin_repository,
        db.make_acl_repository,
        db.make_sticker_label_repository,
        db.make_user_sticker_stat_repository,
    ):
        assert factory() is not None
    assert db.require_supported_db_backend("sqlite") == "sqlite"


@pytest.mark.asyncio
async def test_llm_product_storage_routes_configured_sqlite_backend(monkeypatch) -> None:
    from pallas.core.foundation.db import runtime as db_runtime
    from pallas.product.llm.memory import relationship_store, store
    from pallas.product.llm.session_backend import session_store_backend_ready

    monkeypatch.setattr(db_runtime, "get_db_backend", lambda: "sqlite")
    monkeypatch.setattr("pallas.core.foundation.db.get_db_backend", lambda: "sqlite")
    monkeypatch.setattr("pallas.core.platform.shard.startup_guard.sharding_enabled", lambda: False)

    assert session_store_backend_ready() is False
    assert store._use_mongodb_backend() is False
    assert relationship_store._use_postgresql_backend() is False

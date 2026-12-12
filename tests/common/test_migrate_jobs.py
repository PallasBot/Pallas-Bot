"""迁移 job 状态机（不连真实库）。"""

from __future__ import annotations

import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from pallas.core.foundation.db.migrate_jobs import (
    MigrateJobState,
    _load_migrate_module,
    _run_migrate_job,
    migrate_job_status_payload,
)


def test_migrate_job_status_payload_shape():
    job = MigrateJobState(job_id="abc", status="queued", phase="queued", dry_run=True)
    payload = migrate_job_status_payload(job)
    assert payload["job_id"] == "abc"
    assert payload["status"] == "queued"
    assert payload["dry_run"] is True
    assert isinstance(payload["logs"], list)


def test_load_migrate_module_registers_sys_modules():
    sys.modules.pop("pallas_migrate_mongo_to_pg", None)
    mod = _load_migrate_module()
    assert mod is sys.modules["pallas_migrate_mongo_to_pg"]
    assert hasattr(mod, "_TableStats")
    assert _load_migrate_module() is mod


@pytest.mark.asyncio
async def test_hot_rebind_and_job_errors_hide_connection_secrets(monkeypatch):
    from pallas.core.foundation.db import migrate_jobs, runtime_rebind

    raw_password = "p@ss /word%"
    encoded_password = "p%40ss+%2Fword%25"
    secret = (
        f"postgresql+asyncpg://pg-user:{encoded_password}@pg.example/PallasBot"
        f"?sslpassword={encoded_password} UPDATE account SET token='{raw_password}'"
    )
    failure = RuntimeError(secret)
    logger = MagicMock()
    monkeypatch.setattr(runtime_rebind, "logger", logger)
    monkeypatch.setattr(migrate_jobs, "logger", logger)
    monkeypatch.setattr(
        "pallas.core.foundation.config.repo_settings.apply_repo_settings_to_environ",
        lambda: None,
    )
    monkeypatch.setattr(runtime_rebind, "get_db_backend", lambda: "postgresql")
    monkeypatch.setattr("pallas.core.foundation.db.init_db", AsyncMock(side_effect=failure))
    monkeypatch.setattr("pallas.core.foundation.db.repository_pg.dispose_pg", AsyncMock())
    rebind = await runtime_rebind.try_rebind_runtime_backend("postgresql")
    assert rebind["error_type"] == "RuntimeError"
    assert secret not in repr(rebind)

    mod = SimpleNamespace(
        ALL_TABLES=["message"],
        apply_migrate_env_from_repo=lambda: None,
        migrate=AsyncMock(side_effect=failure),
    )
    monkeypatch.setattr(migrate_jobs, "_load_migrate_module", lambda: mod)
    failed_job = MigrateJobState(job_id="failed-ui-job", dry_run=True, tables=["message"])
    await _run_migrate_job(failed_job)
    failed_payload = migrate_job_status_payload(failed_job)
    assert failed_payload["status"] == "failed"
    assert "RuntimeError" in failed_payload["error"]
    assert secret not in repr(failed_payload)

    rendered_logs = repr(logger.mock_calls)
    assert "RuntimeError" in rendered_logs
    assert not any(value in rendered_logs for value in (secret, raw_password, encoded_password))
    assert not logger.exception.called

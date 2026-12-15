from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from pallas.core.perm import acl


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["postgresql", "mongodb"])
@pytest.mark.parametrize("failure", ["factory", "query"])
async def test_acl_storage_error_preserves_fallback_allow(monkeypatch, backend, failure) -> None:
    acl.clear_acl_cache()
    monkeypatch.setattr("pallas.core.foundation.db.runtime.get_db_backend", lambda: backend)
    repository = AsyncMock()
    repository.list_matching_rules.side_effect = RuntimeError("database unavailable")

    def make_repository():
        if failure == "factory":
            raise RuntimeError("database unavailable")
        return repository

    monkeypatch.setattr("pallas.core.foundation.db.make_acl_repository", make_repository)

    decision = await acl.evaluate_acl(
        action=f"test.{backend}.{failure}",
        target="*",
        subject=acl.AclSubject(),
    )

    assert decision.allow is True
    assert decision.source == "fallback"
    if failure == "query":
        repository.list_matching_rules.assert_awaited_once()
    acl.clear_acl_cache()


@pytest.mark.asyncio
async def test_acl_rejects_unimplemented_backend(monkeypatch) -> None:
    monkeypatch.setattr("pallas.core.foundation.db.runtime.get_db_backend", lambda: "mysql")

    with pytest.raises(RuntimeError, match="unsupported database backend: mysql"):
        await acl.evaluate_acl(action="event.receive", target="*", subject=acl.AclSubject())

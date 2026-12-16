from unittest.mock import AsyncMock, MagicMock

import pytest


@pytest.mark.asyncio
async def test_image_cache_prune_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    from packages.repeater.handlers import scheduler as mod
    from pallas.product.llm import image_memory

    prune = AsyncMock()
    monkeypatch.setattr(mod, "run_lifecycle_dataset_maintenance", prune)
    prune_memory = MagicMock(return_value={"removed_records": 0, "removed_observations": 0, "remaining": 0})
    monkeypatch.setattr(image_memory, "prune_image_memory_records", prune_memory)

    await mod.run_image_cache_prune()

    prune.assert_awaited_once_with("image_cache")
    prune_memory.assert_called_once()


@pytest.mark.asyncio
async def test_image_cache_prune_runs_for_sqlite(monkeypatch: pytest.MonkeyPatch) -> None:
    from packages.repeater.handlers import scheduler as mod
    from pallas.core.foundation.db import runtime
    from pallas.product.llm import image_memory

    prune = AsyncMock()
    monkeypatch.setattr(mod, "run_lifecycle_dataset_maintenance", prune)
    monkeypatch.setattr(runtime, "get_db_backend", lambda: "sqlite")
    monkeypatch.setattr(
        image_memory,
        "prune_image_memory_records",
        lambda: {"removed_records": 0, "removed_observations": 0, "remaining": 0},
    )

    await mod.run_image_cache_prune()

    prune.assert_awaited_once_with("image_cache")

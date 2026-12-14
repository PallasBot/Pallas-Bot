from __future__ import annotations

from unittest.mock import AsyncMock

import pytest


@pytest.mark.asyncio
async def test_image_cache_prune_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    from packages.repeater.handlers import scheduler as mod

    prune = AsyncMock()
    monkeypatch.setattr(mod, "run_lifecycle_dataset_maintenance", prune)

    await mod.run_image_cache_prune()

    prune.assert_awaited_once_with("image_cache")

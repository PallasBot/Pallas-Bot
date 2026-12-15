from __future__ import annotations

import pytest

from pallas.core.platform.shard.coord import group_activity as mod


def test_group_activity_lock_is_local_and_exclusive() -> None:
    lock = mod.get_group_activity_lock("test_activity")
    assert lock.try_begin(1001) is True
    assert lock.try_begin(1001) is False
    lock.end(1001)
    assert lock.try_begin(1001) is True


@pytest.mark.asyncio
async def test_begin_group_activity_reclaims_stale_local_lock() -> None:
    lock = mod.get_group_activity_lock("test_begin")
    assert lock.try_begin(9) is True
    assert await mod.begin_group_activity(lock, 9) == "ok"
    lock.end(9)

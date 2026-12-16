from types import SimpleNamespace

import pytest

from packages.roulette import game


@pytest.mark.asyncio
@pytest.mark.parametrize("sub_type", ["set", "unset"])
async def test_is_set_group_admin_recognizes_bot_admin_changes(sub_type: str) -> None:
    event = SimpleNamespace(
        notice_type="group_admin",
        sub_type=sub_type,
        user_id=1,
        self_id=1,
    )

    assert await game.is_set_group_admin(event)


@pytest.mark.asyncio
async def test_is_set_group_admin_ignores_other_users_and_notice_types() -> None:
    other_user = SimpleNamespace(
        notice_type="group_admin",
        sub_type="set",
        user_id=2,
        self_id=1,
    )
    other_notice = SimpleNamespace(
        notice_type="group_decrease",
        sub_type="unset",
        user_id=1,
        self_id=1,
    )

    assert not await game.is_set_group_admin(other_user)
    assert not await game.is_set_group_admin(other_notice)

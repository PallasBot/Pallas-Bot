from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from packages.pb_core import handlers


@pytest.mark.asyncio
async def test_handle_restart_confirmation_hides_internal_mode(monkeypatch):
    monkeypatch.setattr(handlers, "bot_lifecycle_available", lambda: True)
    monkeypatch.setattr(handlers, "record_restart_notify", Mock())
    monkeypatch.setattr(handlers, "schedule_bot_restart", lambda *, delay_s: True)
    ctx = SimpleNamespace(
        user_id=234,
        event=SimpleNamespace(self_id="123"),
        finish=AsyncMock(),
    )

    await handlers.handle_restart(ctx)

    ctx.finish.assert_awaited_once_with("将在约 3 秒后重启，恢复后会私聊通知你。")

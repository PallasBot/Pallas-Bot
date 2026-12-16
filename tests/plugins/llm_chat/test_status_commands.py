from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from packages.llm_chat import status_commands


@pytest.mark.asyncio
async def test_llm_status_hides_exception(monkeypatch):
    class FakePrivateMessageEvent:
        self_id = "123"

    finish = AsyncMock()
    monkeypatch.setattr(status_commands, "PrivateMessageEvent", FakePrivateMessageEvent)
    monkeypatch.setattr(status_commands, "status_cmd", SimpleNamespace(finish=finish))
    monkeypatch.setattr(
        status_commands,
        "build_llm_status_text",
        AsyncMock(side_effect=RuntimeError("secret-err")),
    )

    await status_commands.handle_llm_status(FakePrivateMessageEvent())

    finish.assert_awaited_once_with("读取 LLM 状态失败，请稍后重试或查看 Bot 日志。")
    assert "secret-err" not in finish.await_args.args[0]

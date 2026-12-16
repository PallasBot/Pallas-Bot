from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from packages.llm_chat import admin_commands


@pytest.fixture
def private_event(monkeypatch):
    class FakePrivateMessageEvent:
        self_id = "123"

    monkeypatch.setattr(admin_commands, "PrivateMessageEvent", FakePrivateMessageEvent)
    return FakePrivateMessageEvent()


@pytest.mark.asyncio
async def test_switch_model_hides_current_model_error(monkeypatch, private_event):
    finish = AsyncMock()
    monkeypatch.setattr(admin_commands, "switch_model_cmd", SimpleNamespace(finish=finish))
    monkeypatch.setattr(
        admin_commands,
        "get_runtime_model",
        AsyncMock(side_effect=RuntimeError("secret-err")),
    )

    await admin_commands.handle_switch_model(private_event, args="")

    finish.assert_awaited_once_with("读取当前模型失败，请稍后重试或查看 Bot 日志。")
    assert "secret-err" not in finish.await_args.args[0]


@pytest.mark.asyncio
async def test_switch_model_hides_switch_error(monkeypatch, private_event):
    finish = AsyncMock()
    monkeypatch.setattr(admin_commands, "switch_model_cmd", SimpleNamespace(finish=finish))
    monkeypatch.setattr(
        admin_commands,
        "switch_runtime_model",
        AsyncMock(side_effect=RuntimeError("secret-err")),
    )

    await admin_commands.handle_switch_model(private_event, args="model-name")

    finish.assert_awaited_once_with("切换模型失败，请确认模型名并检查本地模型服务，详情见 Bot 日志。")
    assert "secret-err" not in finish.await_args.args[0]


@pytest.mark.asyncio
async def test_unload_model_hides_unload_error(monkeypatch, private_event):
    finish = AsyncMock()
    monkeypatch.setattr(admin_commands, "unload_model_cmd", SimpleNamespace(finish=finish))
    monkeypatch.setattr(
        admin_commands,
        "unload_runtime_model",
        AsyncMock(side_effect=RuntimeError("secret-err")),
    )

    await admin_commands.handle_unload_model(private_event)

    finish.assert_awaited_once_with("卸载模型失败，请稍后重试或查看 Bot 日志。")
    assert "secret-err" not in finish.await_args.args[0]


@pytest.mark.asyncio
async def test_switch_model_user_facing_prompts(monkeypatch, private_event):
    finish = AsyncMock()
    monkeypatch.setattr(admin_commands, "switch_model_cmd", SimpleNamespace(finish=finish))
    monkeypatch.setattr(admin_commands, "get_runtime_model", AsyncMock(return_value="old-model"))

    await admin_commands.handle_switch_model(private_event, args="")

    finish.assert_awaited_once_with("当前模型：old-model\n私聊发送：换模型 <模型名>")

    finish.reset_mock()
    monkeypatch.setattr(
        admin_commands,
        "switch_runtime_model",
        AsyncMock(return_value={"model": "new-model"}),
    )
    await admin_commands.handle_switch_model(private_event, args="new-model")
    finish.assert_awaited_once_with("已切换模型：new-model（无需重启，旧权重已卸载）")

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from pallas.core.platform.ai_callback.task_types import LLM_CHAT_TASK_TYPE
from pallas.product.llm import delivery
from pallas.product.llm.config import LlmConfig
from pallas.product.llm.sticker_pending import queue_pending_sticker, reset_pending_stickers_for_tests


@pytest.fixture(autouse=True)
def reset_pending() -> None:
    reset_pending_stickers_for_tests()
    yield
    reset_pending_stickers_for_tests()


def _config(**kwargs: object) -> LlmConfig:
    base = {
        "llm_reply_postprocess_enabled": False,
        "llm_reply_typo_enabled": False,
        "llm_reply_typo_rate": 0,
        "llm_reply_trim_terminal_period_enabled": False,
        "llm_reply_trim_terminal_period_rate": 0,
        "llm_reply_mention_cooldown_sec": 0,
        "llm_chat_sticker_enabled": True,
        "llm_chat_sticker_cooldown_sec": 90,
        "llm_chat_sticker_max_per_hour": 8,
        "llm_sticker_library_enabled": True,
    }
    base.update(kwargs)
    return LlmConfig(**base)


@pytest.mark.asyncio
async def test_delivery_sends_pending_tool_sticker_after_text(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm import availability

    async def scope_enabled(_bot_id, _group_id) -> bool:
        return False

    async def send_text(*_args, **_kwargs):
        return type("Receipt", (), {"delivered": True, "message_id": 1})()

    monkeypatch.setattr("pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt", send_text)
    monkeypatch.setattr(availability, "get_llm_config", lambda: _config(llm_chat_enabled=True))
    monkeypatch.setattr(availability, "is_llm_plugin_globally_disabled", lambda: False)
    monkeypatch.setattr(availability, "llm_plugin_disabled_for_scope", scope_enabled)
    monkeypatch.setattr(delivery, "get_llm_config", lambda: _config())
    monkeypatch.setattr("pallas.product.llm.sticker_followup.should_schedule_outgoing_sticker", lambda *a, **k: True)
    send_library = AsyncMock(return_value=True)
    monkeypatch.setattr("pallas.product.llm.sticker_library.send_library_sticker_image", send_library)
    queue_pending_sticker(
        "task-tool-sticker",
        bot_id=111,
        group_id=222,
        user_id=333,
        content_hash="a" * 64,
        caption="猫猫",
    )

    bot = Mock()
    outcome = await delivery.deliver_llm_callback_success(
        "task-tool-sticker",
        {"task_type": LLM_CHAT_TASK_TYPE, "group_id": 222, "bot_id": 111, "user_id": 333, "user_text": "发个表情"},
        bot=bot,
        group_id=222,
        bot_id=111,
        bot_id_str="111",
        text="好呀。",
        parsed_agent_trace=None,
        history_summary=None,
        history_keep_messages=None,
    )
    await asyncio.sleep(0)

    assert outcome.reply_text == "好呀。"
    send_library.assert_awaited_once()
    args = send_library.await_args.args
    assert args[0] is bot
    assert args[1] == 222
    assert args[2] == 111
    assert args[3] == "a" * 64
    assert send_library.await_args.kwargs["llm_origin"] is True

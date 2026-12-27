"""work aux 的复读学习处理器。"""

from __future__ import annotations

import asyncio
from typing import Any

from .learner import Learner
from .work_payload import RepeaterLearnPayload


def group_insight_handler():
    from pallas.product.llm.group_insight_processor import handle_group_insight
    from pallas.product.message_scrub.group_extra import GROUP_SCRUB_REFRESH_INTERVAL_SEC, load_work_scrub_snapshots
    from pallas.product.message_scrub.history import refresh_work_history_config

    lock = asyncio.Lock()
    expires = 0.0
    keys: set[str] = set()

    async def run(payload: dict[str, Any]) -> None:
        nonlocal expires, keys
        loop = asyncio.get_running_loop()
        async with lock:
            if loop.time() >= expires:
                await load_work_scrub_snapshots()
                keys = refresh_work_history_config(keys)
                expires = loop.time() + GROUP_SCRUB_REFRESH_INTERVAL_SEC
        await handle_group_insight(payload)

    return run


async def handle_repeater_learn(payload: dict[str, Any]) -> None:
    await Learner.process_work_payload(RepeaterLearnPayload.from_dict(payload))
    from pallas.core.platform.ingress.hotpath_metrics import record_learn_completed

    record_learn_completed()


async def handle_repeater_message(payload: dict[str, Any]) -> None:
    from .message_store import MessageStore
    from .model import ChatData

    raw_message = payload.get("message")
    if not isinstance(raw_message, dict):
        return
    chat_data = ChatData(
        group_id=int(raw_message.get("group_id") or 0),
        user_id=int(raw_message.get("user_id") or 0),
        bot_id=int(raw_message.get("bot_id") or 0),
        raw_message=str(raw_message.get("raw_message") or ""),
        plain_text=str(raw_message.get("plain_text") or ""),
        sender_name=str(raw_message.get("sender_name") or ""),
        message_id=raw_message.get("message_id"),
        reply_to_message_id=raw_message.get("reply_to_message_id"),
        suppressed_by_rage=bool(raw_message.get("suppressed_by_rage", False)),
        time=int(raw_message.get("time") or 0),
    )
    await MessageStore.persist_message(chat_data)


def repeater_work_handlers():
    from pallas.core.shared.utils.media_cache import handle_image_cache_capture
    from pallas.product.llm.sticker_label_jobs import handle_sticker_label_visual
    from pallas.product.llm.sticker_vision import handle_sticker_vision_select

    return {
        "repeater.learn": handle_repeater_learn,
        "repeater.message": handle_repeater_message,
        "group.insight": group_insight_handler(),
        "image_cache.capture": handle_image_cache_capture,
        "sticker_vision.select": handle_sticker_vision_select,
        "sticker.label.visual": handle_sticker_label_visual,
    }

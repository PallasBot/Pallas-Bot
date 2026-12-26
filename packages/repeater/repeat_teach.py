"""强制复读教学：连续相同消息达到 repeat_threshold 时视为显式教牛说话。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .config import get_repeater_config

if TYPE_CHECKING:
    from collections.abc import Iterator

    from pallas.core.foundation.db import Message as MessageModel

    from .model import ChatData


def repeat_ignore_user_ids() -> set[int]:
    from .responder import Responder

    return Responder._repeat_ignore_user_ids()


def recent_human_messages(group_msgs: list[MessageModel], ignore: set[int]) -> Iterator[MessageModel]:
    for message in reversed(group_msgs):
        if getattr(message, "user_id", None) not in ignore:
            yield message


def is_forced_repeat_teaching(
    chat_data: ChatData,
    prior_group_msgs: list[MessageModel],
    *,
    repeat_threshold: int | None = None,
) -> bool:
    """当前句与前序人类消息已连续相同，达到跟复读阈值（默认 3 连）。"""
    rt = int(
        repeat_threshold
        if repeat_threshold is not None
        else get_repeater_config().for_group(chat_data.group_id).repeat_threshold
    )
    if rt < 2 or len(prior_group_msgs) < rt - 1:
        return False
    ignore = repeat_ignore_user_ids()
    if getattr(chat_data, "user_id", None) in ignore:
        return False
    raw_message = chat_data.raw_message
    if not raw_message.strip():
        return False
    remaining = rt - 1
    for message in recent_human_messages(prior_group_msgs, ignore):
        if message.raw_message != raw_message:
            return False
        remaining -= 1
        if not remaining:
            return True
    return False

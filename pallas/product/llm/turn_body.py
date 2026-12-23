"""独立于匿名遥测的可选群聊回合正文观测。"""

from __future__ import annotations

import asyncio
import re

from pallas.core.foundation.task_body_observation import record_task_body, task_body_enabled
from pallas.product.corpus.text_util import plain_message_text


async def observe_turn_body(
    turn_id: str,
    group_id: object,
    *,
    input_text: str | None = None,
    output_text: str | None = None,
) -> None:
    """仅记录当前群聊回合的触发文本或已确认投递的气泡，忽略协议段。"""
    if not re.fullmatch(r"[0-9a-f]{32}", turn_id) or not str(group_id).isdigit() or not int(str(group_id)):
        return
    if not task_body_enabled():
        return
    source = plain_message_text(input_text) if input_text else None
    delivered = plain_message_text(output_text) if output_text else None
    if not source and not delivered:
        return
    await asyncio.to_thread(
        record_task_body,
        "turn",
        turn_id,
        input_text=source or None,
        output_text=delivered or None,
        append_output=True,
    )

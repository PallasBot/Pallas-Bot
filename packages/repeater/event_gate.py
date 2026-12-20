from __future__ import annotations

import asyncio
from collections import defaultdict, deque
from types import SimpleNamespace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from nonebot.adapters.onebot.v11 import GroupMessageEvent

from pallas.core.platform.federate.ingress import (
    claim_federate_group_message_ingress,
    federate_ingress_cached_win,
)
from pallas.core.platform.ingress.fanout_bypass import ingress_fanout_bypasses_claim
from pallas.core.platform.ingress.plugin_command_plaintext import is_plugin_command_plaintext
from pallas.core.platform.ingress.reply_coordination import trace_repeater
from pallas.core.platform.ingress.unified_pass import unified_ingress_once_won
from pallas.core.platform.multi_bot.dedup import (
    normalize_group_raw_message,
    should_skip_duplicate_group_event,
    try_claim_group_message_once,
)
from pallas.core.platform.shard.repeater_ingress_metrics import (
    record_repeater_ingress_claim,
    record_repeater_ingress_early_discard,
    record_repeater_ingress_event,
)

message_id_lock = asyncio.Lock()
message_id_dict = defaultdict(lambda: deque(maxlen=100))


def protected_interaction(bot_id: int, plain: str, *, addressed: bool) -> str | None:
    from pallas.core.platform.ingress.alias_route import message_addresses_bot
    from pallas.product.llm.followup_window import is_followup_stop_request
    from pallas.product.llm.memory.policy import strip_teach_prefix
    from pallas.product.llm.secret_guard import contains_secret_pattern

    text = plain.strip()
    if addressed:
        return "addressed"
    if not text:
        return None
    if contains_secret_pattern(text):
        return "sensitive"
    if text == "不可以发这个" or is_followup_stop_request(text):
        return "control"
    if strip_teach_prefix(text) != text or text.startswith(("请记住", "以后叫我", "以后回复", "以后就叫我")):
        return "teaching"
    if message_addresses_bot(bot_id, text):
        return "addressed"
    return None


async def remember_group_message_id(group_id: int, message_id: int) -> bool:
    """同群同 message_id 在本进程内只放行一次。"""
    async with message_id_lock:
        bucket = message_id_dict[group_id]
        if message_id in bucket:
            return False
        bucket.append(message_id)
        return True


def interaction_skip_reason(bot_id: int, event: GroupMessageEvent, plain_body: str) -> str | None:
    from pallas.core.foundation.logging import command_traffic_ctx
    from pallas.core.shared.reply_command_rule import event_has_reply_target
    from pallas.product.message_scrub import is_message_scrub_blocked_sync

    if command_traffic_ctx.get():
        return "plugin_command"
    reason = protected_interaction(
        bot_id, plain_body, addressed=event.is_tome() or bool(getattr(event, "_pallas_llm_alias_hard_trigger", False))
    )
    if reason:
        return reason
    if "不可以" in plain_body and event_has_reply_target(event):
        return "control"
    if plain_body and is_plugin_command_plaintext(plain_body):
        return "plugin_command"
    if ingress_fanout_bypasses_claim(plain_body):
        return "fanout_bypass"
    if is_message_scrub_blocked_sync(
        plain_text=plain_body,
        raw_message=event.raw_message,
        group_id=int(event.group_id),
        bot_id=int(bot_id),
    ):
        return "message_scrub"
    return None


async def build_repeater_event_context(bot_id: int, event: GroupMessageEvent):
    def discard(reason: str) -> None:
        record_repeater_ingress_early_discard(reason)
        trace_repeater(event, "gate", reason)

    from pallas.core.platform.ingress.repeater_timeline import begin

    begin(event)
    record_repeater_ingress_event()
    if int(event.user_id) == int(bot_id):
        discard("self_sent")
        return None

    try:
        from packages.help.plugin_manager import is_plugin_disabled

        if await is_plugin_disabled("repeater", int(event.group_id), int(bot_id)):
            discard("plugin_disabled")
            return None
    except Exception:
        pass

    plain_body = event.get_plaintext() or ""
    if reason := interaction_skip_reason(bot_id, event, plain_body):
        discard(reason)
        return None

    if not await remember_group_message_id(event.group_id, event.message_id):
        discard("message_id_dup")
        return None

    norm_raw = normalize_group_raw_message(event.raw_message)
    if await should_skip_duplicate_group_event(
        event.group_id,
        event.user_id,
        norm_raw,
        event.time,
    ):
        discard("group_event_dup")
        return None

    body = plain_body or event.raw_message
    ingress_once_won = unified_ingress_once_won(event, plain=plain_body, body=body)
    if not ingress_once_won:
        if not federate_ingress_cached_win(event, include_message_time=True, plain=plain_body, body=body):
            won = await claim_federate_group_message_ingress(
                event,
                include_message_time=True,
                plain=plain_body,
                body=body,
            )
            record_repeater_ingress_claim(won=won)
            if not won:
                discard("federate_claim")
                return None

    if ingress_once_won:
        pass
    else:
        won = await try_claim_group_message_once(
            "repeater_ingress",
            event.group_id,
            event.user_id,
            plain_body,
            event.time,
        )
        record_repeater_ingress_claim(won=won)
        if not won:
            discard("local_claim")
            return None

    trace_repeater(event, "gate", "accepted")
    return SimpleNamespace(
        plain_body=plain_body,
        norm_raw=norm_raw,
    )

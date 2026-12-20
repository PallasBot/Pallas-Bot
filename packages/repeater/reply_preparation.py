"""复读接话的同步准备：决定是否查询候选并保留 fanout 归属。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pallas.core.platform.ingress.hotpath_metrics import record_reply_decision
from pallas.core.platform.ingress.repeater_timeline import mark
from pallas.core.platform.ingress.reply_coordination import trace_repeater

from .bundle_lookup import find_reply_bundle_bounded
from .fanout_reply import FanoutGate, repeater_can_attempt_reply, resolve_fanout_gate
from .reply_gate import should_prepare_repeater_reply

if TYPE_CHECKING:
    from nonebot.adapters.onebot.v11 import GroupMessageEvent

    from .model import Chat


@dataclass(frozen=True, slots=True)
class PreparedRepeaterReply:
    bundle: Any | None
    fanout_gate: FanoutGate | None = None


async def prepare_repeater_reply(
    event: GroupMessageEvent,
    chat: Chat,
    *,
    plain_body: str,
) -> PreparedRepeaterReply:
    bot_id = int(event.self_id)
    group_id = int(event.group_id)
    if not should_prepare_repeater_reply(plain_body):
        record_reply_decision("reply_skip_text")
        trace_repeater(event, "candidate", "text")
        return PreparedRepeaterReply(bundle=None)
    if not await repeater_can_attempt_reply(bot_id, group_id):
        record_reply_decision("reply_skip_unavailable")
        trace_repeater(event, "candidate", "unavailable")
        return PreparedRepeaterReply(bundle=None)

    fanout_gate = await resolve_fanout_gate(event)
    mark(event, "eligibility")
    if fanout_gate.lost:
        record_reply_decision("reply_skip_fanout")
        trace_repeater(event, "candidate", "fanout_lost")
        return PreparedRepeaterReply(bundle=None, fanout_gate=fanout_gate)
    bundle = await find_reply_bundle_bounded(chat)
    trace_repeater(event, "candidate", "found" if bundle is not None else "none")
    return PreparedRepeaterReply(bundle=bundle, fanout_gate=fanout_gate)

"""同一群消息的首段发送权；只在统一运行时的事件循环内使用。"""

from __future__ import annotations

import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from .hotpath_metrics import record_reply_decision

if TYPE_CHECKING:
    from nonebot.adapters.onebot.v11 import GroupMessageEvent

ReplyPath = Literal["agent", "repeater", "fanout"]
_TTL_SEC = 120
_MAX_CLAIMS = 4096


@dataclass(slots=True)
class ReplyClaim:
    expires: float
    path: ReplyPath
    bots: set[int]


_claims: OrderedDict[tuple[int, int], ReplyClaim] = OrderedDict()
_traces: OrderedDict[tuple[int, int], tuple[float, dict[int, dict[str, str]]]] = OrderedDict()


def trace_decision(group_id: int | None, message_id: int | None, bot_id: int, stage: str, reason: str) -> None:
    """仅记录内部阶段和原因码。诊断淘汰不影响首段发送权。"""
    if not group_id or not message_id or not bot_id:
        return
    now = time.monotonic()
    while _traces and next(iter(_traces.values()))[0] <= now:
        _traces.popitem(last=False)
    key = group_id, message_id
    if key not in _traces:
        if len(_traces) >= _MAX_CLAIMS:
            _traces.popitem(last=False)
        _traces[key] = (now + _TTL_SEC, {})
    _traces[key][1].setdefault(bot_id, {})[stage] = reason
    if stage in {"gate", "learn", "candidate", "answer", "claim", "repeater_delivery"}:
        from .repeater_timeline import step

        step((group_id, message_id, bot_id), stage, reason)
    from .repeater_timeline import archive_decision

    archive_decision((group_id, message_id, bot_id))


def trace_repeater(event: GroupMessageEvent, stage: str, reason: str) -> None:
    trace_decision(event.group_id, getattr(event, "message_id", None), event.self_id, stage, reason)


def decision_trace(group_id: int, message_id: int) -> dict[int, dict[str, str]]:
    entry = _traces.get((group_id, message_id))
    if not entry or entry[0] <= time.monotonic():
        return {}
    return {bot: stages.copy() for bot, stages in entry[1].items()}


def claim_reply(group_id: int, message_id: int | None, bot_id: int, path: ReplyPath) -> bool:
    """调用发送 API 前同步决定。回执未知时保留占位，避免另一条路径重发。"""
    if not message_id or group_id <= 0 or bot_id <= 0:
        record_reply_decision("reply_claim_untracked")
        return True
    now = time.monotonic()
    while _claims and next(iter(_claims.values())).expires <= now:
        _claims.popitem(last=False)
    key = group_id, message_id
    current = _claims.get(key)
    if current is None:
        if len(_claims) >= _MAX_CLAIMS:
            _claims.popitem(last=False)
        _claims[key] = ReplyClaim(now + _TTL_SEC, path, {bot_id})
    elif current.path == path == "fanout" and bot_id not in current.bots:
        current.bots.add(bot_id)
    else:
        reason = "claim_duplicate" if current.path == path else f"yield_{path}"
        trace_decision(group_id, message_id, bot_id, "claim", reason)
        record_reply_decision(f"reply_{reason}")
        return False
    trace_decision(group_id, message_id, bot_id, "claim", path)
    record_reply_decision(f"reply_claim_{path}")
    return True

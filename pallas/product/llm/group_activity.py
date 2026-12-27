"""群内轻量活动状态：只使用当前进程看到的入站与成功投递，不查询数据库。"""

from __future__ import annotations

import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field

_WINDOW_SEC = 120.0
_DIALOGUE_WINDOW_SEC = 90.0
_MAX_GROUPS = 512
_MAX_HUMANS = 12
_MAX_MESSAGE_IDS = 128


@dataclass(frozen=True, slots=True)
class GroupActivitySnapshot:
    bot_recently_replied: bool = False
    bot_unanswered: bool = False
    has_recent_back_and_forth: bool = False


@dataclass
class _GroupActivity:
    seq: int = 0
    humans: deque[tuple[float, int, int]] = field(default_factory=deque)
    last_bot_ts: float = 0.0
    last_bot_seq: int = 0
    last_bot_trigger: str = ""
    last_bot_id: int | None = None
    last_stop_seq: int = 0
    last_other_target_seq: int = 0
    message_seq: OrderedDict[int, int] = field(default_factory=OrderedDict)


_ACTIVITY: OrderedDict[int, _GroupActivity] = OrderedDict()


def recent_delivery_count(timestamps: list[int], *, now: float | None = None) -> int:
    ts = time.time() if now is None else now
    return sum(ts - _WINDOW_SEC <= stamp <= ts for stamp in timestamps)


def clear_group_activity_for_tests() -> None:
    _ACTIVITY.clear()


def _activity(group_id: int) -> _GroupActivity:
    gid = int(group_id)
    state = _ACTIVITY.get(gid)
    if state is None:
        state = _GroupActivity()
        _ACTIVITY[gid] = state
    _ACTIVITY.move_to_end(gid)
    while len(_ACTIVITY) > _MAX_GROUPS:
        _ACTIVITY.popitem(last=False)
    return state


def _prune_humans(state: _GroupActivity, *, ts: float) -> None:
    while state.humans and ts - state.humans[0][0] > _WINDOW_SEC:
        state.humans.popleft()


def observe_human_message(
    group_id: int | None,
    user_id: int,
    *,
    message_id: int = 0,
    stop_request: bool = False,
    addressed_elsewhere: bool = False,
    now: float | None = None,
) -> GroupActivitySnapshot:
    if group_id is None or int(group_id) <= 0:
        return GroupActivitySnapshot()
    ts = time.time() if now is None else float(now)
    state = _activity(int(group_id))
    _prune_humans(state, ts=ts)
    bot_was_last = state.last_bot_seq > 0 and state.last_bot_seq == state.seq
    fresh_bot = bot_was_last and (ts - state.last_bot_ts) <= _WINDOW_SEC
    recent_dialog_users = {
        entry_user for entry_ts, entry_user, _ in state.humans if ts - entry_ts <= _DIALOGUE_WINDOW_SEC
    }
    snapshot = GroupActivitySnapshot(
        bot_recently_replied=fresh_bot,
        bot_unanswered=bool(fresh_bot and state.last_bot_trigger in {"ambient", "followup"}),
        has_recent_back_and_forth=len(recent_dialog_users) >= 2,
    )
    state.seq += 1
    event_seq = state.seq
    state.humans.append((ts, int(user_id), event_seq))
    while len(state.humans) > _MAX_HUMANS:
        state.humans.popleft()
    if stop_request:
        state.last_stop_seq = event_seq
    if addressed_elsewhere:
        state.last_other_target_seq = event_seq
    if message_id:
        state.message_seq[int(message_id)] = event_seq
        while len(state.message_seq) > _MAX_MESSAGE_IDS:
            state.message_seq.popitem(last=False)
    return snapshot


def has_interleaved_speakers(group_id: int, message_id: int, user_id: int, bot_id: int) -> bool:
    """仅用当前消息之前的真人发言确认 A→B→A，排除排队期间的新消息。"""
    from pallas.product.llm.sender_identity import sender_kind

    state = _ACTIVITY.get(group_id)
    if not state or not message_id:
        return False
    anchor = state.message_seq.get(message_id)
    current = next((ts for ts, uid, seq in state.humans if seq == anchor and uid == user_id), None)
    if current is None:
        return False
    other = False
    for ts, uid, seq in reversed(state.humans):
        if seq >= anchor or current - ts > _DIALOGUE_WINDOW_SEC:
            continue
        if uid == user_id:
            return other
        if uid > 0 and sender_kind(uid, self_bot_id=bot_id) == "human":
            other = True
    return False


def reply_distance(group_id: int, message_id: int, user_id: int) -> tuple[int, bool]:
    """发送前计算目标之后的真人消息数，以及是否有其他人插话。"""
    state = _ACTIVITY.get(group_id)
    if not state or message_id not in state.message_seq:
        return 0, False
    anchor = state.message_seq[message_id]
    newer = [uid for _, uid, seq in state.humans if seq > anchor]
    return len(newer), any(uid != user_id for uid in newer)


def note_bot_delivery(
    group_id: int | None,
    *,
    bot_id: int | None = None,
    trigger: str = "",
    now: float | None = None,
) -> None:
    if group_id is None or int(group_id) <= 0:
        return
    ts = time.time() if now is None else float(now)
    state = _activity(int(group_id))
    state.seq += 1
    state.last_bot_seq = state.seq
    state.last_bot_ts = ts
    state.last_bot_trigger = str(trigger or "").strip().lower()
    state.last_bot_id = int(bot_id) if bot_id is not None else None


def should_abandon_ordinary_reply(
    group_id: int | None,
    *,
    source_message_id: int | None,
    trigger: str,
) -> str:
    """普通接话生成后、发送首泡前复核；明确点名与视觉路径不经过这里。"""
    if group_id is None or int(group_id) <= 0:
        return ""
    if str(trigger or "").strip().lower() not in {"ambient", "followup"}:
        return ""
    if not source_message_id:
        return ""
    state = _ACTIVITY.get(int(group_id))
    if state is None:
        return ""
    source_seq = state.message_seq.get(int(source_message_id))
    if source_seq is None:
        return ""
    if state.last_stop_seq > source_seq:
        return "stop_request"
    if state.last_other_target_seq > source_seq:
        return "addressed_elsewhere"
    if state.last_bot_seq > source_seq:
        return "already_answered"
    return ""

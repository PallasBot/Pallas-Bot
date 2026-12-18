"""续聊软窗口：硬触发（@ / 别名提及）成功送达后，同一用户短时间内可免唤醒接话。

规则：
- 按 bot_id / group_id / user_id 隔离，避免同进程多牛串号
- 窗口从最近一次硬触发起算；软触发不刷新硬触发时刻（续聊不续费）
- 另有整轮天花板，避免连续硬触发无限续命
- 只有对应硬触发轮的回复成功送达后才确认窗口
"""

from __future__ import annotations

import re
import secrets
import time
from dataclasses import dataclass
from threading import Lock

_GC_THRESHOLD = 512
_lock = Lock()
_TOKEN_RE = re.compile(r"[a-z0-9]{2,}|[\u4e00-\u9fff]{2,}")
_SHORT_ANSWER_WORDS = frozenset({
    "是",
    "是的",
    "对",
    "对啊",
    "好",
    "好的",
    "行",
    "行吧",
    "可以",
    "要",
    "不要",
    "不是",
    "没有",
    "有",
    "会",
    "不会",
    "嗯",
    "嗯嗯",
    "没",
    "好呀",
    "好嘞",
    "要的",
    "都行",
})
_SHORT_ANSWER_PATTERNS = (
    re.compile(r"^(?:今天|明天|后天|今晚|明晚|上午|下午|晚上|马上|等会|一会儿|\d{1,2}[点号]|\d+[分秒]?)"),
    re.compile(r"^.{0,8}(?:的|吧|啊|呀)$"),
)
_PROMPT_CUES = (
    "?",
    "？",
    "还是",
    "吗",
    "呢",
    "什么",
    "哪",
    "谁",
    "怎么",
    "几",
    "多少",
    "是不是",
    "要不要",
    "能不能",
    "可以",
)
_CONTINUATION_CUES = ("然后", "后来", "接着", "之后", "还有", "那", "所以", "继续", "不过", "另外")
_STOP_PHRASES = (
    "别插话",
    "别插嘴",
    "别接话",
    "不要接话",
    "别接梗",
    "不要接梗",
    "别回我",
    "不要回我",
    "不用回我",
    "不用回",
    "别回",
    "别说话",
    "先别说话",
    "安静点",
    "安静",
    "闭嘴",
    "停止接话",
    "停梗",
    "别接茬",
)


@dataclass
class _BurstState:
    burst_start: float
    last_hard_ts: float
    token: str = ""
    confirmed: bool = False
    reply_text: str = ""


_states: dict[str, _BurstState] = {}


def is_topic_followup(text: str) -> bool:
    return text.strip().rstrip("。！？!?，,、").strip() in {
        "然后呢",
        "后来呢",
        "接着呢",
        "之后呢",
        "那呢",
        "还有呢",
        "继续",
    }


def is_followup_stop_request(text: str) -> bool:
    plain = str(text or "").strip().strip("。！？!?，,、~～ ")
    if not plain or len(plain) > 24:
        return False
    return any(phrase in plain for phrase in _STOP_PHRASES)


def clear_followup_window_state() -> None:
    with _lock:
        _states.clear()


def clear_followup_window(bot_id: int | None, group_id: int | None, user_id: int | None) -> None:
    if bot_id is None or group_id is None or user_id is None:
        return
    with _lock:
        _states.pop(_key(int(bot_id), int(group_id), int(user_id)), None)


def _key(bot_id: int, group_id: int, user_id: int) -> str:
    return f"{int(bot_id)}::{int(group_id)}::{int(user_id)}"


def _maybe_gc(window_seconds: int) -> None:
    if len(_states) < _GC_THRESHOLD:
        return
    now = time.monotonic()
    dead = [k for k, st in _states.items() if (now - st.last_hard_ts) > float(window_seconds)]
    for k in dead:
        del _states[k]


def note_hard_speak_trigger(
    bot_id: int | None,
    group_id: int | None,
    user_id: int | None,
    *,
    window_seconds: int,
    max_total_seconds: int,
    now: float | None = None,
) -> str:
    if bot_id is None or group_id is None or user_id is None:
        return ""
    if int(window_seconds) <= 0:
        return ""
    ts = time.monotonic() if now is None else float(now)
    token = secrets.token_urlsafe(12)
    k = _key(int(bot_id), int(group_id), int(user_id))
    with _lock:
        st = _states.get(k)
        if st is None or (ts - st.last_hard_ts) > float(window_seconds):
            _states[k] = _BurstState(burst_start=ts, last_hard_ts=ts, token=token)
        else:
            st.last_hard_ts = ts
            st.token = token
            st.confirmed = False
            st.reply_text = ""
        _maybe_gc(int(window_seconds))
    return token


def _window_valid(st: _BurstState, *, ts: float, window_seconds: int, max_total_seconds: int) -> bool:
    if int(window_seconds) <= 0 or int(max_total_seconds) <= 0:
        return False
    return (ts - st.burst_start) <= float(max_total_seconds) and (ts - st.last_hard_ts) <= float(window_seconds)


def confirm_hard_speak_delivery(
    bot_id: int | None,
    group_id: int | None,
    user_id: int | None,
    token: str,
    *,
    window_seconds: int,
    max_total_seconds: int,
    reply_text: str = "",
    now: float | None = None,
) -> bool:
    if bot_id is None or group_id is None or user_id is None or not str(token or "").strip():
        return False
    ts = time.monotonic() if now is None else float(now)
    k = _key(int(bot_id), int(group_id), int(user_id))
    with _lock:
        st = _states.get(k)
        if st is None or not st.token or st.token != str(token):
            return False
        if not _window_valid(st, ts=ts, window_seconds=window_seconds, max_total_seconds=max_total_seconds):
            return False
        if st.confirmed:
            return True
        st.confirmed = True
        st.reply_text = str(reply_text or "").strip()[:500]
        return True


def in_followup_window(
    bot_id: int | None,
    group_id: int | None,
    user_id: int | None,
    *,
    window_seconds: int,
    max_total_seconds: int,
    now: float | None = None,
) -> bool:
    if bot_id is None or group_id is None or user_id is None:
        return False
    k = _key(int(bot_id), int(group_id), int(user_id))
    with _lock:
        st = _states.get(k)
    if st is None or not st.confirmed:
        return False
    ts = time.monotonic() if now is None else float(now)
    return _window_valid(st, ts=ts, window_seconds=window_seconds, max_total_seconds=max_total_seconds)


def _tokens(text: str) -> set[str]:
    tokens: set[str] = set()
    for match in _TOKEN_RE.finditer(str(text or "").casefold()):
        token = match.group(0)
        tokens.add(token)
        if not token.isascii():
            tokens.update(token[index : index + 2] for index in range(len(token) - 1))
    return tokens


def _continues_previous_reply(previous_reply: str, current_text: str) -> bool:
    current = str(current_text or "").strip()
    previous = str(previous_reply or "").strip()
    if not current or not previous:
        return False
    if is_topic_followup(current) or is_followup_stop_request(current):
        return is_topic_followup(current)
    current_tokens = _tokens(current)
    previous_tokens = _tokens(previous)
    if current_tokens & previous_tokens:
        return True
    compact = current.rstrip("。！？!?，,、~～ ")
    if compact in _SHORT_ANSWER_WORDS:
        return any(cue in previous for cue in _PROMPT_CUES)
    asked = any(cue in previous for cue in _PROMPT_CUES)
    if asked and len(compact) <= 16 and any(pattern.search(compact) for pattern in _SHORT_ANSWER_PATTERNS):
        return True
    return asked and any(compact.startswith(cue) for cue in _CONTINUATION_CUES) and len(compact) <= 24


def is_followup_continuation(
    bot_id: int | None,
    group_id: int | None,
    user_id: int | None,
    text: str,
    *,
    window_seconds: int,
    max_total_seconds: int,
    now: float | None = None,
) -> bool:
    """仅确认窗口有效，且当前消息确实承接牛牛上一轮已送达的问句。"""
    if not in_followup_window(
        bot_id,
        group_id,
        user_id,
        window_seconds=window_seconds,
        max_total_seconds=max_total_seconds,
        now=now,
    ):
        return False
    k = _key(int(bot_id), int(group_id), int(user_id))
    with _lock:
        st = _states.get(k)
        previous = st.reply_text if st is not None else ""
    return _continues_previous_reply(previous, text)

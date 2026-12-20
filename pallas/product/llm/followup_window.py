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
_TIME_ANSWER_RE = re.compile(
    r"^(?:(?:今天|明天|后天|大后天|今早|明早|今晚|明晚|上午|下午|晚上|中午|早上|凌晨|周末|马上|等会|待会|一会儿|晚点|"
    r"[一二三四五六七八九十两\d]{1,2}[点号](?:半|[一二三四五六七八九十两\d]{1,2}分?)?|"
    r"\d+分钟?|\d+天|几天){1,3})(?:吧|啊|呀|的|见|去|行|好)?$"
)
_QUESTION_CUES = (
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
)
_CONTINUATION_CUES = ("然后", "后来", "接着", "之后", "还有", "那", "所以", "继续", "不过", "另外")
_TOPIC_STOP_TOKENS = frozenset({
    "今天",
    "明天",
    "后天",
    "今晚",
    "明晚",
    "现在",
    "刚才",
    "本来",
    "后来",
    "然后",
    "接着",
    "之后",
    "还有",
    "所以",
    "不过",
    "另外",
    "一下",
    "一点",
    "这个",
    "那个",
    "什么",
    "怎么",
    "哪里",
    "哪儿",
    "几点",
    "多少",
    "可以",
    "没有",
    "不是",
    "有人",
    "时候",
    "我的",
    "你的",
    "他的",
    "她的",
    "我们",
    "你们",
    "他们",
    "大家",
    "正在",
    "准备",
    "打算",
    "是不是",
    "要不要",
    "能不能",
    "有没有",
    "为什么",
})
_STOP_PHRASES = (
    "别插话",
    "别插嘴",
    "别接话",
    "不要接话",
    "别接梗",
    "不要接梗",
    "别接茬",
    "别回我",
    "不要回我",
    "不用回我",
    "别回消息",
    "不要回消息",
    "不用回消息",
    "不用回",
    "别说话",
    "先别说话",
    "别说了",
    "不要说了",
    "先别说",
    "别回复",
    "不要回复",
    "不用回复",
    "安静点",
    "安静一下",
    "先安静",
    "安静会",
    "闭嘴",
    "停止接话",
    "停梗",
)
_STOP_EXACT_RE = re.compile(r"^(?:别|不要|不用)回了?$")


def _compile_stop_pattern(phrase: str) -> re.Pattern[str]:
    if phrase.startswith("别"):
        prefix = r"(?<![特分告类级区差个识性])"
    elif phrase.startswith(("不要", "不用")):
        prefix = r"(?<![要再])"
    else:
        prefix = ""
    return re.compile(prefix + re.escape(phrase))


_STOP_PATTERNS = tuple(_compile_stop_pattern(phrase) for phrase in _STOP_PHRASES)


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


def is_direct_stop_request(text: str) -> bool:
    plain = text.strip("。！？!?，,、~～ ")
    return bool(_STOP_EXACT_RE.fullmatch(plain)) or plain.removeprefix("先") in _STOP_PHRASES or plain in _STOP_PHRASES


def is_followup_stop_request(text: str) -> bool:
    plain = str(text or "").strip().strip("。！？!?，,、~～ ")
    if not plain or len(plain) > 24:
        return False
    return bool(_STOP_EXACT_RE.fullmatch(plain)) or any(pattern.search(plain) for pattern in _STOP_PATTERNS)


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


def _meaningful_tokens(text: str) -> set[str]:
    return {token for token in _tokens(text) if token not in _TOPIC_STOP_TOKENS}


def _looks_like_question(text: str) -> bool:
    plain = str(text or "").strip()
    return bool(plain) and any(cue in plain for cue in _QUESTION_CUES)


def _extract_choice_options(previous_reply: str) -> list[str]:
    previous = str(previous_reply or "")
    if "还是" not in previous:
        return []
    left, right = previous.split("还是", 1)
    splitter = re.compile(r"[，,。！!？?；;：:\n]")
    left = splitter.split(left)[-1].strip()
    right = splitter.split(right)[0].strip()
    leading = re.compile(
        r"^(?:那么?|所以|请问|你|我|他|她|你们|我们|大家|"
        r"觉得|想|要|打算|准备|计划|是|会|能|可以|喜欢|倾向|选|吃|喝|去|买|用|做|玩|点|定|看)*"
    )
    options: list[str] = []
    for side in (left, right):
        option = leading.sub("", side).strip()
        option = re.sub(r"(?:呢|啊|呀|吧|吗|了|怎么样)$", "", option).strip()
        if 1 <= len(option) <= 16 and option not in options:
            options.append(option)
    return options


def answers_choice(previous_reply: str, current_text: str) -> bool:
    compact = current_text.strip().rstrip("。！？!?，,、~～ ")
    if not compact or len(compact) > 16 or current_text.strip().endswith(("?", "？")):
        return False
    answer = compact.removesuffix("的")
    return any(
        option in compact or (len(answer) >= 2 and answer in option)
        for option in _extract_choice_options(previous_reply)
    )


def _continues_previous_reply(previous_reply: str, current_text: str) -> bool:
    current = str(current_text or "").strip()
    previous = str(previous_reply or "").strip()
    if not current or not previous:
        return False
    if is_topic_followup(current):
        return True
    if is_followup_stop_request(current):
        return False
    compact = current.rstrip("。！？!?，,、~～ ")
    if answers_choice(previous, current):
        return True
    asked = _looks_like_question(previous)
    if asked and not current.endswith(("?", "？")):
        answer = compact.removeprefix("我").removeprefix("不")
        if len(answer) == 1 and f"{answer}不{answer}" in previous:
            return True
    if asked and compact in _SHORT_ANSWER_WORDS:
        return True
    if len(compact) <= 12 and _TIME_ANSWER_RE.fullmatch(compact):
        return bool(re.search(r"几点|什么时候|何时|哪天|几号|多久|多长时间|什么时间|哪一天|哪一刻|几时", previous))
    if _meaningful_tokens(compact) & _meaningful_tokens(previous):
        return True
    return asked and len(compact) <= 24 and any(compact.startswith(cue) for cue in _CONTINUATION_CUES)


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

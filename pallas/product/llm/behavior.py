"""Scene-aware behavior primitives for llm_chat."""

from __future__ import annotations

import hashlib
import re
import time
from collections import OrderedDict, deque
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

if TYPE_CHECKING:
    from collections.abc import Mapping


class BehaviorScene(StrEnum):
    PROVOCATION = "provocation"
    BANTER = "banter"
    SMALLTALK = "smalltalk"
    VENTING = "venting"
    GROUP_THREADING = "group_threading"
    LIGHT_HELP = "light_help"


class BehaviorAction(StrEnum):
    LIGHT_TEASE_AND_CLOSE = "light_tease_and_close"
    ACK_THEN_SHORT_REPLY = "ack_then_short_reply"
    FOLLOW_JOKE_ONCE = "follow_joke_once"
    ACK_EMOTION_NO_LECTURE = "ack_emotion_no_lecture"
    STAY_ON_CURRENT_TOPIC = "stay_on_current_topic"
    AVOID_FORCED_TOPIC_SHIFT = "avoid_forced_topic_shift"
    BRIEF_MULTI_PARTY_ANCHOR = "brief_multi_party_anchor"
    SHORT_HELP_THEN_STOP = "short_help_then_stop"


class BehaviorOutcome(StrEnum):
    ENGAGED = "engaged"
    NEUTRAL = "neutral"
    IGNORED = "ignored"
    AWKWARD = "awkward"
    DERAILED = "derailed"


class BehaviorPattern(BaseModel):
    pattern_id: str
    scene: BehaviorScene
    action: BehaviorAction
    scope_group_id: int | None = None
    success_score: int = 0
    manual_score: int = 0
    disabled: bool = False
    persona_affinity: str = ""
    trigger_features: list[str] = Field(default_factory=list)
    reference_examples: list[str] = Field(default_factory=list)
    applied_outcome_ids: list[str] = Field(default_factory=list)


class BehaviorRun(BaseModel):
    request_id: str
    turn_id: str = ""
    group_id: int | None = None
    user_id: int | None = None
    bot_id: int | None = None
    created_at: int = 0
    scene: BehaviorScene
    user_text: str = ""
    reply_text: str = ""
    bubble_count: int = 1
    bubble_rhythm: str = "single"
    selected_pattern_ids: list[str] = Field(default_factory=list)
    selected_actions: list[BehaviorAction] = Field(default_factory=list)
    behavior_hint_text: str = ""
    final_outcome: BehaviorOutcome | None = None
    score_delta: int = 0
    auto_feedback_payload: dict[str, Any] = Field(default_factory=dict)
    manual_labels: list[str] = Field(default_factory=list)
    disabled: bool = False
    effects_applied: bool = False


BEHAVIOR_EXPLORATION_RATE = 0.05
_EXPLORATION_BLOCK_SCORE = -1.0


_PROVOCATION_TOKENS = ("效忠", "反党", "走资派", "快说", "表态", "忠诚")
_DIRECT_ATTACK_TOKENS = (
    "废物",
    "垃圾",
    "脑残",
    "智障",
    "弱智",
    "蠢货",
    "滚蛋",
    "滚开",
    "滚回去",
    "滚出去",
    "滚吧",
    "闭嘴",
    "去死",
    "煞笔",
    "傻逼",
    "没用",
    "有病",
    # 补充常见贬损/辱骂（均为指向性攻击词，非歧义口头禅）
    "狗东西",
    "狗杂种",
    "畜生",
    "杂种",
    "蠢猪",
    "猪脑子",
    "白痴",
    "神经病",
    "混账",
    "王八蛋",
    "不要脸",
    "贱人",
    "婊子",
    "人渣",
    "废物点心",
)
_VENTING_TOKENS = ("烦死", "气死", "无语", "沃日", "绷不住", "受不了")
_BANTER_TOKENS = ("哈哈", "笑死", "乐死", "蚌埠住", "玩梗", "接梗", "开玩笑")
_REQUEST_TOKENS = ("帮我", "帮忙", "怎么", "咋办", "如何", "排查")
_HELP_TOKENS = ("为啥", "为什么", "咋", "能不能", "可以吗", "报错")
_ADDRESSED_FEEDBACK = r"^\s*(?:哈哈+[，, ]*)?(?:(?:牛牛[，, ]*)?你|牛牛[，, ]*)(?:刚才|刚刚|这次)?"
_FEEDBACK_START = r"^\s*(?:哈哈+[，, ]*)?(?:牛牛[，, ]*)?(?:你(?:刚才|刚刚|这次)?)?(?:又|完全|有点)?"
_FEEDBACK_END = r"(?:了|啦)?[啊呀吧哦诶嘛呢]*(?=$|[\s，,。.!！?？、~～])"
_DERAILED_RE = re.compile(
    _FEEDBACK_START
    + r"(别?跑题|答偏|串台|答非所问|别?扯远|不是在说这个|不是这个(?:意思|问题)?|别转话题|别转移话题|别岔开|别拐弯)"
    + r"(?:好吗)?"
    + _FEEDBACK_END
)
_NEGATIVE_RE = re.compile(
    rf"(?:{_ADDRESSED_FEEDBACK}(?:又|完全)?(说错|看错|认错|理解错|搞错|在说啥)|"
    rf"{_FEEDBACK_START}(没懂|没看懂|什么玩意儿?|好尴尬|太尴尬|好怪)){_FEEDBACK_END}"
)
_ENGAGED_RE = re.compile(r"[?？]|然后|所以|笑死|哈哈|确实|(?:^|[\s，,。！!])(行|草)(?=[啊呀吧哦啦]|$|[\s，,。！!])")


_ACTION_HINTS: dict[BehaviorAction, str] = {
    BehaviorAction.LIGHT_TEASE_AND_CLOSE: "这类怪话先接住，轻吐槽一句就收。",
    BehaviorAction.ACK_THEN_SHORT_REPLY: "先接住这句，再短回一句，不要铺开解释。",
    BehaviorAction.FOLLOW_JOKE_ONCE: "顺着梗接一次就好，不要越聊越偏。",
    BehaviorAction.ACK_EMOTION_NO_LECTURE: "先接情绪，不要马上上价值或教育。",
    BehaviorAction.STAY_ON_CURRENT_TOPIC: "只回当前这一句，不要扩成新话题。",
    BehaviorAction.AVOID_FORCED_TOPIC_SHIFT: "别突然拐去别的话题。",
    BehaviorAction.BRIEF_MULTI_PARTY_ANCHOR: "多人插话时只抓一个最该接的锚点。",
    BehaviorAction.SHORT_HELP_THEN_STOP: "给短帮助就收，不强行追问。",
}


def default_behavior_pattern_seeds() -> list[BehaviorPattern]:
    """全局默认行为规则（无群限定）；仅在 patterns.json 不存在时落盘。"""
    return [
        BehaviorPattern(
            pattern_id="seed-provocation-tease",
            scene=BehaviorScene.PROVOCATION,
            action=BehaviorAction.LIGHT_TEASE_AND_CLOSE,
            manual_score=2,
            trigger_features=["provocation", "weird_demand"],
            reference_examples=["快说誓死效忠××", "你表个态"],
        ),
        BehaviorPattern(
            pattern_id="seed-banter-follow-once",
            scene=BehaviorScene.BANTER,
            action=BehaviorAction.FOLLOW_JOKE_ONCE,
            manual_score=2,
            trigger_features=["joke", "meme"],
            reference_examples=["哈哈笑死", "这个梗典"],
        ),
        BehaviorPattern(
            pattern_id="seed-smalltalk-ack-short",
            scene=BehaviorScene.SMALLTALK,
            action=BehaviorAction.ACK_THEN_SHORT_REPLY,
            manual_score=2,
            trigger_features=["chitchat"],
            reference_examples=["今天好闲", "随便聊聊"],
        ),
        BehaviorPattern(
            pattern_id="seed-smalltalk-no-topic-shift",
            scene=BehaviorScene.SMALLTALK,
            action=BehaviorAction.AVOID_FORCED_TOPIC_SHIFT,
            manual_score=1,
            trigger_features=["stay_topic"],
            reference_examples=["就这个事", "别扯远"],
        ),
        BehaviorPattern(
            pattern_id="seed-venting-ack-emotion",
            scene=BehaviorScene.VENTING,
            action=BehaviorAction.ACK_EMOTION_NO_LECTURE,
            manual_score=2,
            trigger_features=["vent", "emotion"],
            reference_examples=["烦死了", "真的绷不住"],
        ),
        BehaviorPattern(
            pattern_id="seed-group-threading-anchor",
            scene=BehaviorScene.GROUP_THREADING,
            action=BehaviorAction.BRIEF_MULTI_PARTY_ANCHOR,
            manual_score=2,
            trigger_features=["multi_party", "overlap"],
            reference_examples=["你们先等等我问牛牛", "A B C 一起插话"],
        ),
        BehaviorPattern(
            pattern_id="seed-group-threading-stay",
            scene=BehaviorScene.GROUP_THREADING,
            action=BehaviorAction.STAY_ON_CURRENT_TOPIC,
            manual_score=1,
            trigger_features=["current_turn"],
            reference_examples=["你先回我这个"],
        ),
        BehaviorPattern(
            pattern_id="seed-light-help-short",
            scene=BehaviorScene.LIGHT_HELP,
            action=BehaviorAction.SHORT_HELP_THEN_STOP,
            manual_score=2,
            trigger_features=["question", "how_to"],
            reference_examples=["这怎么弄", "为啥不行啊"],
        ),
    ]


def classify_behavior_scene(*, user_text: str, recent_texts: list[str], has_multi_party_overlap: bool) -> BehaviorScene:
    from pallas.product.llm.shut_up import is_shut_up_text

    text = str(user_text or "").strip()
    if not text:
        return BehaviorScene.SMALLTALK
    if is_shut_up_text(text):
        # 闭嘴指令勿误判成求助
        return BehaviorScene.SMALLTALK
    if any(token in text for token in _PROVOCATION_TOKENS):
        return BehaviorScene.PROVOCATION
    if any(token in text for token in _REQUEST_TOKENS):
        return BehaviorScene.LIGHT_HELP
    if has_multi_party_overlap:
        return BehaviorScene.GROUP_THREADING
    if any(token in text for token in _VENTING_TOKENS):
        return BehaviorScene.VENTING
    if any(token in text for token in _HELP_TOKENS):
        return BehaviorScene.LIGHT_HELP
    if any(token in text for token in _BANTER_TOKENS):
        return BehaviorScene.BANTER
    if "?" in text or "？" in text:
        return BehaviorScene.LIGHT_HELP
    if (
        recent_texts
        and any("@" in item or "：" in item for item in recent_texts[-3:])
        and len({item[:1] for item in recent_texts[-3:] if item}) >= 2
    ):
        return BehaviorScene.GROUP_THREADING
    return BehaviorScene.SMALLTALK


def detect_attack_pressure(
    *,
    user_text: str,
    recent_turns: list[Any],
    is_to_me: bool,
    now: int | None = None,
    window_sec: int = 30,
) -> str:
    """检测本轮是否形成连续的、明确指向 bot 的攻击压力。

    只把当前直接对 bot 的消息作为入口，避免群里其他人的互骂触发 bot 反击。
    仅累计当前用户在短窗口内的 user turn，避免助手回复或久远冲突升级本轮。
    """
    if not is_to_me or not any(token in str(user_text or "") for token in _DIRECT_ATTACK_TOKENS):
        return "none"
    cutoff = int(now if now is not None else time.time()) - max(1, int(window_sec))
    attack_count = 1
    for turn in recent_turns[-4:]:
        if isinstance(turn, dict):
            role = str(turn.get("role") or "")
            content = str(turn.get("content") or "")
            created_at = int(turn.get("created_at") or 0)
        else:
            role = str(getattr(turn, "role", "") or "")
            content = str(getattr(turn, "content", "") or "")
            created_at = int(getattr(turn, "created_at", 0) or 0)
        if (
            role == "user"
            and created_at > 0
            and created_at >= cutoff
            and any(token in content for token in _DIRECT_ATTACK_TOKENS)
        ):
            attack_count += 1
    if attack_count >= 3:
        return "high"
    if attack_count >= 2:
        return "medium"
    return "none"


def attack_pressure_details(
    *,
    user_text: str,
    recent_turns: list[Any],
    is_to_me: bool,
    now: int | None = None,
    window_sec: int = 30,
) -> tuple[int, int]:
    """Return distinct current attack tokens and recent directed attack turns."""
    if not is_to_me:
        return 0, 0
    token_count = sum(token in str(user_text or "") for token in _DIRECT_ATTACK_TOKENS)
    if token_count == 0:
        return 0, 0
    cutoff = int(now if now is not None else time.time()) - max(1, int(window_sec))
    recent_count = 0
    for turn in recent_turns[-4:]:
        if isinstance(turn, dict):
            role = str(turn.get("role") or "")
            content = str(turn.get("content") or "")
            created_at = int(turn.get("created_at") or 0)
        else:
            role = str(getattr(turn, "role", "") or "")
            content = str(getattr(turn, "content", "") or "")
            created_at = int(getattr(turn, "created_at", 0) or 0)
        if role == "user" and created_at >= cutoff and any(token in content for token in _DIRECT_ATTACK_TOKENS):
            recent_count += 1
    return token_count, recent_count


def build_retaliation_hint(*, pressure: str, affinity: float | None) -> str:
    if pressure not in {"medium", "high"}:
        return ""
    value = float(affinity) if affinity is not None else 0.0
    if value >= 0.4:
        tone = "关系较熟，可以嘴硬调侃两句，但别真伤人"
    elif value <= -0.15:
        tone = "关系偏冷，语气可以冷硬，明确挡回去并尽快收束"
    else:
        tone = "关系一般，直接指出对方连续攻击，简短挡回，不升级辱骂"
    level = "连续攻击已明显升级" if pressure == "high" else "对方已连续攻击"
    return f"【本轮临时反应】{level}；{tone}。不要无缘无故扩大战火，也不要照搬攻击词。"


def select_behavior_patterns(
    *,
    scene: BehaviorScene,
    group_id: int | None,
    patterns: list[BehaviorPattern],
    recent_scores: Mapping[str, float] | None = None,
    recent_sample_counts: Mapping[str, int] | None = None,
    exploration_key: str = "",
    exploration_rate: float = BEHAVIOR_EXPLORATION_RATE,
    limit: int = 2,
) -> list[BehaviorPattern]:
    scores = recent_scores or {}
    sample_counts = recent_sample_counts or {}
    rows = [
        item
        for item in patterns
        if not item.disabled
        and item.scene == scene
        and (item.scope_group_id is None or item.scope_group_id == group_id)
    ]
    rows.sort(
        key=lambda item: (
            0 if group_id is not None and item.scope_group_id == group_id else 1,
            -(scores.get(item.pattern_id, 0.0) + item.manual_score),
            item.pattern_id,
        )
    )
    if exploration_key and 0 < exploration_rate <= 1 and len(rows) > 1:
        digest = hashlib.sha256(str(exploration_key).encode("utf-8")).digest()
        should_explore = int.from_bytes(digest[:8], "big") / 2**64 < exploration_rate
        if should_explore:
            group_scope = rows[0].scope_group_id if group_id is not None else None
            candidates = [
                item
                for item in rows[1:]
                if (
                    item.scope_group_id == group_scope
                    and item.manual_score >= 0
                    and scores.get(item.pattern_id, 0.0) > _EXPLORATION_BLOCK_SCORE
                )
            ]
            if candidates:
                candidates.sort(
                    key=lambda item: (
                        int(sample_counts.get(item.pattern_id, 0)),
                        hashlib.sha256(f"{exploration_key}:{item.pattern_id}".encode()).hexdigest(),
                        item.pattern_id,
                    )
                )
                selected = candidates[0]
                rows = [selected, *[item for item in rows if item is not selected]]
    return rows[: max(1, int(limit))]


def build_behavior_hint_text(*, scene: BehaviorScene, actions: list[BehaviorAction]) -> str:
    lines = [_ACTION_HINTS[item] for item in actions if item in _ACTION_HINTS]
    if not lines:
        return ""
    return "【本轮行为参考】\n- " + "\n- ".join(lines[:2])


def map_behavior_outcome_score(outcome: BehaviorOutcome) -> int:
    return {
        BehaviorOutcome.ENGAGED: 2,
        BehaviorOutcome.NEUTRAL: 0,
        BehaviorOutcome.IGNORED: -1,
        BehaviorOutcome.AWKWARD: -2,
        BehaviorOutcome.DERAILED: -3,
    }[outcome]


def infer_behavior_outcome(
    *,
    run: BehaviorRun,
    turns: list[Any],
    ambient_turns: list[Any] | None = None,
    now: int,
    window_sec: int = 90,
) -> BehaviorOutcome | None:
    outcome, _payload = infer_behavior_feedback(
        run=run,
        turns=turns,
        ambient_turns=ambient_turns,
        now=now,
        window_sec=window_sec,
    )
    return outcome


def confirmed_topics(run: BehaviorRun, followup: str) -> list[str]:
    from pallas.product.llm.followup_window import answers_choice, is_followup_stop_request
    from pallas.product.llm.memory.followup_guard import allows_topic_followup, episode_topics
    from pallas.product.llm.turn_style_layers import normalize_utterance_key

    voluntary = run.auto_feedback_payload.get("voluntary_reply") is True
    if not run.group_id or not run.user_id:
        return []
    if run.scene != BehaviorScene.SMALLTALK and not (voluntary and run.scene == BehaviorScene.GROUP_THREADING):
        return []
    if not allows_topic_followup(f"{run.user_text} {run.reply_text} {followup}") or is_followup_stop_request(followup):
        return []
    if normalize_utterance_key(run.user_text) == normalize_utterance_key(followup):
        return []
    original = episode_topics(run.user_text)
    answer = episode_topics(followup)
    shared = original & answer
    if not shared and answer and answers_choice(run.reply_text, followup):
        shared = original & episode_topics(run.reply_text)
    return sorted(term for term in shared if term.isalpha() and 2 <= len(term) <= 16)


def topic_followup(run: BehaviorRun, turns: list[Any]) -> str:
    first = turns[0]
    if len(turns) < 2 or not re.fullmatch(r"(?:嗯+|对|是的|对啊|哈哈+)[，。！!~～]*", first.content.strip()):
        return first.content
    second = turns[1]
    if (
        int(second.created_at) - int(first.created_at) <= 10
        and getattr(second, "user_id", None) == getattr(first, "user_id", None) == run.user_id
    ):
        return second.content
    return first.content


def derailment_signals(text: str) -> list[str]:
    match = _DERAILED_RE.match(text)
    return [match[1]] if match else []


def expresses_interest(reply: str) -> bool:
    return bool(re.search(r"我(?:也|还|挺|好)?(?:想看|喜欢|好奇|想试|想吃|想听)|给我看看", reply))


_activity: OrderedDict[tuple[int, int, int], deque[int]] = OrderedDict()


def observe_group_activity(bot_id: int, group_id: int, user_id: int, now: int) -> None:
    """仅保存入站时间，补足未进入 LLM 会话的群聊活动。"""
    while _activity and next(iter(_activity.values()))[-1] < now - 600:
        _activity.popitem(last=False)
    key = bot_id, group_id, user_id
    times = _activity.pop(key, None)
    if times is None:
        if len(_activity) >= 8192:
            _activity.popitem(last=False)
        times = deque(maxlen=64)
    while times and times[0] < now - 600:
        times.popleft()
    times.append(now)
    _activity[key] = times


def infer_behavior_feedback(
    *,
    run: BehaviorRun,
    turns: list[Any],
    ambient_turns: list[Any] | None = None,
    now: int,
    window_sec: int = 90,
) -> tuple[BehaviorOutcome | None, dict[str, Any]]:
    if run.final_outcome is not None or int(run.created_at) <= 0:
        return None, {}
    later_user_turns = [
        item
        for item in turns
        if str(getattr(item, "role", "")).strip() == "user"
        and getattr(item, "user_id", run.user_id) == run.user_id
        and int(getattr(item, "created_at", 0) or 0) > int(run.created_at)
    ]
    ambient_later_turns = [
        item
        for item in list(ambient_turns or [])
        if str(getattr(item, "role", "")).strip() == "user"
        and int(getattr(item, "created_at", 0) or 0) > int(run.created_at)
    ]
    # 本人下一次收到回复后，新的反馈不再归给上一轮。
    end_time = run.created_at + max(20, int(window_sec))
    for turn in turns:
        if (
            str(getattr(turn, "role", "")).strip() != "assistant"
            or getattr(turn, "user_id", run.user_id) != run.user_id
        ):
            continue
        timestamp = int(getattr(turn, "created_at", 0) or 0)
        if run.created_at < timestamp < end_time:
            end_time = timestamp

    def within_window(item: object) -> bool:
        return int(getattr(item, "created_at", 0) or 0) <= end_time

    window_session_turns = [item for item in later_user_turns if within_window(item)]
    window_ambient_turns = [item for item in ambient_later_turns if within_window(item)]
    window_user_turns = window_session_turns or [
        item
        for item in window_ambient_turns
        if run.user_id is not None and getattr(item, "user_id", None) == run.user_id
    ]
    # 触发原文在投递后才写入。其他同秒消息缺乏先后证据，保留未决。
    if not window_user_turns and any(
        str(getattr(item, "role", "")).strip() == "user"
        and getattr(item, "user_id", run.user_id) == run.user_id
        and int(getattr(item, "created_at", 0) or 0) == run.created_at
        and (not run.user_text or getattr(item, "content", "") != run.user_text)
        for source in (turns, ambient_turns or ())
        for item in source
    ):
        return None, {}
    window_turns = sorted(
        window_user_turns or window_ambient_turns,
        key=lambda item: int(getattr(item, "created_at", 0) or 0),
    )[:3]
    if not window_turns:
        times = _activity.get((run.bot_id, run.group_id, run.user_id), ())
        observed = sum(run.created_at < ts <= end_time and now - 600 <= ts <= now for ts in times)
        if observed:
            if now < end_time:
                return None, {}
            source, signal = "ambient", "same_user_activity"
        elif later_user_turns or ambient_later_turns:
            source, signal = "session", "followup_outside_window"
        elif now >= end_time:
            source, signal = "timeout", "timeout_without_followup"
        else:
            return None, {}
        outcome = BehaviorOutcome.IGNORED if source == "timeout" else BehaviorOutcome.NEUTRAL
        return outcome, {
            "source": source,
            "matched_signal": signal,
            "matched_tokens": [],
            "observed_turn_count": observed,
            "shadow_feedback": {
                "status": "insufficient_evidence",
                "reason": signal,
                "observed_turn_count": observed,
            },
        }
    messages = [str(getattr(item, "content", "") or "").strip() for item in window_turns]
    if window_ambient_turns and window_session_turns:
        source = "mixed"
    elif window_ambient_turns:
        source = "ambient"
    else:
        source = "session"
    run_user_id = int(run.user_id or 0)
    run_bot_id = int(run.bot_id or 0)
    confirmed_bystanders = (
        run_user_id > 0
        and bool(window_ambient_turns)
        and all(
            isinstance(sender_id := getattr(item, "user_id", None), int)
            and not isinstance(sender_id, bool)
            and sender_id > 0
            and sender_id not in {run_user_id, run_bot_id}
            for item in window_ambient_turns
        )
    )
    shadow_feedback = (
        {
            "status": "insufficient_evidence",
            "reason": "bystander_only",
            "observed_turn_count": len(window_ambient_turns),
        }
        if confirmed_bystanders and not window_session_turns
        else None
    )
    if matched := [token for text in messages for token in derailment_signals(text)]:
        outcome = BehaviorOutcome.DERAILED
        matched_signal = "derailed_token"
    elif matched := [match[1] or match[2] for text in messages if (match := _NEGATIVE_RE.match(text))]:
        outcome = BehaviorOutcome.AWKWARD
        matched_signal = "negative_token"
    elif matched := [m[1] or m[0] for text in messages for m in _ENGAGED_RE.finditer(text)]:
        outcome = BehaviorOutcome.ENGAGED
        matched_signal = "engaged_token"
    elif window_ambient_turns and not window_session_turns:
        outcome = BehaviorOutcome.IGNORED
        matched_signal = "ambient_continued_without_pickup"
        matched = []
    else:
        outcome = BehaviorOutcome.NEUTRAL
        matched_signal = "default_neutral"
        matched = []
    payload = {
        "source": source,
        "matched_signal": matched_signal,
        "matched_tokens": list(dict.fromkeys(matched)),
        "observed_turn_count": len(window_turns),
    }
    if shadow_feedback is not None:
        payload["shadow_feedback"] = shadow_feedback
    if window_session_turns and outcome in (BehaviorOutcome.NEUTRAL, BehaviorOutcome.ENGAGED):
        if topics := confirmed_topics(run, topic_followup(run, window_turns)):
            payload["confirmed_topics"] = topics
    return outcome, payload

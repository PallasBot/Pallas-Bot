"""接话必要性评分：决定是否值得抢话 / 进 LLM 补位。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from pallas.product.llm.followup_window import is_topic_followup

REPLY_NECESSITY_TRIGGER_SCORE = 50
# 无 reply cue 时，低于此分不抢话（避免仅靠 back_forth+pool 刷到 25~30）
REPLY_NECESSITY_NO_CUE_FLOOR = 45

_CQ_AT_RE = re.compile(r"\[CQ:at,qq=(\d+)\]", re.IGNORECASE)
_URL_RE = re.compile(r"(https?://|www\.|b23\.tv|t\.cn/)", re.IGNORECASE)
_EMOJI_ONLY_RE = re.compile(
    r"^[\s\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0000FE00-\U0000FE0F\U0000200D❤️🧡💛💚💙💜🖤🤍🤎💢]+$",
    re.UNICODE,
)
_DIRECT_REQUEST_TERMS = ("帮我", "帮忙", "能不能", "可以吗", "要不要")
_REPLY_OBLIGATION_RE = re.compile(
    r"[?？]|(?:怎么|如何|为什么|为啥|吗|么|能不能|可以吗|帮我|回我|快回|谁|什么|哪里|哪儿|哪|咋|"
    r"怎样|多少|几|有没有|要不要|会不会|是不是|能否|继续|再说|刚才|等等|等下|补一句|先别)"
)
_SPAM_PROMO_TERMS = (
    "点击即玩",
    "不用下载",
    "加我微信",
    "免费领",
    "引流",
    "扩列加",
    "无聊妹子",
    "陪聊",
)
_INCOMPLETE_UTTERANCES = frozenset({"你是", "我是", "那你", "然后", "所以", "因为"})
_SHORT_REACTIONS = frozenset({
    "哈哈",
    "哈哈哈",
    "草",
    "笑死",
    "好",
    "嗯",
    "啊",
    "哦",
    "6",
    "666",
    "？",
    "?",
    "！",
    "!",
})
DISTRESS_RE = re.compile(r"难受|难过|烦|累|崩溃|倒霉|失败了|没过|生病|哭")
SERIOUS_TURN_RE = re.compile(DISTRESS_RE.pattern + r"|求助|怎么办|咋办|帮我|停梗|别开玩笑|别调侃|认真点")
_NOISE_RE = re.compile(r"^[\W_\d]{1,6}$", re.UNICODE)
_SHORT_VENT_RE = re.compile(r"(?:烦|唉|累|难受|没绷住|服了|崩溃)[，,。.!！?？~～\s]*$")
SINGULAR_ADDRESS = re.compile(r"^(?:请问|那|所以|可是|但是)?[，, ]*你(?!们)")
_OPEN_GROUP_RE = re.compile(
    r"^(?:大家|各位|有人|有没有人|谁|你们|群里|请问|求推荐).*(?:吗|么|呢|[?？]|推荐|知道|会|能|怎么|哪|什么|谁|几|多少|帮|建议|想法)"
)
_CONTEXT_ONLY_QUESTION = re.compile(
    r"(?:你们|大家|各位)(?:知道吗|怎么了|怎么看|觉得呢)|"
    r"[这那]个(?:到底|又|还)?(?:应该|要|能|该)?(?:怎么|咋|如何)(?:选|弄|用|办|搞|操作)[啊呀呢]?"
)
_ACHIEVEMENT_TIME = r"终于|第一次|刚刚?|今天"
_ACHIEVEMENT_RESULT = r"成功|做完|写完|做好|完成|出窑|烧好|拿到|考过|通过|做出来"
ACHIEVEMENT_MARKERS = re.compile(rf"(?:{_ACHIEVEMENT_TIME}|{_ACHIEVEMENT_RESULT}|搞定|拿到证|上线)了?")
_SHARE_ACHIEVEMENT_RE = re.compile(
    rf"(?:(?:{_ACHIEVEMENT_TIME}).{{0,12}}(?:{_ACHIEVEMENT_RESULT})|"
    r"(?:成功了|做完了|写完了|搞定了|出窑了|烧好了|考过了|通过了|拿到证了)|"
    r"^(?!我(?:刚刚?|今天|终于)?上线).+上线了)"
)


@dataclass(frozen=True, slots=True)
class ReplyNecessityScore:
    score: int
    detail: str


ReplyNecessityGateDecision = Literal["proceed", "skip"]


@dataclass(frozen=True, slots=True)
class ReplyNecessityGateResult:
    decision: ReplyNecessityGateDecision
    score: int
    detail: str


def is_short_vent(text: str) -> bool:
    plain = str(text or "").strip()
    return len(plain) <= 24 and bool(_SHORT_VENT_RE.search(plain))


def is_high_frequency_short_reaction(text: str) -> bool:
    """高频短反应（对/6/666/？/草/好/嗯 等），真人语料里的即答主力。"""
    return str(text or "").strip() in _SHORT_REACTIONS


def is_low_value_social_turn(text: str, *, sustained: bool = False) -> bool:
    plain = str(text or "").strip()
    return (
        bool(plain)
        and len(plain) <= (48 if sustained else 24)
        and not (
            has_reply_obligation(plain) or looks_like_open_group_question(plain) or looks_like_shared_achievement(plain)
        )
    )


def has_reply_obligation(text: str) -> bool:
    return bool(_REPLY_OBLIGATION_RE.search(str(text or "").strip()))


def looks_like_open_group_question(text: str) -> bool:
    plain = str(text or "").strip()
    return len(plain) >= 5 and not SINGULAR_ADDRESS.match(plain) and bool(_OPEN_GROUP_RE.search(plain))


def is_ambient_question(text: str) -> bool:
    plain = text.strip()
    return (
        has_reply_obligation(plain)
        and not SINGULAR_ADDRESS.match(plain)
        and not is_incomplete_utterance(plain)
        and sum(char.isalnum() for char in plain) >= 8
    )


def looks_like_shared_achievement(text: str) -> bool:
    plain = str(text or "").strip()
    if not plain or plain.endswith(("?", "？")):
        return False
    return bool(_SHARE_ACHIEVEMENT_RE.search(plain))


def is_noise_fragment(text: str) -> bool:
    plain = str(text or "").strip()
    if not plain:
        return True
    if len(plain) == 1 and not ("\u4e00" <= plain <= "\u9fff"):
        return True
    if plain in _SHORT_REACTIONS and len(plain) <= 1:
        return True
    if _EMOJI_ONLY_RE.fullmatch(plain):
        return True
    if _NOISE_RE.fullmatch(plain):
        return True
    return False


def looks_like_spam_or_promo(text: str) -> bool:
    plain = str(text or "").strip()
    if not plain:
        return False
    if _URL_RE.search(plain) and len(plain) >= 24:
        return True
    return any(term in plain for term in _SPAM_PROMO_TERMS)


def is_incomplete_utterance(text: str, *, confirmed_followup: bool = False) -> bool:
    plain = str(text or "").strip()
    if not plain:
        return False
    if plain in _INCOMPLETE_UTTERANCES:
        return True
    if confirmed_followup and plain.endswith("的") and len(plain) >= 2:
        return False
    if len(plain) <= 3 and plain.endswith(("是", "的", "了")) and "?" not in plain and "？" not in plain:
        return True
    return False


def is_bystander_plain_text(text: str, *, bot_id: int | None = None) -> bool:
    """消息 @ 了别人且未 @ 本 bot 时视为旁观者位。"""
    plain = str(text or "")
    at_ids = [int(match.group(1)) for match in _CQ_AT_RE.finditer(plain)]
    if not at_ids:
        return False
    if bot_id is None:
        return True
    bot = int(bot_id)
    return bot not in at_ids


def score_reply_necessity(
    *,
    text: str,
    topic_interest: bool = False,
    is_to_me: bool = False,
    bot_id: int | None = None,
    bot_recently_replied: bool = False,
    has_recent_back_and_forth: bool = False,
    has_candidate_pool: bool = False,
    is_mentioned: bool = False,
    is_followup: bool = False,
    recent_bot_reply_count: int = 0,
    user_affinity: float | None = None,
    affinity_silence_threshold: float = -0.45,
    affinity_silence_max_penalty: int = 40,
    replied_recent_message: bool = False,
) -> ReplyNecessityScore:
    plain = str(text or "").strip()
    score = 0
    parts: list[str] = []

    if is_to_me:
        score += 55
        parts.append("to_me+55")
    if is_mentioned:
        score += 35
        parts.append("mention+35")
    if is_followup:
        score += 25
        parts.append("followup+25")
    if is_bystander_plain_text(plain, bot_id=bot_id) and not is_to_me:
        score -= 45
        parts.append("bystander-45")
    if is_noise_fragment(plain):
        score -= 40
        parts.append("noise-40")
    if looks_like_spam_or_promo(plain):
        score -= 50
        parts.append("spam-50")
    if is_incomplete_utterance(plain, confirmed_followup=is_followup) and not is_to_me:
        score -= 20
        parts.append("incomplete-20")
    if plain in _SHORT_REACTIONS:
        score -= 25
        parts.append("short_reaction-25")
    if any(term in plain for term in _DIRECT_REQUEST_TERMS):
        score += 25
        parts.append("request+25")
    reply_obligation = has_reply_obligation(plain) or (is_followup and is_topic_followup(plain))
    if reply_obligation:
        score += 20
        parts.append("obligation+20")
    open_group_question = looks_like_open_group_question(plain)
    shared_achievement = looks_like_shared_achievement(plain)
    if open_group_question:
        score += 15
        parts.append("open_question+15")
    if shared_achievement:
        score += 40
        parts.append("shared_achievement+40")
    if (
        is_low_value_social_turn(plain, sustained=topic_interest)
        and not (is_mentioned or is_followup or shared_achievement or open_group_question)
        and not replied_recent_message
    ):
        score += 40 if topic_interest else -35
        parts.append("topic_interest+40" if topic_interest else "low_social-35")
    if has_recent_back_and_forth:
        score += 15
        parts.append("back_forth+15")
    if has_candidate_pool:
        score += 10
        parts.append("pool+10")
    if replied_recent_message and not (is_noise_fragment(plain) or looks_like_spam_or_promo(plain)):
        score += 55
        parts.append("replied_recent+55")
    recent_presence = max(0, min(6, int(recent_bot_reply_count)))
    if recent_presence:
        if (is_to_me or is_mentioned or is_followup or replied_recent_message) and reply_obligation:
            parts.append("bot_presence_exempt")
        else:
            penalty = recent_presence * 8
            score -= penalty
            parts.append(f"bot_presence-{penalty}")
    elif bot_recently_replied and not is_to_me:
        score -= 20
        parts.append("bot_recent-20")
    if 2 <= len(plain) <= 24:
        score += 5
        parts.append("len_ok+5")
    if (
        user_affinity is not None
        and user_affinity < affinity_silence_threshold
        and not (is_to_me or is_mentioned or is_followup)
    ):
        ratio = (affinity_silence_threshold - user_affinity) / (1.0 + affinity_silence_threshold)
        penalty = int(round(max(0.0, min(1.0, ratio)) * float(affinity_silence_max_penalty)))
        if penalty > 0:
            score -= penalty
            parts.append(f"affinity-{penalty}")

    return ReplyNecessityScore(score=score, detail=",".join(parts) or "base")


def ambient_clarification_only(text: str, reply: str) -> bool:
    """只拦整条都在确认所指的反问，保留分享后的好奇和带实质回答的多泡回复。"""
    if not (is_ambient_question(text) or looks_like_open_group_question(text)):
        return False
    if not re.search(r"[?？]|你说的是哪", reply):
        return False
    parts = [s.strip() for s in re.split(r"[，,。！？?!；;\n]+", reply) if s.strip()]
    if not parts or len(parts) > 3:
        return False
    clarification = False
    for part in parts:
        if re.fullmatch(r"(?:我也?)?(?:不太?确定|没看懂|没看明白|不清楚|不知道)", part):
            continue
        if not re.fullmatch(r"(?:你说的是|这是|是)?哪[个款项位种][\w·]{1,14}", part):
            return False
        clarification = True
    return clarification


def ambient_topic_block(
    text: str, *, topic_interest: bool, has_recent_back_and_forth: bool, give_space: bool = False
) -> str:
    """候选入窗和提交复核使用相同的话题边界。"""
    if give_space:
        return "ambient_give_space"
    if SINGULAR_ADDRESS.match(text):
        return "bystander"
    if not text or is_noise_fragment(text):
        return "noise"
    if not topic_interest and _CONTEXT_ONLY_QUESTION.fullmatch(text.rstrip("？?！!。~～ ")):
        return "ambient_no_topic"
    if looks_like_open_group_question(text) or looks_like_shared_achievement(text):
        return ""
    if has_recent_back_and_forth:
        return "back_and_forth"
    return "" if topic_interest or is_ambient_question(text) else "ambient_no_topic"


def evaluate_reply_necessity_gate(
    *,
    text: str,
    is_to_me: bool = False,
    bot_id: int | None = None,
    bot_recently_replied: bool = False,
    has_recent_back_and_forth: bool = False,
    has_candidate_pool: bool = False,
    is_mentioned: bool = False,
    is_followup: bool = False,
    ambient_selected: bool = False,
    ambient_score: int = 0,
    give_space: bool = False,
    topic_interest: bool = False,
    recent_bot_reply_count: int = 0,
    threshold: int = REPLY_NECESSITY_TRIGGER_SCORE,
    user_affinity: float | None = None,
    affinity_silence_threshold: float = -0.45,
    affinity_silence_max_penalty: int = 40,
    replied_recent_message: bool = False,
) -> ReplyNecessityGateResult:
    plain = str(text or "").strip()
    if ambient_selected:
        block = ambient_topic_block(
            plain,
            topic_interest=topic_interest,
            has_recent_back_and_forth=has_recent_back_and_forth,
            give_space=give_space,
        )
        if recent_bot_reply_count or bot_recently_replied:
            block = "ambient_recent_reply"
        elif user_affinity is not None and not user_affinity >= affinity_silence_threshold:
            block = "ambient_affinity"
        elif is_bystander_plain_text(plain, bot_id=bot_id):
            block = "bystander"
        elif looks_like_spam_or_promo(plain):
            block = "spam"
        return ReplyNecessityGateResult("skip" if block else "proceed", ambient_score, block or "ambient_review")
    scored = score_reply_necessity(
        text=text,
        is_to_me=is_to_me,
        bot_id=bot_id,
        bot_recently_replied=bot_recently_replied,
        has_recent_back_and_forth=has_recent_back_and_forth,
        has_candidate_pool=has_candidate_pool,
        is_mentioned=is_mentioned,
        is_followup=is_followup,
        recent_bot_reply_count=recent_bot_reply_count,
        user_affinity=user_affinity,
        affinity_silence_threshold=affinity_silence_threshold,
        affinity_silence_max_penalty=affinity_silence_max_penalty,
        replied_recent_message=replied_recent_message,
    )
    decision: ReplyNecessityGateDecision = "proceed" if scored.score >= int(threshold) else "skip"
    if (
        decision == "skip"
        and (replied_recent_message or is_followup)
        and not is_noise_fragment(plain)
        and not looks_like_spam_or_promo(plain)
    ):
        decision = "proceed"
    return ReplyNecessityGateResult(decision=decision, score=scored.score, detail=scored.detail)

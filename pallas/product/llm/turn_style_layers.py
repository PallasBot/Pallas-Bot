"""本轮行为 / 措辞分层，以及同句重回辅助。"""

from __future__ import annotations

import re
from itertools import pairwise
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pallas.product.llm.models import ChatCompletionMessage
    from pallas.product.llm.session_models import LlmChatTurn

_WS_RE = re.compile(r"\s+")


def normalize_utterance_key(text: str, *, max_len: int = 80) -> str:
    plain = _WS_RE.sub("", str(text or "").strip()).lower()
    return plain[: max(8, int(max_len))]


def has_previous_exchange(user_text: str, recent_turns: list[LlmChatTurn]) -> bool:
    """只认当前会话内相邻且已回复的问答，正文由历史消息提供。"""
    key = normalize_utterance_key(user_text)
    if len(key) < 2:
        return False
    for turn, reply in pairwise(recent_turns):
        if (
            turn.role != "user"
            or reply.role != "assistant"
            or turn.user_id != reply.user_id
            or not reply.content.strip()
        ):
            continue
        previous = normalize_utterance_key(turn.content)
        if previous == key or (min(len(previous), len(key)) >= 6 and (key in previous or previous in key)):
            return True
    return False


def corrects_reply(text: str, reply: str, names: list[str]) -> bool:
    from pallas.product.llm.behavior import derailment_signals
    from pallas.product.llm.reply_grounding import CORRECTION_RE
    from pallas.product.persona.self_identity import self_reference

    if derailment_signals(text) or CORRECTION_RE.search(text):
        return True
    if not self_reference(reply, names):
        return False
    for name in names:
        alias = re.escape(name)
        if re.search(
            rf"你(?:自己)?(?:就|才|不就)?是[「“ ]?{alias}|{alias}[」” ]?(?:指的|说的)?(?:就|才)?是你",
            text,
            re.IGNORECASE,
        ):
            return True
    return False


def conversation_repair(
    text: str, recent_turns: list[LlmChatTurn], names: list[str], user_id: int, event_time: int | None
) -> bool:
    from pallas.product.llm.session_models import is_session_summary_turn

    if not event_time or len(recent_turns) < 2:
        return False
    previous, reply = recent_turns[-2:]
    if (
        previous.role != "user"
        or reply.role != "assistant"
        or previous.user_id != user_id
        or reply.user_id != user_id
        or not event_time - 120 <= previous.created_at <= reply.created_at <= event_time
        or is_session_summary_turn(previous)
        or not reply.content.strip()
    ):
        return False
    return corrects_reply(text, reply.content, names)


def tone_boundary(text: str) -> bool:
    from pallas.product.llm.followup_window import is_followup_stop_request
    from pallas.product.llm.memory.followup_guard import allows_topic_followup
    from pallas.product.llm.reply_necessity import has_reply_obligation

    return bool(
        has_reply_obligation(text)
        or is_followup_stop_request(text)
        or not allows_topic_followup(text)
        or re.search(r"换个?话题|不想再?聊|别再?提|说错|没事了|不聊了", text)
    )


def advancing_topic(first: str, second: str) -> bool:
    from pallas.product.llm.memory.followup_guard import episode_topics
    from pallas.product.llm.reply_necessity import ACHIEVEMENT_MARKERS, DISTRESS_RE

    def subject(text: str) -> set[str]:
        body = ACHIEVEMENT_MARKERS.sub(" ", DISTRESS_RE.sub(" ", text))
        return {term for term in episode_topics(body) if len(term) >= 2 and term.isalpha()}

    if re.sub(r"\W", "", first) == re.sub(r"\W", "", second):
        return False
    return bool(subject(first) & subject(second))


def recent_exchange_tone(
    text: str, recent_turns: list[LlmChatTurn], *, user_id: int, event_time: int | None
) -> str | None:
    """沿本人连续话题回看最多三轮，最近一次明确转折优先。"""
    from pallas.product.llm.reply_necessity import DISTRESS_RE, SERIOUS_TURN_RE, looks_like_shared_achievement

    if len(recent_turns) < 2 or not 1 < len(text) <= 24 or type(event_time) is not int or event_time <= 0:
        return None
    if (
        tone_boundary(text)
        or SERIOUS_TURN_RE.search(text)
        or looks_like_shared_achievement(text)
        or build_scene_tone_hint(text)
    ):
        return None
    anchor = None
    for depth, previous in enumerate(continuous_exchanges(text, recent_turns, user_id, event_time)):
        body = previous.content
        age = event_time - previous.created_at
        if anchor and age > 60:
            break
        distress = bool(DISTRESS_RE.search(body))
        if distress or looks_like_shared_achievement(body):
            if depth == 2 or age > 60:
                if anchor:
                    break
                return "【本轮场景】顺着眼前这句聊，刚才的心情只留一点在语气里，不翻回去问。"
            if anchor:
                if distress == anchor[0] and advancing_topic(body, anchor[1]):
                    return exchange_hint(distress, stronger=True)
                break
            anchor = distress, body
        elif SERIOUS_TURN_RE.search(body) or build_scene_tone_hint(body):
            break
    if anchor:
        return exchange_hint(anchor[0], stronger=False)
    return None


def exchange_hint(distress: bool, *, stronger: bool) -> str:
    if distress:
        mood = "语气里留一点心疼，不替对方下结论。" if stronger else "语气放轻些，不重复安慰。"
    else:
        mood = "带着兴奋劲儿，说点你自己想做的事。" if stronger else "带点高兴的余韵，不重复夸奖。"
    return f"【本轮场景】{mood}只接眼前的新话题，别再提上件事，也别追问。"


def continuous_exchanges(text: str, recent_turns: list[LlmChatTurn], user_id: int, event_time: int):
    from pallas.product.llm.memory.followup_guard import episode_topics
    from pallas.product.llm.session_models import is_session_summary_turn

    pivot = bool(re.match(r"算了[，,、 ]|结果|那(?:我|就|给|今晚)|所以", text))
    before = event_time
    for offset in range(2, min(len(recent_turns), 6) + 1, 2):
        previous, reply = recent_turns[-offset], recent_turns[1 - offset]
        if (
            previous.role != "user"
            or reply.role != "assistant"
            or previous.user_id != user_id
            or reply.user_id != user_id
            or not reply.content.strip()
            or is_session_summary_turn(previous)
            or not event_time - 120 <= previous.created_at <= reply.created_at < before
            or tone_boundary(previous.content)
            or (not pivot and not episode_topics(text) & episode_topics(previous.content))
        ):
            return
        yield previous
        text, before, pivot = previous.content, previous.created_at, False


def build_scene_tone_hint(text: str) -> str | None:
    if re.search(r"考完|(?:考试|面试|答辩)(?:完|结束)|刚提交|投完简历", text):
        return "【本轮场景】事情结束和结果揭晓是两回事，只接对方明说的进展。"
    return None


def apply_turn_hints(messages: list[ChatCompletionMessage], hints: dict[str, str]) -> list[ChatCompletionMessage]:
    """按来源标记临时提示，裁剪后可核对实际采用的策略。"""
    from pallas.product.llm.models import ChatCompletionMessage

    if not messages or messages[-1].role != "user":
        return messages
    seen = set()
    inserted = []
    for source, hint in hints.items():
        text = hint.strip()
        if text and text not in seen:
            inserted.append(ChatCompletionMessage(role="user", content=text, source_token=source))
            seen.add(text)
    return [*messages[:-1], *inserted, messages[-1]]

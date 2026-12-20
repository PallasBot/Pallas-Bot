"""本轮行为 / 措辞分层，以及同句重回辅助。"""

from __future__ import annotations

import re
from itertools import pairwise
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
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
                    return "【本轮场景】这事聊到现在，你自己的感受可以更明显一点。顺着眼前这句，不重述或追问。"
                break
            anchor = distress, body
        elif SERIOUS_TURN_RE.search(body) or build_scene_tone_hint(body):
            break
    if anchor:
        return "【本轮场景】接着你刚才那股劲儿，顺着对方现在想做的事聊。情绪留在语气里，别再安慰、追问或安排活动。"
    return None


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


def build_turn_behavior_block(*parts: str) -> str:
    """行为层：何时/怎么接，不管具体口癖措辞。"""
    lines = [str(part or "").strip() for part in parts if str(part or "").strip()]
    if not lines:
        return ""
    body = "\n".join(lines)
    return f"【本轮行为（只管怎么接，不管具体措辞）】\n{body}"


def build_turn_wording_user_hints(*parts: str) -> list[str]:
    """措辞相关提示：作为临时 user 消息插入，不写进静态人设。"""
    out: list[str] = []
    for part in parts:
        text = str(part or "").strip()
        if text:
            out.append(text)
    return out


def merge_style_hints_before_last_user(
    messages: list[Any],
    hints: list[str],
    *,
    message_cls: type | None = None,
) -> list[Any]:
    """把措辞提示插在最后一条 user 消息之前。"""
    cleaned = [str(item or "").strip() for item in hints if str(item or "").strip()]
    if not cleaned or not messages:
        return messages
    cls = message_cls
    if cls is None:
        from pallas.product.llm.models import ChatCompletionMessage

        cls = ChatCompletionMessage
    last = messages[-1]
    if str(getattr(last, "role", "") or "").strip() != "user":
        return list(messages) + [cls(role="user", content=item) for item in cleaned]
    return [
        *messages[:-1],
        *[cls(role="user", content=item) for item in cleaned],
        last,
    ]

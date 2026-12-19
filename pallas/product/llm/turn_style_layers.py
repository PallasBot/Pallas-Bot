"""本轮行为 / 措辞分层，以及同句重回辅助。"""

from __future__ import annotations

import re
from itertools import pairwise
from typing import TYPE_CHECKING, Any

from pallas.product.persona.occasion import OccasionTag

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


_SCENE_TONE_HINTS: dict[str, str] = {
    OccasionTag.GREETING.value: "这轮是日常问候，保持温柔平和，不要太跳脱。",
    OccasionTag.WARM_REPLY.value: "对方在示好/夸奖，认真接住这份好意，语气真诚一点。",
    OccasionTag.AGREEMENT.value: "对方在附和，自然顺着应一声就好，别反驳也别调侃。",
}


def build_scene_tone_hint(text: str, *, stance: str) -> str | None:
    """对温和场景生成一轮软语气提示；尖锐/中性闲聊返回 None。"""
    from pallas.product.persona.occasion import infer_expression_occasion

    if re.search(r"考完|面试完|答辩完|刚提交|投完简历", text):
        return "【本轮场景】区分事情结束和结果揭晓。没说结果时只聊过程或感受，别道贺、预设通过或拿证。"
    occasion = str(infer_expression_occasion(text, stance) or "").strip()
    hint = _SCENE_TONE_HINTS.get(occasion)
    if not hint:
        return None
    return f"【本轮场景】{hint}"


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

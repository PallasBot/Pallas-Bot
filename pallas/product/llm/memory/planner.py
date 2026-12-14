"""记忆通道选择的轻量启发式规划器。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

from pallas.product.llm.memory.retrieve import strip_memory_template_noise
from pallas.product.llm.session_models import is_session_summary_turn

if TYPE_CHECKING:
    from collections.abc import Sequence

    from pallas.product.llm.session_models import LlmChatTurn

_SHORT_SOCIAL_TURNS = frozenset({
    "在吗",
    "在不在",
    "人呢",
    "哈",
    "哈哈",
    "哈哈哈",
    "嗯",
    "哦",
    "噢",
    "好的",
    "好吧",
    "谢谢",
    "早",
    "晚安",
    "ok",
})


class MemoryPlan(BaseModel):
    need_session: bool = True
    need_persistent: bool = False
    need_mid_term: bool = False
    need_episodes: bool = False
    need_person: bool = False
    need_relationship: bool = False
    need_graph: bool = False
    reasons: list[str] = Field(default_factory=list)


def is_short_social_memory_turn(query_text: str) -> bool:
    normalized = (query_text or "").casefold().strip().rstrip("。！？!?，,、")
    return normalized in _SHORT_SOCIAL_TURNS


_TOPIC_FOLLOWUPS = {"然后呢", "后来呢", "接着呢", "之后呢", "那呢", "还有呢", "继续"}


def reference_topic(text: str) -> str:
    topic = strip_memory_template_noise(text).rstrip("。！？!?，,、").strip()
    if is_short_social_memory_turn(topic) or topic in _TOPIC_FOLLOWUPS:
        return ""
    if topic.startswith(("他呢", "她呢", "他的", "她的", "他们", "她们")):
        return ""
    return topic


def group_reference_query(
    query_text: str,
    *,
    quoted_topic: str | None,
    recent_turns: Sequence[LlmChatTurn] | None,
    user_id: int,
    event_time: int | None,
) -> str:
    """只为无实义的短追问承接话题。空引用表示有引用但无法确认，不回退到历史。"""
    text = query_text.strip().rstrip("。！？!?，,、").strip()
    if text not in _TOPIC_FOLLOWUPS:
        return reference_topic(text)
    if quoted_topic is not None:
        return reference_topic(quoted_topic)
    if type(event_time) is not int or event_time <= 0:
        return ""
    for turn in reversed(recent_turns or ()):
        if turn.role != "user":
            continue
        if turn.user_id != user_id or is_session_summary_turn(turn) or not 0 < event_time - turn.created_at <= 600:
            return ""
        topic = turn.content.strip()
        return reference_topic(topic) if len(topic) <= 120 else ""
    return ""


def plan_memory_retrieval(
    query_text: str,
    *,
    has_mention: bool = False,
    has_relationship_cues: bool = False,
) -> MemoryPlan:
    text = (query_text or "").casefold()
    reasons: list[str] = []
    past = ("记得", "以前", "上次", "曾经", "之前", "过去")
    social = ("谁", "关系", "朋友", "认识", "熟", "他", "她", "这个人")
    group = ("群", "群里", "大家", "梗", "玩笑", "频道")
    if any(word in text for word in past):
        reasons.append("查询包含历史回忆线索")
    if any(word in text for word in group):
        reasons.append("查询包含群体或共同话题线索")
    if has_mention or any(word in text for word in social):
        reasons.append("查询包含人物线索")
    if has_relationship_cues or "关系" in text:
        reasons.append("查询包含关系线索")
    need_persistent = not is_short_social_memory_turn(query_text)
    if not need_persistent:
        reasons.append("短社交轮次无需持久记忆")
    return MemoryPlan(
        need_persistent=need_persistent,
        need_mid_term=bool(reasons),
        need_episodes=any(word in text for word in past + group),
        need_person=has_mention or any(word in text for word in social),
        need_relationship=has_relationship_cues or "关系" in text,
        need_graph=has_mention or has_relationship_cues or any(word in text for word in group),
        reasons=reasons,
    )

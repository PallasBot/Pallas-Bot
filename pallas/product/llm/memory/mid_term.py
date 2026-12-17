"""中期会话摘要（聊天回想）浏览与轻量召回：从会话消息中提取 compact 摘要块。

召回为关键词级（复用 memory_relevance_score），无 embedding 依赖；
embedding 向量召回作为后续增强。
"""

from __future__ import annotations

import operator
from typing import Any

from pallas.product.llm.session_models import (
    SESSION_SUMMARY_MARK,
    SESSION_SUMMARY_PREFIX,
    is_session_summary_turn,
    normalize_group_scope,
)
from pallas.product.llm.session_store import list_llm_history_sessions, list_user_llm_messages

# 兼容旧调用方的无换行标记别名；真正的识别以完整前缀与 user 角色为准。
MID_TERM_PREFIX = SESSION_SUMMARY_MARK
MID_TERM_RECALL_MIN_SCORE = 8
MID_TERM_RECALL_MAX = 3


async def list_mid_term_summaries(
    *,
    bot_id: int,
    group_id: int | None = None,
    user_id: int | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    max_items = max(1, min(int(limit), 200))
    sessions = await list_llm_history_sessions(
        bot_id=int(bot_id),
        group_id=normalize_group_scope(group_id) if group_id is not None else None,
        user_id=int(user_id) if user_id is not None else None,
        limit=max_items,
    )
    out: list[dict[str, Any]] = []
    for session in sessions:
        sid_bot = int(getattr(session, "bot_id", 0) if not isinstance(session, dict) else session.get("bot_id") or 0)
        sid_group = int(
            getattr(session, "group_id", 0) if not isinstance(session, dict) else session.get("group_id") or 0
        )
        sid_user = int(getattr(session, "user_id", 0) if not isinstance(session, dict) else session.get("user_id") or 0)
        turns = await list_user_llm_messages(sid_bot, sid_group, sid_user, limit=80)
        for turn in turns:
            if not is_session_summary_turn(turn):
                continue
            raw = str(turn.content or "")
            content = raw.strip()
            body = raw[len(SESSION_SUMMARY_PREFIX) :].strip()
            out.append({
                "bot_id": sid_bot,
                "group_id": sid_group,
                "user_id": sid_user,
                "created_at": int(turn.created_at or 0),
                "message_id": str(getattr(turn, "message_id", "") or ""),
                "summary": body or content,
                "raw": content,
            })
            if len(out) >= max_items:
                return out
    return out


async def delete_mid_term_summary(*, bot_id: int, group_id: int | None, user_id: int, message_id: str) -> bool:
    from pallas.product.llm.session_store import delete_mid_term_summary_message

    return await delete_mid_term_summary_message(bot_id, group_id, user_id, message_id)


async def recall_related_mid_term_summaries(
    *,
    bot_id: int,
    group_id: int | None,
    user_id: int,
    query_text: str,
    limit: int = MID_TERM_RECALL_MAX,
    min_score: int = MID_TERM_RECALL_MIN_SCORE,
) -> list[dict[str, Any]]:
    """按当前话题关键词召回历史会话摘要（限当前 bot + 群），超阈值返回 top N。

    复用 memory_relevance_score 的关键词打分，不依赖 embedding。
    """
    from pallas.product.llm.memory.retrieve import memory_relevance_score

    query = (query_text or "").strip()
    if not query:
        return []
    max_items = max(1, min(int(limit), MID_TERM_RECALL_MAX))
    threshold = max(1, int(min_score))
    summaries = await list_mid_term_summaries(
        bot_id=int(bot_id),
        group_id=normalize_group_scope(group_id) if group_id is not None else None,
        user_id=int(user_id),
        limit=60,
    )
    scored: list[tuple[int, dict[str, Any]]] = []
    for item in summaries:
        body = str(item.get("summary") or "")
        if not body:
            continue
        score = memory_relevance_score(query, keywords=body, content=body)
        if score < threshold:
            continue
        scored.append((score, item))
    scored.sort(key=operator.itemgetter(0), reverse=True)
    return [item for _, item in scored[:max_items]]

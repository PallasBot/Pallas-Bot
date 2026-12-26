"""关系备注静默沉淀入口（教导除外）。"""

from __future__ import annotations

import asyncio
import re

from nonebot import logger

from pallas.product.llm.config import LlmConfig, get_llm_config
from pallas.product.llm.daily_budget import reserve_today
from pallas.product.llm.memory.affinity_scorer import score_affinity_with_llm
from pallas.product.llm.memory.rate_limit import WriteCooldown
from pallas.product.llm.memory.relationship import relationship_auto_fact_is_admissible
from pallas.product.llm.memory.relationship_auto import (
    extract_relationship_affinity_delta,
    extract_relationship_attitude_delta,
    parse_relationship_observe,
)
from pallas.product.llm.memory.relationship_store import upsert_relationship_profile

_HARD_SPEAK_TRIGGERS = frozenset({"to_me", "mention", "followup", "alias"})
_AMBIENT_TRIGGERS = frozenset({"ambient"})
_affinity_llm_last_scored = WriteCooldown()
_AFFINITY_HINT = re.compile(
    r"(?:你|您|牛牛)(?:可真|真|也太|太|好(?:暖|贴心|温柔|烦|凶)|怎么这么|怎么又|让我|对我|总是|一直)"
    r"|喜欢|讨厌|佩服|感谢|谢谢|多亏|幸亏|心疼|失望|嫌弃|想你|抱抱|陪我|懂我|在乎|信任|对不起|抱歉"
    r"|我是|我叫|叫我|称呼我|我更希望|我偏好|我不爱|以后别|不要再"
)


def reserve_affinity_score(key: tuple[int, int, int], text: str, cfg: LlmConfig) -> bool:
    from pallas.product.llm.provider_client.client import task_quota_paused

    if not (_AFFINITY_HINT.search(text) or ("我" in text and relationship_auto_fact_is_admissible(text))):
        return False
    if not _affinity_llm_last_scored.ok(key, cfg.llm_relationship_affinity_llm_cooldown_s):
        return False
    if task_quota_paused("llm.relationship.affinity", cfg):
        return False
    if not reserve_today("llm_affinity", limit=cfg.llm_relationship_affinity_llm_daily_limit):
        return False
    _affinity_llm_last_scored.mark(key)
    return True


async def maybe_persist_relationship_from_utterance(
    bot_id: int,
    group_id: int | None,
    user_id: int,
    plain_text: str,
    *,
    speak_trigger: str = "",
    cfg: LlmConfig | None = None,
) -> bool:
    """硬触发路径静默写关系事实/态度；ambient 仅在开启时做规则好感度观察，不建事实、不跑 LLM。"""
    if not user_id:
        return False
    c = cfg or get_llm_config()
    if not c.llm_relationship_notes_enabled:
        return False
    trigger = str(speak_trigger or "").strip()
    is_hard = trigger in _HARD_SPEAK_TRIGGERS
    is_ambient = trigger in _AMBIENT_TRIGGERS
    if not is_hard and not (is_ambient and c.llm_relationship_affinity_ambient_enabled):
        return False

    fact: str | None = None
    source = "auto"
    if is_hard and c.llm_relationship_observe_enabled:
        fact = parse_relationship_observe(plain_text)
        if fact:
            source = "observe"

    warmth_add = 0.0
    assertiveness_add = 0.0
    if is_hard and c.llm_relationship_auto_persist_enabled:
        warmth_add, assertiveness_add = extract_relationship_attitude_delta(plain_text)

    affinity_add = 0.0
    affinity_source = "rules"
    if c.llm_relationship_affinity_enabled:
        affinity_add = extract_relationship_affinity_delta(plain_text)
        key = (bot_id, group_id or 0, user_id)
        if is_hard and not fact and affinity_add == 0.0 and reserve_affinity_score(key, plain_text, c):
            scored = await score_affinity_with_llm(plain_text, cfg=c)
            if scored is not None:
                affinity_add = float(scored["affinity_delta"])
                affinity_source = "llm"
                note = scored["stable_note"]
                if note and scored["confidence"] >= 0.5 and relationship_auto_fact_is_admissible(note):
                    fact = note
                    source = "observe"

    if not fact and warmth_add == 0.0 and assertiveness_add == 0.0 and affinity_add == 0.0:
        return False
    try:
        ok = await upsert_relationship_profile(
            bot_id,
            group_id,
            user_id,
            content=fact,
            source=source,
            warmth_delta_add=warmth_add,
            assertiveness_delta_add=assertiveness_add,
            affinity_delta_add=affinity_add,
            merge_content=True,
            cfg=c,
        )
    except Exception:
        logger.debug("relationship silent persist skipped")
        return False
    if ok:
        fact_preview = (fact or "")[:48]
        logger.info(
            "Relationship persistence succeeded for source [{}], trigger [{}], bot [{}], group [{}], user [{}], "
            "fact [{!r}], warmth add [{}], assertiveness add [{}], affinity add [{}] (source [{}])",
            source,
            trigger,
            bot_id,
            group_id,
            user_id,
            fact_preview,
            warmth_add,
            assertiveness_add,
            affinity_add,
            affinity_source,
        )
    return ok


def schedule_persist_relationship_from_utterance(
    bot_id: int,
    group_id: int | None,
    user_id: int,
    plain_text: str,
    *,
    speak_trigger: str = "",
    cfg: LlmConfig | None = None,
) -> None:
    """后台化静默沉淀，避免好感度 LLM 兜底定分阻塞主回复链路。"""
    c = cfg or get_llm_config()
    if not user_id or not c.llm_relationship_notes_enabled:
        return
    try:
        asyncio.get_running_loop().create_task(
            maybe_persist_relationship_from_utterance(
                int(bot_id),
                group_id,
                int(user_id),
                plain_text,
                speak_trigger=speak_trigger,
                cfg=c,
            ),
            name=f"relationship_persist:{int(bot_id)}:{int(group_id or 0)}:{int(user_id)}",
        )
    except RuntimeError:
        return


def clear_affinity_state_for_tests() -> None:
    _affinity_llm_last_scored.clear()

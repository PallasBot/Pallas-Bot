"""自动从单用户近期消息提炼稳定的个人兴趣与偏好，写入 person_facts。

称呼、沟通要求归关系备注，说话风格与表情习惯分别由既有系统维护。
这里只记录稳定的兴趣、作品、饮食、经历和雷点。
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from nonebot import logger

from pallas.product.llm.config import LlmConfig, get_llm_config
from pallas.product.llm.inference_params import task_token_budget
from pallas.product.llm.kernel.memory_governance import can_read_persistent_memory
from pallas.product.llm.memory import observation
from pallas.product.llm.memory.person_facts import list_person_facts
from pallas.product.llm.memory.rate_limit import DailyBudget, WriteCooldown, memory_llm_sem
from pallas.product.llm.provider_client import complete_chat_message
from pallas.product.llm.session_store import list_user_llm_messages

_last_write_at = WriteCooldown()
_in_flight: set[tuple[int, int, int]] = set()
_daily_budget = DailyBudget()

_USER_TURNS_LIMIT = 8
_MAX_FACT_LEN = 64

_SYSTEM_PROMPT = """你是群聊人格观察助手。根据「某个群友」最近的发言，归纳 ta 明显、稳定、可复用的个人特点或偏好。

只记录满足全部条件的：
- 兴趣爱好、喜欢的作品/角色/食物、稳定生活经历、长期计划或雷点。
- 明显且多次体现，不是一次性事件、临时情绪或某句玩笑；不确定的、推测的不要记。
- 不要记录称呼、昵称、自称、说话风格、语气、口癖、句式、粗口、表情符号或发图习惯；
  不要把对机器人的互动要求、群黑话、表情使用统计和签到数字当作个人偏好。

每条输出一句流畅的中文陈述（≤50字），不用敬称，不要出现「tag/标签」等字样。
明确的雷点统一写成「雷点：…」；值得之后自然追问的事项写成「待跟进：…（YYYY-MM-DD 提起）」。
格式：
{"facts": [{"content":"喜欢某游戏","evidence":[1,3]}]}
evidence 只列直接支持这条观察的发言编号。

没有任何值得记的个人特点时，只输出空数组 {"facts": []}。不要解释，不要 Markdown，只输出 JSON。"""


_STYLE_RE = re.compile(
    r"称呼|自称|昵称|外号|被称|被称为|被叫作|叫作|名字|语气|口吻|句式|粗口|脏话|口癖|口头禅|"
    r"拟声|颜文字|叠词|省略号|感叹号|标点|反问|短句|长句|用词|措辞|说话|发言|回复方式|"
    r"表达方式|表达情绪|打字|表情符号|emoji|艾特|@"
)
_MEDIA_HABIT_RE = re.compile(r"表情包|配图|发图|图片|截图|贴图|自拍")
_BOT_INTERACTION_RE = re.compile(
    r"(?:牛牛|机器人|bot).{0,4}(?:交互|互动|语气|说话|回复)|(?:逗|调戏|欺负|撩).{0,4}(?:牛牛|机器人|bot)"
)
_PERSON_FACT_NOISE_RE = re.compile(r"https?://|\[CQ:|\n|可能|似乎|大概")


def person_fact_is_admissible(content: str) -> bool:
    text = (content or "").strip()
    if len(text) < 2 or len(text) > _MAX_FACT_LEN or _PERSON_FACT_NOISE_RE.search(text):
        return False
    if text.startswith(("雷点：", "禁忌：", "待跟进：")):
        return True
    if text.startswith("群友"):
        return False
    if _STYLE_RE.search(text) or _MEDIA_HABIT_RE.search(text) or _BOT_INTERACTION_RE.search(text):
        return False
    return not re.search(r"累计.{0,8}\d+|签到\d+|重复.{0,4}(?:词|句|发)", text)


def _user_turns(turns: list[Any]) -> str:
    return observation.numbered(observation.clean(turns)[:_USER_TURNS_LIMIT])


def _cooldown_ok(bot_id: int, group_id: int, user_id: int, *, cooldown_sec: int) -> bool:
    return _last_write_at.ok((int(bot_id), int(group_id), int(user_id)), cooldown_sec)


def _mark_written(bot_id: int, group_id: int, user_id: int) -> None:
    _last_write_at.mark((int(bot_id), int(group_id), int(user_id)))


def _daily_budget_ok(*, cfg: LlmConfig) -> bool:
    return _daily_budget.ok(int(cfg.llm_memory_auto_person_facts_daily_budget))


def _bump_daily_budget(*, cfg: LlmConfig) -> None:
    _daily_budget.bump(int(cfg.llm_memory_auto_person_facts_daily_budget))


def _parse_facts(raw: str, *, evidence: dict | None = None, turns=()) -> list[str]:
    text = str(raw or "").strip()
    if not text:
        return []
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text).strip()
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return []
    items = payload if isinstance(payload, list) else ([payload] if isinstance(payload, dict) else [])
    out: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        candidates = item.get("facts") if isinstance(item.get("facts"), list) else []
        for fact in candidates:
            value = fact.get("content") if isinstance(fact, dict) else fact
            if not isinstance(value, str):
                continue
            content = value.strip().rstrip("。").strip()[:_MAX_FACT_LEN]
            if evidence is not None:
                refs = observation.citations(turns, fact.get("evidence")) if isinstance(fact, dict) else []
                if not refs:
                    continue
                evidence[content] = refs
            if content:
                out.append(content)
    return out


def _existing_contents(*, bot_id: int, group_id: int, user_id: int) -> set[str]:
    return {
        fact.content.casefold()
        for fact in list_person_facts(bot_id=bot_id, group_id=group_id, user_id=user_id, limit=200)
        if fact.status == "active"
    }


async def maybe_auto_save_person_facts(
    *,
    bot_id: int,
    group_id: int | None,
    user_id: int | None,
    cfg: LlmConfig | None = None,
) -> int:
    """从用户近期消息异步提炼稳定偏好写入 person_facts，失败不影响聊天。"""
    c = cfg or get_llm_config()
    if not c.llm_memory_auto_person_facts_enabled:
        return 0
    if group_id is None or not user_id or not can_read_persistent_memory(c):
        return 0
    from pallas.product.llm.availability import llm_plugin_disabled_for_scope

    if await llm_plugin_disabled_for_scope(bot_id, group_id):
        return 0
    bid, gid, uid = int(bot_id), int(group_id), int(user_id)
    if not _cooldown_ok(bid, gid, uid, cooldown_sec=c.llm_memory_auto_person_facts_cooldown_sec):
        return 0
    from pallas.product.llm.provider_client.client import task_quota_paused

    if not _daily_budget_ok(cfg=c) or task_quota_paused("memory_person_facts", c):
        return 0
    key = (bid, gid, uid)
    if key in _in_flight:
        return 0
    _in_flight.add(key)
    try:
        try:
            turns = await list_user_llm_messages(bid, gid, uid, limit=_USER_TURNS_LIMIT, cfg=c)
        except Exception as exc:
            logger.warning("Auto person facts history read failed for bot [{}] and group [{}]: [{}]", bid, gid, exc)
            return 0
        turns = observation.clean([t for t in turns if t.user_id == uid])[:_USER_TURNS_LIMIT]
        transcript = _user_turns(turns)
        if not transcript:
            return 0
        try:
            async with memory_llm_sem():
                message = await complete_chat_message(
                    [{"role": "system", "content": _SYSTEM_PROMPT}, {"role": "user", "content": transcript}],
                    model="",
                    options={
                        "temperature": 0.3,
                        "max_tokens": task_token_budget("memory_extract"),
                    },
                    task="memory_person_facts",
                    cfg=c,
                    telemetry_context={"group_id": str(int(gid or 0))},
                )
        except Exception as exc:
            logger.warning("Auto person facts extract failed for bot [{}] and group [{}]: [{}]", bid, gid, exc)
            return 0
        finally:
            # 请求已发出即计入预算，避免失败后同一用户反复重试
            _bump_daily_budget(cfg=c)
        _mark_written(bid, gid, uid)
        evidence_by_fact = {}
        raw = str(message.get("content") or "") if isinstance(message, dict) else ""
        facts = _parse_facts(raw, evidence=evidence_by_fact, turns=turns)
        from pallas.product.llm.memory.policy import has_transient_signal
        from pallas.product.llm.memory.relationship_profile import relationship_fact_slot
        from pallas.product.message_scrub.vulgar_lexicon import memory_guidance_block_reason

        facts = [
            item
            for item in facts
            if len(item) >= 2
            and not has_transient_signal(item)
            and not memory_guidance_block_reason(item)
            and not relationship_fact_slot(item)
            and person_fact_is_admissible(item)
        ][:5]
        if not facts:
            return 0
        existing = await asyncio.to_thread(_existing_contents, bot_id=bid, group_id=gid, user_id=uid)
        saved = 0
        saved_contents: list[str] = []
        for content in facts:
            if not evidence_by_fact[content] or observation.key(content) in {observation.key(s) for s in existing}:
                continue
            try:
                candidate = await asyncio.to_thread(
                    observation.observe, (bid, gid), uid, content, evidence_by_fact[content], existing=existing
                )
                if (
                    not candidate
                    or candidate["kind"] != "person"
                    or candidate["status"] != "pending"
                    or candidate["count"] < 2
                ):
                    continue
                await observation.review((bid, gid), {**candidate, "action": "confirm"})
                saved += 1
                saved_contents.append(content)
                existing.add(content.casefold())
            except Exception as exc:
                logger.warning("Auto person fact save failed for bot [{}] and group [{}]: [{}]", bid, gid, exc)
        if saved:
            try:
                from pallas.product.llm.memory.graph.extract import schedule_extract_after_episode_write

                schedule_extract_after_episode_write(
                    bot_id=bid,
                    group_id=gid,
                    text="\n".join(saved_contents),
                    cfg=c,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Auto person fact graph extract hook failed for bot [{}] and group [{}]: [{}]", bid, gid, exc
                )
            logger.info("Auto person facts saved {} fact(s) for user [{}] in group [{}]", saved, uid, gid)
        return saved
    finally:
        _in_flight.discard(key)


def schedule_auto_save_person_facts(
    *,
    bot_id: int,
    group_id: int | None,
    user_id: int | None,
    cfg: LlmConfig | None = None,
) -> None:
    c = cfg or get_llm_config()
    if group_id is None or not user_id or not c.llm_memory_auto_person_facts_enabled:
        return
    if not _cooldown_ok(
        int(bot_id),
        int(group_id),
        int(user_id),
        cooldown_sec=c.llm_memory_auto_person_facts_cooldown_sec,
    ) or not _daily_budget_ok(cfg=c):
        return
    try:
        asyncio.get_running_loop().create_task(
            maybe_auto_save_person_facts(bot_id=bot_id, group_id=group_id, user_id=user_id, cfg=c),
            name=f"auto_person_facts:{bot_id}:{group_id}:{user_id}",
        )
    except RuntimeError:
        return


def clear_auto_person_facts_cooldown_for_tests() -> None:
    _last_write_at.clear()
    _in_flight.clear()
    _daily_budget.reset()


def auto_person_facts_status_snapshot() -> dict[str, Any]:
    return {
        "tracked_users": _last_write_at.tracked(),
        "in_flight": len(_in_flight),
        "daily_budget_used": _daily_budget.used(),
    }

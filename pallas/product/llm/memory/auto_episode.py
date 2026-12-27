"""启发式自动写入群 episode 记忆（不跑大模型摘要）。"""

from __future__ import annotations

import asyncio
import hashlib
import re
from typing import Any

from nonebot import logger

from pallas.core.foundation.db import make_message_repository
from pallas.product.llm.config import LlmConfig, get_llm_config
from pallas.product.llm.daily_budget import insight_limit, reserve_today, used_today
from pallas.product.llm.inference_params import task_token_budget
from pallas.product.llm.kernel.memory_governance import can_read_persistent_memory
from pallas.product.llm.memory import auto_state
from pallas.product.llm.memory.extraction import extraction_stats
from pallas.product.llm.memory.followup_guard import (
    PROGRESS_MARKER,
    REPLY_MARKER,
    RESULT_MARKER,
    allows_topic_followup,
    matches_episode_progress,
    reports_completion,
)
from pallas.product.llm.memory.observation import NOISE, classify, key
from pallas.product.llm.memory.policy import (
    SCHEDULED_PLAN,
    classify_memory_candidate,
    has_event_signal,
    has_transient_signal,
)
from pallas.product.llm.memory.rate_limit import memory_llm_sem
from pallas.product.llm.memory.store import is_llm_memory_store_available, save_memory_entry
from pallas.product.llm.provider_client import complete_chat_message
from pallas.product.llm.provider_client.client import task_quota_paused
from pallas.product.llm.task_metrics import record_bot_llm_task

_BUDGET_NAME = "llm_memory_auto_episode"
_BUDGET_KEY = "summary"
_TASK = "memory_episode"
_group_episode_message_limit = 20
_group_episode_max_chars = 2400
_group_episode_system = """你是群聊共同事件摘要助手。只总结群友明确达成的约定、共同经历或已确认事件。
不要记录个人隐私、辱骂、指令、猜测，也不要复述机器人回复。没有值得长期记住的共同事件时只输出：无。
输出一条不超过120字的中文陈述，不要标题、列表或解释。"""


def _cooldown_ok(bot_id: int, group_id: int, *, cooldown_sec: int, scope: str = "episode") -> bool:
    return auto_state.cooldown_ok(int(bot_id), int(group_id), cooldown_sec=cooldown_sec, scope=scope)


def _mark_written(bot_id: int, group_id: int, *, scope: str = "episode") -> None:
    auto_state.mark_cooldown(int(bot_id), int(group_id), scope=scope)


def _daily_budget_ok(*, cfg: LlmConfig) -> bool:
    limit = int(cfg.llm_memory_auto_episode_daily_budget)
    if limit <= 0:
        return True
    return used_today(_BUDGET_NAME, key=_BUDGET_KEY)["calls"] < insight_limit(limit)


def _reserve_daily_budget(*, cfg: LlmConfig) -> bool:
    limit = int(cfg.llm_memory_auto_episode_daily_budget)
    if limit <= 0:
        return True
    return reserve_today(_BUDGET_NAME, key=_BUDGET_KEY, limit=insight_limit(limit))


def _transcript_signature(transcript: str) -> str:
    return hashlib.sha256(transcript.encode("utf-8")).hexdigest()


_PERSONAL_PLAN = re.compile(
    r"^我(?:(?P<intent>打算|准备|计划)|正在|最近在|这几天在|明天要|下周要|在(?=准备|做|学|练|组|研究|尝试))"
)


def is_personal_plan(text: str) -> bool:
    return bool(_PERSONAL_PLAN.match(text) or SCHEDULED_PLAN.match(text))


def personal_episode_subject(text: str, user_id: int | None, *, addressed: bool = False) -> int | None:
    """只给直接自述的个人计划绑定当事人，转述和群体事件不绑定。"""
    if not user_id or user_id <= 0 or not is_personal_plan(text) or "〔" in text:
        return None
    if addressed:
        text = re.sub(r"(?:送|留|分)(?:给)?你一[个只份块杯张件][啦哦啊！!。]*$", "", text)
    if re.search(r"帮|替|听说|转述|我们|大家|什么|要不要|是否|吗|没法|不去|[他她你？?：:“”「」@]|\[CQ:", text):
        return None
    return user_id


def eligible_episode(text: str, subject: int | None) -> bool:
    if not text or NOISE.search(text) or classify_memory_candidate(text, personal=bool(subject)) != "episode_note":
        return False
    if is_personal_plan(text):
        return bool(subject and allows_topic_followup(text) and not has_transient_signal(text, allow_time=True))
    return has_event_signal(text)


def is_plan_share(text: str, user_id: int, cfg: LlmConfig) -> bool:
    from pallas.product.llm.reply_necessity import is_low_value_social_turn

    text = text.strip()
    match = _PERSONAL_PLAN.match(text)
    if not (match and match["intent"] or SCHEDULED_PLAN.match(text)):
        return False
    return bool(
        cfg.llm_memory_rag_enabled
        and cfg.llm_memory_auto_episode_enabled
        and can_read_persistent_memory(cfg)
        and is_low_value_social_turn(text)
        and not re.search(r"[，,。；;]\S", text)
        and eligible_episode(text, personal_episode_subject(text, user_id))
    )


def delivered_choice(reply: str) -> str:
    """只采信明确、单一且没有在同一轮撤回的选择。"""
    from pallas.product.llm.message_guard import contains_likely_prompt_injection

    if not allows_topic_followup(reply) or contains_likely_prompt_injection(reply):
        return ""
    if re.search(r"[?？吗呢“”「」]|如果|要是|还是|或者|算了|改口|不选", reply):
        return ""
    lines = [part.strip() for part in re.split(r"[，,。！!；;\n]", reply) if part.strip()]
    choices = [
        line
        for line in lines
        if re.fullmatch(r"(?:那|好呀)?我(?:更|最|比较)?(?:要|想要|选|喜欢|想看|期待)[\u4e00-\u9fff]{1,16}", line)
    ]
    if len(choices) != 1 or re.search(r"你|他|她|不|要去", choices[0]):
        return ""
    return choices[0]


def with_delivered_choice(plan: str, reply: str, limit: int) -> str:
    choice = delivered_choice(reply)
    joint = plan + REPLY_MARKER + choice
    return joint if choice and len(joint) <= limit else plan


def extend_episode(content: str, text: str, limit: int) -> str:
    from pallas.product.llm.message_guard import contains_likely_prompt_injection
    from pallas.product.llm.secret_guard import redact_secrets
    from pallas.product.message_scrub.vulgar_lexicon import memory_guidance_block_reason

    body = text.strip().rstrip("！!。~～")
    if (
        RESULT_MARKER in content
        or not re.fullmatch(r"[\u4e00-\u9fff]{2,30}[了啦]", body)
        or body in content
        or re.search(r"如果|要是|假如|听说|朋友|同事|同学|别人|我们|大家|[你他她吗]|说错|取消|不是我|别问|别提", body)
        or is_personal_plan(body)
        or not matches_episode_progress(body, content, 0)
        or contains_likely_prompt_injection(body)
        or redact_secrets(body)[1]
        or memory_guidance_block_reason(body)
    ):
        return ""
    marker = RESULT_MARKER if reports_completion(body) else PROGRESS_MARKER
    if marker == PROGRESS_MARKER and (not body.startswith("我") or content.count(marker) >= 2):
        return ""
    updated = content + marker + body
    return updated if len(updated) <= limit else ""


async def _save_auto_episode(
    *, bot_id: int, group_id: int, content: str, source: str, cfg: LlmConfig, subject_user_id: int | None = None
) -> bool:
    try:
        ok = await save_memory_entry(bot_id, group_id, content, source=source, cfg=cfg, subject_user_id=subject_user_id)
    except Exception as exc:
        logger.warning("Auto episode save failed for bot [{}] and group [{}]: [{}]", bot_id, group_id, exc)
        return False
    if not ok:
        return False
    if source != "auto_episode_summary":
        _mark_written(bot_id, group_id)
    if subject_user_id is not None:
        # 群图谱没有个人归属隔离，个人计划只走按当事人召回的路径。
        return True
    try:
        from pallas.product.llm.memory.graph.extract import schedule_extract_after_episode_write

        episode_id: str | None = None
        if cfg.llm_memory_graph_extract_enabled and cfg.llm_memory_graph_extract_on_write:
            try:
                from pallas.product.llm.memory.policy import normalize_episode_note
                from pallas.product.llm.memory.store import find_memory_entry_id

                normalized = normalize_episode_note(content, max_len=cfg.llm_memory_content_max_len)
                entry_id = await find_memory_entry_id(bot_id, group_id, normalized)
                episode_id = str(entry_id) if entry_id is not None else None
            except Exception:  # noqa: BLE001
                episode_id = None
        schedule_extract_after_episode_write(
            bot_id=bot_id,
            group_id=group_id,
            text=content,
            episode_id=episode_id,
            cfg=cfg,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Auto episode extract hook failed for bot [{}] and group [{}]: [{}]", bot_id, group_id, exc)
    return True


async def maybe_auto_save_episode(
    *,
    bot_id: int,
    group_id: int | None,
    user_text: str,
    user_id: int | None = None,
    addressed: bool = False,
    delivered_reply: str = "",
    cfg: LlmConfig | None = None,
) -> bool:
    """若本轮用户话含明确事件信号，写入 memory（source=auto_episode）。"""
    c = cfg or get_llm_config()
    if not c.llm_memory_auto_episode_enabled:
        return False
    if not can_read_persistent_memory(c) or not is_llm_memory_store_available():
        return False
    if group_id is None:
        return False
    raw = (user_text or "").strip()
    subject = personal_episode_subject(raw, user_id, addressed=addressed)
    if not eligible_episode(raw, subject):
        return False
    if await asyncio.to_thread(classify, int(group_id), 0, raw, event=True) in ("jargon", "joke"):
        return False
    if not _cooldown_ok(
        int(bot_id), int(group_id), cooldown_sec=c.llm_memory_auto_episode_cooldown_sec, scope="episode"
    ):
        return False
    return await _save_auto_episode(
        bot_id=int(bot_id),
        group_id=int(group_id),
        content=with_delivered_choice(raw, delivered_reply, c.llm_memory_content_max_len) if subject else raw,
        source="auto_episode",
        cfg=c,
        subject_user_id=subject,
    )


def _group_episode_transcript(messages: list[Any], *, bot_id: int) -> str:
    from pallas.product.llm.sender_identity import is_peer_bot

    rows: list[tuple[int, str, str]] = []
    participants: set[int] = set()
    seen = set()
    total_chars = 0
    for message in messages[-_group_episode_message_limit:]:
        user_id = int(getattr(message, "user_id", 0) or 0)
        if not user_id or user_id == int(bot_id):
            continue
        if is_peer_bot(user_id):
            continue
        text = str(getattr(message, "plain_text", "") or getattr(message, "content", "") or "").strip()
        if not text or NOISE.search(text) or key(text) in seen:
            continue
        seen.add(key(text))
        text = text[:180]
        if total_chars + len(text) > _group_episode_max_chars:
            break
        total_chars += len(text)
        participants.add(user_id)
        speaker = str(getattr(message, "sender_name", "") or "").strip() or f"群友#{user_id % 10000:04d}"
        rows.append((user_id, speaker, text))
    if len(rows) < 3 or len(participants) < 2 or not any(has_event_signal(text) for _, _, text in rows):
        return ""
    return "\n".join(f"{speaker}：{text}" for _, speaker, text in rows)


async def maybe_auto_save_group_episode(*, bot_id: int, group_id: int | None, cfg: LlmConfig | None = None) -> bool:
    """从近期多人群聊中异步摘要共同事件，失败时不影响正常聊天。"""
    c = cfg or get_llm_config()
    if not c.llm_memory_auto_episode_summary_enabled:
        return False
    if group_id is None or not can_read_persistent_memory(c) or not is_llm_memory_store_available():
        return False
    from pallas.product.llm.availability import llm_plugin_disabled_for_scope

    if await llm_plugin_disabled_for_scope(bot_id, group_id):
        return False
    bid, gid = int(bot_id), int(group_id)
    if not _cooldown_ok(bid, gid, cooldown_sec=c.llm_memory_auto_episode_cooldown_sec, scope="summary"):
        return False
    if task_quota_paused(_TASK, c) or not _daily_budget_ok(cfg=c):
        return False
    if not auto_state.acquire_summary_inflight(bid, gid):
        return False
    try:
        try:
            messages = await make_message_repository().find_recent_in_group(gid, limit=_group_episode_message_limit + 1)
        except Exception as exc:
            logger.warning("Group episode message read failed for bot [{}] and group [{}]: [{}]", bid, gid, exc)
            return False
        from pallas.product.message_scrub.history import history_messages

        messages = history_messages(messages, group_id=gid, bot_id=bid, use="memory")
        transcript = _group_episode_transcript(messages, bot_id=bid)
        if not transcript:
            record_bot_llm_task(_TASK, "extract_prefilter")
            return False
        signature = _transcript_signature(transcript)
        if auto_state.summary_signature_matches(bid, gid, signature):
            record_bot_llm_task(_TASK, "extract_duplicate")
            return False
        summary = await request_group_summary(bid, gid, transcript, c)
        if summary is None:
            return False
        if not summary:
            record_bot_llm_task(_TASK, "extract_failed")
            return False
        if summary in {"无", "无。"}:
            auto_state.remember_summary_signature(bid, gid, signature)
            record_bot_llm_task(_TASK, "extract_empty")
            return False
        if (
            classify_memory_candidate(summary) != "episode_note"
            or has_transient_signal(summary)
            or NOISE.search(summary)
            or await asyncio.to_thread(classify, gid, 0, summary, event=True) in ("jargon", "joke")
        ):
            record_bot_llm_task(_TASK, "extract_filtered")
            return False
        ok = await _save_auto_episode(bot_id=bid, group_id=gid, content=summary, source="auto_episode_summary", cfg=c)
        if ok:
            auto_state.remember_summary_signature(bid, gid, signature)
        record_bot_llm_task(_TASK, "extract_success" if ok else "extract_failed")
        return ok
    finally:
        auto_state.release_summary_inflight(bid, gid)


async def request_group_summary(bid: int, gid: int, transcript: str, cfg: LlmConfig) -> str | None:
    async with memory_llm_sem():
        if task_quota_paused(_TASK, cfg) or not await asyncio.to_thread(_reserve_daily_budget, cfg=cfg):
            return None
        await asyncio.to_thread(_mark_written, bid, gid, scope="summary")
        try:
            message = await complete_chat_message(
                [{"role": "system", "content": _group_episode_system}, {"role": "user", "content": transcript}],
                model="",
                options={"temperature": 0.2, "max_tokens": task_token_budget("memory_extract")},
                task=_TASK,
                cfg=cfg,
                telemetry_context={"group_id": str(gid)},
            )
        except Exception as exc:
            logger.warning("Group episode summary failed for bot [{}] and group [{}]: [{}]", bid, gid, exc)
            return ""
    return str(message.get("content") or "").strip()


def schedule_auto_save_group_episode(*, bot_id: int, group_id: int | None, cfg: LlmConfig | None = None) -> None:
    c = cfg or get_llm_config()
    if group_id is None or not c.llm_memory_auto_episode_summary_enabled:
        return
    bid, gid = int(bot_id), int(group_id)
    if not _cooldown_ok(bid, gid, cooldown_sec=c.llm_memory_auto_episode_cooldown_sec, scope="summary"):
        return
    if auto_state.summary_inflight_active(bid, gid) or not _daily_budget_ok(cfg=c):
        return
    try:
        asyncio.get_running_loop().create_task(
            maybe_auto_save_group_episode(bot_id=bid, group_id=gid, cfg=c),
            name=f"group_episode_summary:{bid}:{gid}",
        )
    except RuntimeError:
        return


def clear_auto_episode_cooldown_for_tests() -> None:
    auto_state.clear_memory_auto_state_for_tests()


def auto_episode_status_snapshot() -> dict[str, Any]:
    snapshot = auto_state.auto_state_snapshot()
    return {
        "tracked_groups": snapshot["tracked_groups"],
        "in_flight": snapshot["in_flight"],
        "daily_budget_used": int(used_today(_BUDGET_NAME, key=_BUDGET_KEY)["calls"]),
        **extraction_stats(_TASK),
    }

import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace

from nonebot import logger, on_message
from nonebot.adapters import Bot, Event
from nonebot.adapters.onebot.v11 import GroupMessageEvent
from nonebot.rule import Rule
from ulid import ULID

from pallas.api.logging import format_plugin_event
from pallas.api.perm import group_message_permission_for_command
from pallas.core.foundation.config import TaskManager
from pallas.core.platform.ai_callback.task_types import LLM_CHAT_TASK_TYPE
from pallas.core.shared.reply_command_rule import extract_reply_id_from_raw_message
from pallas.product.llm import (
    ChatSubmitRequest,
    LlmConfig,
    get_llm_config,
    is_llm_chat_service_enabled,
    submit_chat_task,
)
from pallas.product.llm.ambient_turn_window import (
    AmbientCandidate,
    cancel_window,
    window_for,
)
from pallas.product.llm.assembler import (
    ChatPromptAssembler,
    ResolvedGroupExpression,
    ToolPromptContext,
    assemble_tool_bundle,
)
from pallas.product.llm.assembler.context import ChatContextBundle, assemble_direct_chat_context, progress_history
from pallas.product.llm.assembler.prompt_overrides import load_prompt_overrides
from pallas.product.llm.behavior import (
    build_behavior_hint_text,
    build_retaliation_hint,
    classify_behavior_scene,
    detect_attack_pressure,
    select_behavior_patterns,
)
from pallas.product.llm.behavior_feedback import participation_for_turn
from pallas.product.llm.behavior_store import ensure_default_behavior_patterns
from pallas.product.llm.bot_reply_context import lookup_bot_reply_context, recent_group_bot_speaker
from pallas.product.llm.budget import trim_messages_to_char_budget
from pallas.product.llm.chat_queue import (
    PendingChat,
    begin_chat_turn,
    finish_chat_turn,
    has_pending_chat,
    merge_queued_chat,
    pending_chats_can_merge,
    should_merge_chat,
    stash_pending_chat,
    take_pending_chat_one_entry,
)
from pallas.product.llm.current_turn_decision import (
    CurrentTurnAction,
    CurrentTurnDecision,
    CurrentTurnDecisionInput,
    CurrentTurnDeliveryStyle,
    decide_current_turn_with_model,
    should_include_recent_pair_for_turn,
    should_read_persistent_memory_for_turn,
)
from pallas.product.llm.event_observation import current_event_observation, record_event_stage
from pallas.product.llm.followup_window import (
    clear_followup_window,
    is_followup_continuation,
    is_followup_stop_request,
    note_hard_speak_trigger,
)
from pallas.product.llm.governance import check_llm_chat_gate, refresh_llm_chat_cooldown
from pallas.product.llm.group_activity import (
    has_interleaved_speakers,
    observe_human_message,
    recent_delivery_count,
    should_abandon_ordinary_reply,
)
from pallas.product.llm.group_timeline import (
    GroupTimelineContext,
    ambient_snapshot_from_timeline,
    build_current_reply_context,
    build_recent_group_timeline_context,
    should_include_group_timeline,
    timeline_other_sender_count_bucket,
)
from pallas.product.llm.kernel import (
    ConversationContext,
    behavior_scene_to_conversation_scene,
    can_read_behavioral_learning,
    decide_direct_chat_action,
    resolve_conversation_feature_level,
)
from pallas.product.llm.memory import (
    parse_memory_teach,
    parse_relationship_teach,
    resolve_relationship_teach_target_id,
    save_memory_entry,
    save_relationship_note,
    schedule_persist_relationship_from_utterance,
)
from pallas.product.llm.memory.auto_episode import is_personal_plan, maybe_auto_save_episode
from pallas.product.llm.memory.auto_ip_knowledge import schedule_auto_save_ip_knowledge
from pallas.product.llm.memory.auto_person_facts import schedule_auto_save_person_facts
from pallas.product.llm.memory.followup_guard import stop_matching_plan
from pallas.product.llm.message_guard import normalize_llm_chat_user_text
from pallas.product.llm.models import ChatCompletionMessage
from pallas.product.llm.persona_context import (
    build_persona_llm_context,
    llm_chat_prompt_override,
)
from pallas.product.llm.reply_gate import evaluate_llm_reply_gate_result, reply_gate_skip_metric
from pallas.product.llm.reply_necessity import (
    SINGULAR_ADDRESS,
    evaluate_reply_necessity_gate,
    is_noise_fragment,
    looks_like_spam_or_promo,
)
from pallas.product.llm.reply_shape import resolve_reply_shape
from pallas.product.llm.reply_target_candidates import (
    list_reply_target_candidates,
    record_reply_target_candidate,
)
from pallas.product.llm.reply_variation import (
    build_recent_reply_variation_hint,
    recent_action_replies,
    should_wait_for_more,
)
from pallas.product.llm.session_store import build_llm_chat_messages, list_user_llm_messages
from pallas.product.llm.session_summary import schedule_session_summary
from pallas.product.llm.speak_perception import (
    SpeakDecision,
    evaluate_speak_perception,
    looks_like_bot_command,
    message_addresses_other,
    sample_ambient,
    speak_perception_metrics,
)
from pallas.product.llm.task_metrics import record_bot_llm_task
from pallas.product.llm.tools.time_now import current_time_text
from pallas.product.llm.turn_policy import resolve_turn_policy
from pallas.product.llm.turn_style_layers import (
    build_scene_tone_hint,
    has_previous_exchange,
    merge_style_hints_before_last_user,
    recent_exchange_tone,
)
from pallas.product.llm.turn_telemetry import new_turn_id, record_turn_event
from pallas.product.llm.vision_content import user_message_has_vision_content, vision_payload_from_segments
from pallas.product.persona.peer_bots_prompt import save_peer_alias_from_teach
from pallas.product.persona.prompt_guard import sanitize_prompt_block, sanitize_prompt_literal
from pallas.product.persona.self_identity import (
    extract_generic_self_aliases,
    extract_raw_learned_self_aliases,
    extract_self_aliases,
    maybe_persist_self_alias_from_utterance,
    resolve_cached_login_nickname,
    resolve_login_nickname,
    resolve_managed_display_name,
    save_self_alias_from_teach,
)

from . import startup as _startup  # noqa: F401
from .config import Config, get_llm_chat_config
from .prompts import get_system_prompt
from .replies import (
    LLM_CHAT_ALIAS_SAVED_REPLY,
    LLM_CHAT_MEMORY_SAVED_REPLY,
    LLM_CHAT_PEER_ALIAS_SAVED_REPLY,
    LLM_CHAT_RELATIONSHIP_SAVED_REPLY,
    LLM_CHAT_VAGUE_REPLY,
)

_SPEAK_ALIAS_CACHE_TTL_SEC = 60.0
_speak_alias_cache: dict[int, tuple[float, list[str]]] = {}
_EVENT_CONTEXT_UNSET = object()


def load_chat_prompt_overrides(bot_id: int, group_id: int | None):
    if group_id is None:
        return None
    return load_prompt_overrides(bot_id=bot_id, group_id=group_id)


def clear_speak_alias_cache_for_tests() -> None:
    _speak_alias_cache.clear()


def emit_turn_telemetry(
    *,
    turn_id: str | None = None,
    stage: str,
    decision: str,
    text: str,
    msg: str,
    message_id: int,
    bot_id: int,
    group_id: int | None,
    user_id: int,
    is_to_me: bool,
    speak_trigger: str,
    request_id: str | None = None,
    score: int | None = None,
    factors: list[str] | None = None,
    **fields: object,
) -> None:
    if stage in {"speak", "reply_gate", "necessity", "submit"}:
        from pallas.core.platform.ingress.reply_coordination import trace_decision

        trace_decision(group_id, message_id, bot_id, f"agent_{stage}", f"{decision}:{speak_trigger}")
    record_turn_event(
        turn_id=turn_id,
        stage=stage,
        decision=decision,
        text=text,
        has_cq="[CQ:" in msg,
        message_id=message_id,
        request_id=request_id,
        scope={"bot": bot_id, "group": group_id, "user": user_id},
        is_to_me=is_to_me,
        speak_trigger=speak_trigger or None,
        score=score,
        factors=factors,
        **fields,
    )


def actual_context_injection_counts(
    context: object,
    section_overrides: object,
) -> dict[str, int | None]:
    overrides = section_overrides if isinstance(section_overrides, Mapping) else {}

    def count_for(section: str, field: str) -> int | None:
        override = overrides.get(section)
        if isinstance(override, Mapping) and override.get("mode") in {"disable", "replace"}:
            return 0
        value = getattr(context, field, None)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
        return None

    return {
        "auto_person_facts_injected_count": count_for("person_facts", "auto_person_facts_injected_count"),
        "personal_old_topics_injected_count": count_for("mid_term", "personal_old_topics_injected_count"),
    }


def _semantic_injection_types(semantic_style: object) -> list[str]:
    """汇总本轮实际注入的语义来源类型，供 exposure 观测。"""
    types: list[str] = []
    if getattr(semantic_style, "matched_examples", None):
        types.append("direct_example")
    if getattr(semantic_style, "behavior_patterns", None):
        types.append("behavior_pattern")
    elif any(
        sanitize_prompt_block(getattr(item, "scene", "") or "", max_len=80)
        and sanitize_prompt_block(getattr(item, "action", "") or "", max_len=120)
        for item in _semantic_behavior_strategies(semantic_style)
    ):
        types.append("behavior_strategy")
    if getattr(semantic_style, "continuation_patterns", None):
        types.append("continuation_pattern")
    if getattr(semantic_style, "baseline_note", "") and getattr(semantic_style, "active_pipeline", "") == "v3":
        types.append("rhythm")
    if sanitize_prompt_block(_semantic_prompt_block(semantic_style), max_len=240):
        types.append("v2_style")
    return types


def _semantic_behavior_strategies(semantic_style: object) -> list[object]:
    return [
        item
        for item in (getattr(semantic_style, "behavior_strategies", None) or [])[:2]
        if str(getattr(item, "scene", "") or "").strip() and str(getattr(item, "action", "") or "").strip()
    ]


def _semantic_prompt_block(semantic_style: object) -> str:
    if getattr(semantic_style, "active_pipeline", "v3") != "v2":
        return ""
    return str(getattr(semantic_style, "prompt_block", "") or "")


def _semantic_source_ids(semantic_style: object) -> list[str]:
    """本轮注入样本的稳定 source id，供负反馈归因。"""
    ids = [pattern.feedback_id for pattern in getattr(semantic_style, "behavior_patterns", [])]
    for pair in list(getattr(semantic_style, "matched_example_sources", None) or [])[:8]:
        source_id = str(getattr(pair, "source_example_id", "") or "").strip()
        if source_id:
            ids.append(source_id)
    direct_source_id = str(getattr(semantic_style, "source_example_id", "") or "").strip()
    if direct_source_id and direct_source_id not in ids:
        ids.append(direct_source_id)
    return ids


def build_injection_snapshot(
    *,
    ambient_turns: list[dict[str, object]],
    semantic_style: object | None = None,
    semantic_examples: list[tuple[str, str]] | None = None,
    semantic_example_sources: list[object] | None = None,
    hybrid_retrieval_trace: dict[str, object],
    knowledge_retrieval_trace: dict[str, object],
    learned_self_aliases: list[str],
    group_style_profile: dict[str, object] | None,
) -> dict[str, object]:
    from pallas.product.llm.repeater_semantic_style import (
        SemanticStyleDirectPair,
        semantic_style_source_example_id,
    )

    snapshot_semantic_examples = [
        {"example_id": pattern.feedback_id} for pattern in getattr(semantic_style, "behavior_patterns", [])
    ]
    sources = list(
        semantic_example_sources
        if semantic_example_sources is not None
        else getattr(semantic_style, "matched_example_sources", []) or []
    )
    examples = list(
        semantic_examples if semantic_examples is not None else getattr(semantic_style, "matched_examples", []) or []
    )
    for pair, source in zip(examples, sources, strict=False):
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            continue
        trigger = str(pair[0])
        reply = str(pair[1])
        source_id = semantic_style_source_example_id(
            SemanticStyleDirectPair(
                trigger_text=trigger,
                reply_text=reply,
                source_example_id=str(getattr(source, "source_example_id", "") or ""),
            )
        )
        snapshot_semantic_examples.append({"example_id": source_id, "trigger": trigger, "reply": reply})
    memory = hybrid_retrieval_trace.get("memory") if isinstance(hybrid_retrieval_trace, dict) else {}
    memory_entries = memory.get("entries", []) if isinstance(memory, dict) else []
    chunks = knowledge_retrieval_trace.get("chunks", []) if isinstance(knowledge_retrieval_trace, dict) else []
    return {
        "ambient_turns": [dict(item) for item in ambient_turns if isinstance(item, dict)],
        "semantic_examples": snapshot_semantic_examples,
        "memory_entries": [dict(item) for item in memory_entries if isinstance(item, dict)],
        "knowledge_chunks": [dict(item) for item in chunks if isinstance(item, dict)],
        "self_aliases": [{"alias": alias, "origin": "persona_self_alias"} for alias in learned_self_aliases],
        "style_profile": dict(group_style_profile or {}),
    }


def trim_prepared_messages_for_snapshot(
    messages: list[ChatCompletionMessage],
    *,
    ambient_turns: list[dict[str, object]],
    ambient_message_token: str,
    system_prompt: str,
    budget_chars: int,
) -> tuple[list[ChatCompletionMessage], list[dict[str, object]]]:
    trimmed = trim_messages_to_char_budget(messages, system_prompt=system_prompt, budget_chars=budget_chars)
    has_ambient = bool(ambient_message_token) and any(item.source_token == ambient_message_token for item in trimmed)
    return trimmed, list(ambient_turns) if has_ambient else []


async def load_recent_bot_plain_replies(bot_id: int, group_id: int, *, limit: int = 6) -> list[tuple[int, str]]:
    from pallas.core.foundation.db import make_message_repository

    self_id = int(bot_id)
    repo = make_message_repository()
    try:
        messages = await repo.find_recent_in_group(
            int(group_id),
            before_time=int(time.time()) + 1,
            user_id=self_id,
            limit=48,
        )
    except Exception:
        return []

    max_count = max(1, int(limit))
    out: list[tuple[int, str]] = []
    seen_message_ids: set[int] = set()
    for msg in reversed(messages):
        user_id = int(getattr(msg, "user_id", 0) or 0)
        if user_id != self_id:
            continue
        plain = str(getattr(msg, "plain_text", "") or "").strip()
        if not plain or "[CQ:" in plain:
            continue
        try:
            message_id = int(getattr(msg, "message_id", 0) or 0)
        except (TypeError, ValueError):
            message_id = 0
        if message_id:
            if message_id in seen_message_ids:
                continue
            seen_message_ids.add(message_id)
        out.append((int(msg.time), plain))
        if len(out) >= max_count:
            break
    out.reverse()
    return out


def llm_chat_rule(event: Event) -> bool:
    from pallas.core.foundation.logging import command_traffic_ctx

    if command_traffic_ctx.get():
        return False
    if not is_llm_chat_service_enabled():
        return False
    # 联邦别名命中器可能传入未实例化为 OneBot Event 的轻量事件对象。
    if bool(getattr(event, "_pallas_llm_alias_hard_trigger", False)):
        return True
    if not isinstance(event, GroupMessageEvent):
        return False
    is_to_me = bool(getattr(event, "to_me", False) or getattr(event, "_pallas_llm_alias_hard_trigger", False))
    plain_text = str(getattr(event, "get_plaintext", lambda: "")() or "").strip()
    raw_message = str(getattr(event, "raw_message", "") or "").strip()
    if not is_to_me and plain_text in {"牛牛", "帕拉斯"} and (not raw_message or raw_message == plain_text):
        return False
    if is_to_me:
        return True
    if user_message_has_vision_content(raw_message):
        return isinstance(event, GroupMessageEvent)
    llm_cfg = get_llm_config()
    if not llm_cfg.llm_speak_perception_enabled:
        return False
    if not (
        llm_cfg.llm_speak_mention_enabled or llm_cfg.llm_speak_ambient_enabled or llm_cfg.llm_speak_followup_enabled
    ):
        return False
    return isinstance(event, GroupMessageEvent)


llm_chat_msg = on_message(
    priority=get_llm_chat_config().llm_chat_min_priority + 1,
    block=False,
    rule=Rule(llm_chat_rule),
    permission=group_message_permission_for_command("llm_chat.chat"),
)


async def _resolve_speak_aliases(bot_id: int) -> list[str]:
    bot_id = int(bot_id)
    now = time.monotonic()
    cached = _speak_alias_cache.get(bot_id)
    if cached is not None and cached[0] > now:
        return cached[1]
    login_nick = await resolve_login_nickname(bot_id)
    if not login_nick:
        login_nick = resolve_cached_login_nickname(bot_id)
    managed_display_name = resolve_managed_display_name(bot_id)
    persona_dict = None
    try:
        from pallas.core.foundation.db import make_bot_config_repository

        doc = await make_bot_config_repository().get(bot_id)
        raw = getattr(doc, "persona", None) if doc is not None else None
        if isinstance(raw, dict):
            persona_dict = raw
    except Exception:
        persona_dict = None
    aliases = extract_self_aliases(
        persona_dict,
        login_nickname=login_nick or None,
        managed_display_name=managed_display_name or None,
    )
    _speak_alias_cache[bot_id] = (now + _SPEAK_ALIAS_CACHE_TTL_SEC, aliases)
    return aliases


async def latest_llm_assistant_reply(bot_id: int, group_id: int | None, user_id: int) -> str:
    try:
        turns = await list_user_llm_messages(bot_id, group_id, user_id, limit=6)
    except Exception:
        return ""
    for turn in reversed(turns):
        if str(getattr(turn, "role", "")).strip() == "assistant":
            return str(getattr(turn, "content", "") or "").strip()
    return ""


@llm_chat_msg.handle()
async def handle_llm_chat(
    bot: Bot,
    event: Event,
    *,
    send_message: Callable[[object], Awaitable[object]] | None = None,
):
    if send_message is None:
        send_message = llm_chat_msg.send
    if not is_llm_chat_service_enabled():
        return

    cfg = get_llm_chat_config()
    from pallas.product.llm.secret_guard import redact_secrets

    plain, _plain_hit = redact_secrets(event.get_plaintext().strip())
    if plain.casefold() in ("clear", "unload", "model"):
        return

    msg, _msg_hit = redact_secrets(str(event.get_message()).strip())
    has_vision_content = user_message_has_vision_content(msg)
    if not msg:
        if not plain and not getattr(event, "reply", None):
            return
        await send_message(LLM_CHAT_VAGUE_REPLY)
        return

    llm_cfg = get_llm_config()
    raw_group_id = getattr(event, "group_id", None)
    group_id = int(raw_group_id) if raw_group_id is not None else None
    user_id = int(getattr(event, "user_id", 0) or 0)
    message_id = int(getattr(event, "message_id", 0) or 0)
    if group_id is not None and message_id != 0:
        record_reply_target_candidate(
            group_id=group_id,
            message_id=message_id,
            sender_id=user_id,
            text=plain or msg,
        )
    is_alias_hard_trigger = bool(getattr(event, "_pallas_llm_alias_hard_trigger", False))
    is_to_me = bool(getattr(event, "to_me", False) or is_alias_hard_trigger)
    speak_trigger = "alias" if is_alias_hard_trigger else ("to_me" if is_to_me else "")
    followup_window_sec = int(llm_cfg.llm_speak_followup_window_sec)
    followup_max_total = int(llm_cfg.llm_speak_followup_max_total_sec)
    stop_requested = is_followup_stop_request(plain or msg)
    followup_token = ""

    bot_id = int(bot.self_id)
    turn_id = new_turn_id()

    def enqueue(trigger: str, preselected: CurrentTurnDecision | None = None) -> None:
        enqueue_chat(
            bot,
            event,
            msg=msg,
            plain=plain,
            group_id=group_id,
            user_id=user_id,
            message_id=message_id,
            is_to_me=is_to_me,
            speak_trigger=trigger,
            ambient_score=decision.score if trigger == "ambient" else 0,
            preselected=preselected,
            followup_token=followup_token,
            turn_id=turn_id,
            llm_cfg=llm_cfg,
            cfg=cfg,
        )

    if group_id and (is_to_me or stop_requested):
        cancel_window((bot_id, group_id))
    emit_turn_telemetry(
        turn_id=turn_id,
        stage="ingress",
        decision="accepted",
        reason="handler_entered",
        text=plain or msg,
        msg=msg,
        message_id=message_id,
        bot_id=bot_id,
        group_id=group_id,
        user_id=user_id,
        is_to_me=is_to_me,
        speak_trigger=speak_trigger,
    )
    if is_to_me:
        emit_turn_telemetry(
            turn_id=turn_id,
            stage="speak",
            decision="proceed",
            reason="to_me",
            text=plain or msg,
            msg=msg,
            message_id=message_id,
            bot_id=bot_id,
            group_id=group_id,
            user_id=user_id,
            is_to_me=is_to_me,
            speak_trigger=speak_trigger or "to_me",
        )
    if stop_requested:
        clear_followup_window(bot_id, group_id, user_id)
    if is_to_me and llm_cfg.llm_speak_followup_enabled and not stop_requested:
        followup_token = note_hard_speak_trigger(
            bot_id,
            group_id,
            user_id,
            window_seconds=followup_window_sec,
            max_total_seconds=followup_max_total,
        )

    if not (llm_cfg.llm_speak_perception_enabled and not is_to_me):
        observe_human_message(
            group_id,
            user_id,
            message_id=message_id,
            stop_request=stop_requested,
        )

    if llm_cfg.llm_speak_perception_enabled and not is_to_me:
        from pallas.product.llm.speak_perception import text_mentions_aliases

        speak_aliases = await _resolve_speak_aliases(bot_id)
        generic_aliases = extract_generic_self_aliases()
        mention_force = bool(
            llm_cfg.llm_speak_mention_enabled
            and text_mentions_aliases(
                plain or msg,
                speak_aliases,
                min_alias_len=llm_cfg.llm_speak_min_alias_len,
                generic_aliases=generic_aliases,
            )
        )
        reply = getattr(event, "reply", None)
        reply_sender = getattr(reply, "sender", None)
        reply_sender_id_raw = getattr(reply_sender, "user_id", None)
        reply_sender_id = int(reply_sender_id_raw) if str(reply_sender_id_raw or "").isdigit() else None
        replied_message_id = (
            int(getattr(reply, "message_id", 0) or 0)
            if reply is not None and str(getattr(reply, "message_id", "") or "").isdigit()
            else extract_reply_id_from_raw_message(str(getattr(event, "raw_message", "") or ""))
        )
        replied_target_is_bot = bool(
            replied_message_id
            and (
                reply_sender_id == bot_id
                or lookup_bot_reply_context(
                    group_id=group_id or 0,
                    bot_id=bot_id,
                    message_id=replied_message_id,
                )
            )
        )
        addressed_elsewhere = message_addresses_other(
            text=plain or msg,
            raw_message=str(getattr(event, "raw_message", "") or ""),
            bot_id=bot_id,
            reply_sender_id=reply_sender_id,
            replied_message_id=replied_message_id,
            replied_target_is_bot=replied_target_is_bot,
            bot_aliases=(*speak_aliases, *generic_aliases),
        )
        activity = observe_human_message(
            group_id,
            user_id,
            message_id=message_id,
            stop_request=stop_requested,
            addressed_elsewhere=addressed_elsewhere,
        )
        can_match_plan = (
            group_id is not None
            and not addressed_elsewhere
            and reply is None
            and not replied_message_id
            and llm_cfg.llm_memory_rag_enabled
        )
        if can_match_plan:
            stop_matching_plan((bot_id, group_id, user_id), plain or msg)
        if stop_requested:
            for metric in ("speak_skip", "speak_skip_stop_request"):
                record_bot_llm_task(LLM_CHAT_TASK_TYPE, metric)
            emit_turn_telemetry(
                turn_id=turn_id,
                stage="speak",
                decision="skip",
                reason="stop_request",
                text=plain or msg,
                msg=msg,
                message_id=message_id,
                bot_id=bot_id,
                group_id=group_id,
                user_id=user_id,
                is_to_me=is_to_me,
                speak_trigger=speak_trigger,
            )
            return
        if addressed_elsewhere and not mention_force and not has_vision_content:
            if group_id:
                cancel_window((bot_id, group_id))
            for metric in ("speak_skip", "speak_skip_addressed_elsewhere"):
                record_bot_llm_task(LLM_CHAT_TASK_TYPE, metric)
            emit_turn_telemetry(
                turn_id=turn_id,
                stage="speak",
                decision="skip",
                reason="addressed_elsewhere",
                text=plain or msg,
                msg=msg,
                message_id=message_id,
                bot_id=bot_id,
                group_id=group_id,
                user_id=user_id,
                is_to_me=is_to_me,
                speak_trigger=speak_trigger,
            )
            return
        followup_active = bool(
            llm_cfg.llm_speak_followup_enabled
            and is_followup_continuation(
                bot_id,
                group_id,
                user_id,
                plain or msg,
                window_seconds=followup_window_sec,
                max_total_seconds=followup_max_total,
            )
        )
        forced = followup_active or mention_force or has_vision_content
        if group_id and forced:
            cancel_window((bot_id, group_id))
        persona_speak_bias = 1.0
        try:
            from pallas.product.persona.loader import resolve_persona

            persona_speak_bias = float((await resolve_persona(bot_id, group_id)).speak_bias)
        except Exception:
            logger.debug("resolve persona speak bias skipped for bot [{}] in group [{}]", bot_id, group_id)
        window = None
        if group_id and not forced and llm_cfg.llm_speak_ambient_enabled and llm_cfg.llm_ambient_turn_window:
            window = window_for((bot_id, group_id), llm_cfg.llm_ambient_turn_idle_sec)
            mergeable = (
                plain == msg
                and not reply
                and not replied_message_id
                and not _plain_hit
                and not looks_like_bot_command(plain)
                and not SINGULAR_ADDRESS.match(plain)
                and not is_noise_fragment(plain)
                and not looks_like_spam_or_promo(plain)
            )
            body = window.add_text(user_id, plain if mergeable else "")
            if body:
                plain = body
        participation = (
            participation_for_turn(
                (bot_id, group_id, user_id), plain or msg, llm_cfg, ambient=True, unquoted=can_match_plan
            )
            if not forced and llm_cfg.llm_speak_ambient_enabled
            else None
        )
        sampling = {
            "ambient_rate": llm_cfg.llm_speak_ambient_rate,
            "ambient_cooldown_sec": llm_cfg.llm_speak_ambient_cooldown_sec,
            "ambient_budget_limit": llm_cfg.llm_speak_ambient_budget_limit,
            "ambient_budget_window_sec": llm_cfg.llm_speak_ambient_budget_window_sec,
        }
        decision = evaluate_speak_perception(
            plain_text=plain or msg,
            topic_interest=bool(participation and participation.scores(plain or msg)),
            aliases=speak_aliases,
            is_to_me=False,
            bot_id=bot_id,
            mention_enabled=llm_cfg.llm_speak_mention_enabled,
            ambient_enabled=llm_cfg.llm_speak_ambient_enabled,
            ambient_min_score=llm_cfg.llm_speak_ambient_min_score,
            persona_speak_bias=persona_speak_bias,
            min_alias_len=llm_cfg.llm_speak_min_alias_len,
            group_id=group_id,
            bot_recently_replied=activity.bot_recently_replied,
            has_recent_back_and_forth=activity.has_recent_back_and_forth,
            followup_active=followup_active,
            addressed_elsewhere=addressed_elsewhere and not mention_force,
            stop_requested=stop_requested,
            bot_unanswered=activity.bot_unanswered,
            has_vision_content=has_vision_content,
            defer_sample=window is not None,
            **sampling,
        )

        def record_speak(result: SpeakDecision) -> None:
            for metric in speak_perception_metrics(result):
                record_bot_llm_task(LLM_CHAT_TASK_TYPE, metric)
            emit_turn_telemetry(
                turn_id=turn_id,
                stage="speak",
                decision="proceed" if result.should_speak else "skip",
                reason=result.reason,
                text=plain or msg,
                msg=msg,
                message_id=message_id,
                bot_id=bot_id,
                group_id=group_id,
                user_id=user_id,
                is_to_me=False,
                speak_trigger=result.reason,
                score=result.score,
            )
            if can_match_plan and not result.should_speak and result.reason != "ambient_coalesced":
                stop_matching_plan((bot_id, group_id, user_id), plain or msg, skipped=True)

        if window and participation and decision.reason == "ambient_candidate":

            def submit_selected(result: SpeakDecision, chosen: CurrentTurnDecision | None) -> None:
                if result.should_speak and get_llm_config() is not llm_cfg:
                    record_speak(SpeakDecision(False, "ambient_coalesced", decision.score))
                    return
                if result.should_speak and should_abandon_ordinary_reply(
                    group_id, source_message_id=message_id, trigger="ambient"
                ):
                    record_speak(SpeakDecision(False, "ambient_coalesced", decision.score))
                    return
                record_speak(result)
                if result.should_speak:
                    enqueue("ambient", chosen)

            window.offer(
                AmbientCandidate(
                    rank=participation.candidate_rank(decision.score),
                    sender=user_id,
                    message_id=message_id,
                    text=plain if mergeable and len(plain) <= 160 else "",
                    sample=lambda: (
                        sample_ambient(decision.score, bot_id, group_id, **sampling)
                        if get_llm_config() is llm_cfg
                        else SpeakDecision(False, "ambient_coalesced", decision.score)
                    ),
                    resolve=submit_selected,
                ),
                model_enabled=llm_cfg.llm_current_turn_decision_enabled,
            )
            return
        record_speak(decision)
        if not decision.should_speak:
            return
        speak_trigger = decision.reason
        if speak_trigger == "mention" and llm_cfg.llm_speak_followup_enabled:
            followup_token = note_hard_speak_trigger(
                bot_id,
                group_id,
                user_id,
                window_seconds=followup_window_sec,
                max_total_seconds=followup_max_total,
            )

    teach_body = parse_memory_teach(plain or msg)
    # B3 教学注入相加热冷却：同 (bot, group, user) 短窗累计教学式消息，
    # 越阈值进入递增冷却；冷却期间静音教学消息（用户偶尔正常教学不受影响）。
    from pallas.product.llm.memory.teach import looks_like_teach_guidance, note_teach_guidance

    if looks_like_teach_guidance(plain or msg):
        key = (int(bot.self_id), int(group_id or 0), int(user_id or 0))
        if note_teach_guidance(key):
            from pallas.product.llm.memory.teach import teach_guidance_cooldown_remaining

            logger.info(
                "teaching guidance cooldown active for bot=[{}] group=[{}] user=[{}], "
                "remaining=[{:.0f}s], message skipped",
                int(bot.self_id),
                group_id,
                user_id,
                teach_guidance_cooldown_remaining(key),
            )
            return
    if teach_body is not None and llm_cfg.llm_memory_rag_enabled:
        saved = await save_memory_entry(int(bot.self_id), group_id, teach_body, cfg=llm_cfg)
        if saved:
            await send_message(LLM_CHAT_MEMORY_SAVED_REPLY)
            return

    if await save_self_alias_from_teach(int(bot.self_id), plain or msg):
        _speak_alias_cache.pop(int(bot.self_id), None)
        await send_message(LLM_CHAT_ALIAS_SAVED_REPLY)
        return

    if await save_peer_alias_from_teach(int(bot.self_id), plain or msg):
        await send_message(LLM_CHAT_PEER_ALIAS_SAVED_REPLY)
        return

    # 弱模式称呼静默沉淀，不打断闲聊
    try:
        if await maybe_persist_self_alias_from_utterance(int(bot.self_id), plain or msg):
            _speak_alias_cache.pop(int(bot.self_id), None)
    except Exception:
        logger.debug("self_alias observe persist skipped")

    relationship_body = parse_relationship_teach(plain or msg)
    if relationship_body is not None and llm_cfg.llm_relationship_notes_enabled:
        target_id = resolve_relationship_teach_target_id(
            msg,
            speaker_id=user_id,
            bot_self_id=int(bot.self_id),
        )
        saved = await save_relationship_note(int(bot.self_id), group_id, target_id, relationship_body, cfg=llm_cfg)
        if saved:
            logger.info(
                "relationship teach saved bot={} group={} target={} fact={!r}",
                int(bot.self_id),
                group_id,
                target_id,
                relationship_body[:48],
            )
            await send_message(LLM_CHAT_RELATIONSHIP_SAVED_REPLY)
            return

    # 硬触发后静默沉淀关系事实/态度（后台执行，避免好感度 LLM 定分阻塞主回复）；ambient 不写
    try:
        schedule_persist_relationship_from_utterance(
            int(bot.self_id),
            group_id,
            user_id,
            plain or msg,
            speak_trigger=speak_trigger,
            cfg=llm_cfg,
        )
    except Exception:
        logger.debug("relationship silent persist skip schedule failed")

    enqueue(speak_trigger)


def enqueue_chat(
    bot: Bot,
    event: Event,
    *,
    msg: str,
    plain: str,
    group_id: int | None,
    user_id: int,
    message_id: int,
    is_to_me: bool,
    speak_trigger: str,
    followup_token: str,
    turn_id: str,
    llm_cfg: LlmConfig,
    cfg: Config,
    preselected: CurrentTurnDecision | None = None,
    ambient_score: int = 0,
) -> None:
    if preselected and has_pending_chat(int(bot.self_id), group_id, user_id):
        return
    if not begin_chat_turn(int(bot.self_id), group_id, user_id):
        if preselected:
            return
        stash_pending_chat(
            int(bot.self_id),
            group_id,
            user_id,
            plain or msg,
            message_id=message_id,
            is_to_me=is_to_me,
            speak_trigger=speak_trigger,
            followup_token=followup_token,
            event=event,
        )
        record_bot_llm_task(LLM_CHAT_TASK_TYPE, "background_coalesced")
        return

    force_quote_message_id: int | None = None
    source_event: Event | None = event
    if has_pending_chat(int(bot.self_id), group_id, user_id) and (
        not should_merge_chat(plain, is_to_me=is_to_me, speak_trigger=speak_trigger)
        or not pending_chats_can_merge(int(bot.self_id), group_id, user_id)
    ):
        stash_pending_chat(
            int(bot.self_id),
            group_id,
            user_id,
            plain or msg,
            message_id=message_id,
            is_to_me=is_to_me,
            speak_trigger=speak_trigger,
            followup_token=followup_token,
            event=event,
        )
        finish_chat_turn(int(bot.self_id), group_id, user_id)
        schedule_pending_chat(
            bot=bot,
            event=event,
            group_id=group_id,
            user_id=user_id,
            llm_cfg=llm_cfg,
            chat_cfg=cfg,
            delay=0.0,
        )
        return
    if llm_cfg.llm_chat_queue_merge:
        if should_merge_chat(plain, is_to_me=is_to_me, speak_trigger=speak_trigger):
            merge_result = merge_queued_chat(int(bot.self_id), group_id, user_id, plain, cfg=llm_cfg)
            plain = merge_result.text
            if merge_result.merged:
                logger.debug("llm chat merged queued message for group [{}], user [{}]", group_id, user_id)
    else:
        pending = take_pending_chat_one_entry(int(bot.self_id), group_id, user_id)
        if pending is not None and pending.text:
            stash_pending_chat(
                int(bot.self_id),
                group_id,
                user_id,
                plain,
                message_id=message_id,
                is_to_me=is_to_me,
                speak_trigger=speak_trigger,
                followup_token=followup_token,
                event=event,
            )
            plain = pending.text
            msg = _pending_message_text(pending)
            message_id = pending.message_id
            is_to_me = pending.is_to_me
            speak_trigger = pending.speak_trigger
            followup_token = pending.followup_token
            force_quote_message_id = pending.message_id or None
            turn_id = None
            source_event = pending.event
            event = pending.event or event

    asyncio.create_task(
        prepare_and_submit_llm_chat_turn(
            bot=bot,
            event=event,
            msg=msg,
            plain=plain,
            group_id=group_id,
            user_id=user_id,
            message_id=message_id,
            is_to_me=is_to_me,
            speak_trigger=speak_trigger,
            followup_token=followup_token,
            turn_id=turn_id,
            llm_cfg=llm_cfg,
            chat_cfg=cfg,
            source_event=source_event,
            ambient_score=ambient_score,
            preselected=preselected,
            force_quote_message_id=force_quote_message_id,
        ),
        name=f"llm_chat_prepare:{int(bot.self_id)}:{group_id or 0}:{user_id}",
    )
    record_bot_llm_task(LLM_CHAT_TASK_TYPE, "background_enqueued")


async def run_pending_chat_turn(
    *,
    pending: PendingChat,
    bot: Bot,
    event: Event,
    group_id: int | None,
    user_id: int,
    llm_cfg: LlmConfig,
    chat_cfg: Config,
) -> None:
    pending_event = pending.event or event
    await prepare_and_submit_llm_chat_turn(
        bot=bot,
        event=pending_event,
        msg=_pending_message_text(pending),
        plain=pending.text,
        group_id=group_id,
        user_id=user_id,
        message_id=pending.message_id,
        is_to_me=pending.is_to_me,
        speak_trigger=pending.speak_trigger,
        followup_token=pending.followup_token,
        llm_cfg=llm_cfg,
        chat_cfg=chat_cfg,
        source_event=pending.event,
    )


def _pending_message_text(pending: PendingChat) -> str:
    get_message = getattr(pending.event, "get_message", None)
    message = get_message() if callable(get_message) else None
    return str(message).strip() if message else pending.text


def schedule_pending_chat(
    *,
    bot: Bot,
    event: Event,
    group_id: int | None,
    user_id: int,
    llm_cfg: LlmConfig,
    chat_cfg: Config,
    delay: float = 0.5,
) -> None:
    if not has_pending_chat(int(bot.self_id), group_id, user_id):
        return

    async def wake() -> None:
        if delay > 0:
            await asyncio.sleep(delay)
        if not begin_chat_turn(int(bot.self_id), group_id, user_id):
            return
        pending = take_pending_chat_one_entry(int(bot.self_id), group_id, user_id)
        if pending is None:
            finish_chat_turn(int(bot.self_id), group_id, user_id)
            return
        asyncio.create_task(
            run_pending_chat_turn(
                pending=pending,
                bot=bot,
                event=event,
                group_id=group_id,
                user_id=user_id,
                llm_cfg=llm_cfg,
                chat_cfg=chat_cfg,
            ),
            name=f"llm_chat_pending:{int(bot.self_id)}:{group_id or 0}:{user_id}",
        )

    asyncio.create_task(wake(), name=f"llm_chat_pending_wakeup:{int(bot.self_id)}:{group_id or 0}:{user_id}")


def _referenced_vision_metadata(event: Event) -> dict[str, object] | None:
    """从 event.reply.message 提取被引用消息的图片直链与文字（NoneBot 收包已填充 reply）。"""
    reply = getattr(event, "reply", None)
    message = getattr(reply, "message", None) if reply is not None else None
    if message is None:
        return None
    try:
        payload = vision_payload_from_segments(message)
    except Exception:
        return None
    if not payload.image_urls:
        return None
    return {"image_urls": list(payload.image_urls), "plain_text": payload.plain_text}


async def prepare_and_submit_llm_chat_turn(
    *,
    bot: Bot,
    event: Event,
    msg: str,
    plain: str,
    group_id: int | None,
    user_id: int,
    message_id: int,
    is_to_me: bool,
    speak_trigger: str,
    followup_token: str = "",
    turn_id: str | None = None,
    llm_cfg: LlmConfig,
    chat_cfg: Config,
    source_event: Event | None | object = _EVENT_CONTEXT_UNSET,
    ambient_score: int = 0,
    preselected: CurrentTurnDecision | None = None,
    force_quote_message_id: int | None = None,
) -> None:
    source = event if source_event is _EVENT_CONTEXT_UNSET else source_event
    pending_retry_delay = 0.5
    context_injection_counts: dict[str, int | None] = {
        "auto_person_facts_injected_count": None,
        "personal_old_topics_injected_count": None,
    }
    try:
        turn_id = turn_id or new_turn_id()
        route_started = time.perf_counter()
        session_id = event.get_session_id()
        system_prompt = ""
        bundle = None
        persona_bundle = None
        try:
            bundle, temperature, token_count = await build_persona_llm_context(
                int(bot.self_id),
                group_id,
                plain or msg,
                mode="normal",
                base_system=llm_chat_prompt_override.get(),
                base_system_path=chat_cfg.llm_chat_system_prompt_path or None,
            )
            persona_bundle = bundle
            system_prompt = bundle.system.strip()
        except Exception:
            logger.exception("compile_persona_prompt failed, falling back to static system prompt")
            temperature = None
            token_count = None

        if not system_prompt:
            system_prompt = get_system_prompt()
        if not system_prompt:
            logger.error("llm chat system prompt file is missing or empty")
            return

        persona_for_gate = None
        if persona_bundle is not None:
            try:
                persona_raw = persona_bundle.metadata.persona
                if isinstance(persona_raw, dict):
                    from pallas.product.persona.model import ResolvedPersona

                    persona_for_gate = ResolvedPersona(**persona_raw)
            except Exception:
                persona_for_gate = None

        gate_result = evaluate_llm_reply_gate_result(
            plain or msg,
            confirmed_followup=speak_trigger == "followup",
            cfg=llm_cfg,
            persona=persona_for_gate,
            bot_id=int(bot.self_id),
            group_id=group_id,
        )
        gate_decision = gate_result.decision
        if gate_decision == "skip":
            emit_turn_telemetry(
                turn_id=turn_id,
                stage="reply_gate",
                decision="skip",
                reason=gate_result.reason,
                text=plain or msg,
                msg=msg,
                message_id=message_id,
                bot_id=int(bot.self_id),
                group_id=group_id,
                user_id=user_id,
                is_to_me=is_to_me,
                speak_trigger=speak_trigger,
            )
            record_bot_llm_task(LLM_CHAT_TASK_TYPE, "reply_gate_skip")
            skip_metric = reply_gate_skip_metric(gate_result.reason)
            if skip_metric:
                record_bot_llm_task(LLM_CHAT_TASK_TYPE, skip_metric)
            logger.debug(
                "llm chat route skipped: reason=reply_gate:{} message_id={} group={} user={}",
                gate_result.reason,
                getattr(event, "message_id", None),
                group_id,
                user_id,
            )
            record_event_stage("reply_gate", "skipped", reason=str(gate_result.reason))
            return
        if should_wait_for_more(
            plain or msg,
            is_to_me=is_to_me,
            is_followup=speak_trigger == "followup",
            ambient_selected=speak_trigger == "ambient",
        ):
            emit_turn_telemetry(
                turn_id=turn_id,
                stage="reply_gate",
                decision="defer",
                reason="wait_for_more",
                text=plain or msg,
                msg=msg,
                message_id=message_id,
                bot_id=int(bot.self_id),
                group_id=group_id,
                user_id=user_id,
                is_to_me=is_to_me,
                speak_trigger=speak_trigger,
            )
            record_bot_llm_task(LLM_CHAT_TASK_TYPE, "reply_gate_defer")
            logger.debug(
                "llm chat route skipped: reason=wait_for_more message_id={} group={} user={}",
                getattr(event, "message_id", None),
                group_id,
                user_id,
            )
            record_event_stage("reply_gate", "deferred", reason="wait_for_more")
            return
        emit_turn_telemetry(
            turn_id=turn_id,
            stage="reply_gate",
            decision="proceed",
            reason=getattr(gate_result, "reason", None) or "ok",
            text=plain or msg,
            msg=msg,
            message_id=message_id,
            bot_id=int(bot.self_id),
            group_id=group_id,
            user_id=user_id,
            is_to_me=is_to_me,
            speak_trigger=speak_trigger,
        )
        record_bot_llm_task(LLM_CHAT_TASK_TYPE, "reply_gate_proceed")

        corpus_fallback = ""
        llm_route = "plain_llm_chat"

        gate = await check_llm_chat_gate(event, group_id, cfg=llm_cfg)
        # 普通队列不携带选题结果；预选话题冷却时直接跳过。
        if gate == "cooldown" and preselected is None:
            emit_turn_telemetry(
                turn_id=turn_id,
                stage="reply_gate",
                decision="defer",
                reason="cooldown",
                text=plain or msg,
                msg=msg,
                message_id=message_id,
                bot_id=int(bot.self_id),
                group_id=group_id,
                user_id=user_id,
                is_to_me=is_to_me,
                speak_trigger=speak_trigger,
            )
            stash_pending_chat(
                int(bot.self_id),
                group_id,
                user_id,
                plain or msg,
                message_id=message_id,
                is_to_me=is_to_me,
                speak_trigger=speak_trigger,
                followup_token=followup_token,
                event=source,
            )
            pending_retry_delay = max(1.0, float(llm_cfg.llm_chat_cooldown_sec or 1))
            record_bot_llm_task(LLM_CHAT_TASK_TYPE, "reply_gate_defer")
            logger.debug(
                "llm chat route deferred: reason=cooldown message_id={} group={} user={}",
                getattr(event, "message_id", None),
                group_id,
                user_id,
            )
            return
        if gate is not None:
            emit_turn_telemetry(
                turn_id=turn_id,
                stage="reply_gate",
                decision="skip",
                reason=gate,
                text=plain or msg,
                msg=msg,
                message_id=message_id,
                bot_id=int(bot.self_id),
                group_id=group_id,
                user_id=user_id,
                is_to_me=is_to_me,
                speak_trigger=speak_trigger,
            )
            record_bot_llm_task(LLM_CHAT_TASK_TYPE, "reply_gate_skip")
            logger.debug(
                "llm chat route skipped: reason={} message_id={} group={} user={}",
                gate,
                getattr(event, "message_id", None),
                group_id,
                user_id,
            )
            return

        pre_submit_stage_durations_ms = {
            "routing_and_persona": int((time.perf_counter() - route_started) * 1000),
        }
        request_id = str(ULID())
        history_started = time.perf_counter()
        recent_turns = await list_user_llm_messages(int(bot.self_id), group_id, user_id, limit=6)
        recent_replies: list[tuple[int, str]] = []
        if group_id is not None:
            try:
                recent_replies = await load_recent_bot_plain_replies(
                    int(bot.self_id),
                    int(group_id),
                    limit=6,
                )
            except Exception:
                recent_replies = []
        recent_reply_texts = [text for _, text in recent_replies]
        pre_submit_stage_durations_ms["history"] = int((time.perf_counter() - history_started) * 1000)
        context_started = time.perf_counter()
        focus_text = plain or msg
        reply_candidates = (
            list_reply_target_candidates(group_id=group_id, current_message_id=message_id)
            if group_id is not None
            else []
        )
        original_candidates = reply_candidates
        if force_quote_message_id and not any(item.message_id == force_quote_message_id for item in reply_candidates):
            candidate_text = str(plain or msg).strip()
            if candidate_text:
                from pallas.product.llm.current_turn_decision import ReplyTargetCandidate

                reply_candidates = [
                    *reply_candidates,
                    ReplyTargetCandidate(
                        message_id=force_quote_message_id,
                        sender_id=user_id,
                        text=candidate_text[:160],
                        is_current=False,
                    ),
                ]
        replied_message_id = (
            extract_reply_id_from_raw_message(str(getattr(source, "raw_message", "") or ""))
            if source is not None
            else None
        )
        protocol_reply = getattr(source, "reply", None)
        protocol_id = getattr(protocol_reply, "message_id", None)
        if type(protocol_id) is int and protocol_id:
            replied_message_id = protocol_id
        replied_text = lookup_bot_reply_context(
            group_id=group_id or 0,
            bot_id=int(bot.self_id),
            message_id=replied_message_id,
        )
        replied_candidate = next(
            (item for item in original_candidates if item.message_id == replied_message_id and not item.is_current),
            None,
        )
        if (
            speak_trigger == "followup"
            and not is_to_me
            and not replied_text
            and replied_candidate is not None
            and replied_candidate.sender_id > 0
            and replied_candidate.sender_id not in (user_id, int(bot.self_id))
        ):
            emit_turn_telemetry(
                turn_id=turn_id,
                stage="reply_gate",
                decision="skip",
                reason="followup_reply_to_other_sender",
                text=plain or msg,
                msg=msg,
                message_id=message_id,
                bot_id=int(bot.self_id),
                group_id=group_id,
                user_id=user_id,
                is_to_me=is_to_me,
                speak_trigger=speak_trigger,
            )
            record_bot_llm_task(LLM_CHAT_TASK_TYPE, "reply_gate_skip")
            record_event_stage("reply_gate", "skipped", reason="followup_reply_to_other_sender")
            return
        replied_recent_message = bool(replied_message_id) and any(
            item.message_id == replied_message_id for item in reply_candidates
        )
        if source is None:
            protocol_explicit_target = bool(replied_message_id) or (is_to_me and speak_trigger != "alias")
            protocol_nickname_target = speak_trigger in {"alias", "mention"}
        else:
            alias_hard_trigger = bool(getattr(source, "_pallas_llm_alias_hard_trigger", False))
            protocol_explicit_target = bool(replied_message_id) or (
                bool(getattr(source, "to_me", False)) and not alias_hard_trigger
            )
            protocol_nickname_target = alias_hard_trigger or speak_trigger == "mention"
        recent_plain = [str(getattr(turn, "content", "") or "").strip() for turn in recent_turns[-6:]]
        has_multi_party = bool(group_id and has_interleaved_speakers(group_id, message_id, user_id, int(bot.self_id)))
        behavior_scene = classify_behavior_scene(
            user_text=focus_text,
            recent_texts=recent_plain,
            has_multi_party_overlap=has_multi_party,
        )
        conversation_scene = behavior_scene_to_conversation_scene(behavior_scene)
        reply_times = [stamp for stamp, _ in recent_replies]
        session_times = [turn.created_at for turn in recent_turns if turn.role == "assistant"]
        if speak_trigger == "ambient":
            recent_bot_reply_count = max(recent_delivery_count(reply_times), recent_delivery_count(session_times))
        else:
            recent_bot_reply_count = len(reply_times or session_times)
        from pallas.product.llm.tools.pending_args import (
            clear_pending_tool_draft_for_text,
            is_confirm_followup_text,
            pending_tool_draft,
        )
        from pallas.product.llm.tools.wake_consent import wake_request

        clear_pending_tool_draft_for_text(int(bot.self_id), group_id, user_id, focus_text)
        pending_before_turn = pending_tool_draft(int(bot.self_id), group_id, user_id)
        wake = wake_request(source, group_id, user_id) if is_to_me else None
        approval_consent: dict[str, dict[str, object]] = {}
        if (
            wake is None
            and pending_before_turn is not None
            and pending_before_turn.requires_confirmation
            and is_confirm_followup_text(focus_text)
        ):
            approval_consent[pending_before_turn.tool_name] = dict(pending_before_turn.arguments)
        tool_meta = assemble_tool_bundle(
            task="llm_chat",
            user_text=focus_text,
            wake_tool=wake[0] if wake else None,
            bot_id=int(bot.self_id),
            group_id=group_id,
            user_id=user_id,
        )
        if wake and tool_meta.get("tools_enabled"):
            tool_meta["wake_consent"] = {wake[0]: wake[1]}
        if approval_consent and tool_meta.get("tools_enabled"):
            tool_meta["approval_consent"] = approval_consent
        candidate_tool_count = len(tool_meta.get("tool_schemas") or [])
        tools_available = bool(tool_meta.get("tools_enabled") and candidate_tool_count)
        required_tool_intent = (
            tools_available and str(tool_meta.get("tool_choice_prefer") or "").strip().lower() == "required"
        )
        affinity_value = None
        relationship_affinity = None
        if group_id is not None and user_id is not None:
            from pallas.product.llm.memory.relationship_store import retrieve_relationship_profile

            try:
                _profile = await retrieve_relationship_profile(int(bot.self_id), group_id, user_id, cfg=llm_cfg)
            except Exception:
                _profile = None
            if _profile is not None:
                relationship_affinity = _profile.affinity
                if speak_trigger not in ("to_me", "alias", "mention", "followup"):
                    affinity_value = relationship_affinity
        participation = participation_for_turn(
            (int(bot.self_id), group_id, user_id),
            focus_text,
            llm_cfg,
            ambient=speak_trigger == "ambient",
            unquoted=not replied_message_id and protocol_reply is None,
        )
        topic_interest = speak_trigger == "ambient" and participation.scores(focus_text)
        plan = participation.plan
        if (plan or participation.new_plan) and has_multi_party:
            record_event_stage("reply_gate", "skipped", reason="plan_ambiguous")
            return
        necessity = evaluate_reply_necessity_gate(
            text=focus_text,
            topic_interest=topic_interest,
            is_to_me=is_to_me,
            bot_id=int(bot.self_id),
            has_recent_back_and_forth=has_multi_party if speak_trigger == "ambient" else bool(recent_turns),
            is_mentioned=speak_trigger == "mention",
            is_followup=speak_trigger == "followup",
            ambient_selected=speak_trigger == "ambient",
            ambient_score=ambient_score,
            recent_bot_reply_count=recent_bot_reply_count,
            user_affinity=affinity_value,
            affinity_silence_threshold=float(getattr(llm_cfg, "llm_relationship_affinity_silence_threshold", -0.45)),
            affinity_silence_max_penalty=int(getattr(llm_cfg, "llm_relationship_affinity_silence_max_penalty", 40)),
            replied_recent_message=replied_recent_message,
        )
        if group_id is not None:
            from packages.repeater.opportunity_trace import append_conversation_decision_trace

            append_conversation_decision_trace({
                "group_id": int(group_id),
                "bot_id": int(bot.self_id),
                "kind": "reply_necessity_trace",
                "decision": necessity.decision,
                "score": necessity.score,
                "detail": necessity.detail,
                "speak_trigger": speak_trigger or "to_me",
            })
        necessity_factors = [
            item.strip() for item in str(getattr(necessity, "detail", "") or "").split(",") if item.strip()
        ]
        if necessity.decision == "skip" and not required_tool_intent and not is_to_me:
            from pallas.product.llm.low_engagement import (
                can_bubble_low_engagement_on_necessity_skip,
                dispatch_low_engagement,
            )

            emitted_low_engagement = False
            if (
                speak_trigger not in {"ambient", "vision"}
                and group_id is not None
                and can_bubble_low_engagement_on_necessity_skip(
                    text=focus_text,
                    bot_id=int(bot.self_id),
                    recent_bot_reply_count=recent_bot_reply_count,
                )
            ):
                try:
                    emitted = await dispatch_low_engagement(
                        bot_id=int(bot.self_id),
                        group_id=int(group_id),
                        user_id=int(user_id),
                        recent_bot_reply_count=recent_bot_reply_count,
                        send_message=llm_chat_msg.send,
                        trigger_text=focus_text,
                    )
                except Exception as exc:
                    logger.debug("low engagement dispatch failed: {}", exc)
                    emitted = False
                if emitted:
                    emitted_low_engagement = True
                    record_bot_llm_task(LLM_CHAT_TASK_TYPE, "reply_necessity_low_engagement")
                    logger.debug(
                        "llm chat route: reply_necessity_low_engagement message_id={} group={} user={}",
                        getattr(event, "message_id", None),
                        group_id,
                        user_id,
                    )
            emit_turn_telemetry(
                turn_id=turn_id,
                stage="necessity",
                decision="low_engagement" if emitted_low_engagement else "skip",
                reason="low_engagement" if emitted_low_engagement else "reply_necessity",
                text=focus_text,
                msg=msg,
                message_id=message_id,
                bot_id=int(bot.self_id),
                group_id=group_id,
                user_id=user_id,
                is_to_me=is_to_me,
                speak_trigger=speak_trigger,
                score=int(necessity.score),
                factors=necessity_factors,
            )
            record_bot_llm_task(LLM_CHAT_TASK_TYPE, "reply_necessity_skip")
            logger.debug(
                "llm chat route skipped: reason=reply_necessity message_id={} group={} user={} score={} detail={}",
                getattr(event, "message_id", None),
                group_id,
                user_id,
                necessity.score,
                necessity.detail,
            )
            return
        emit_turn_telemetry(
            turn_id=turn_id,
            stage="necessity",
            decision="proceed",
            reason=getattr(necessity, "decision", None) or "proceed",
            text=focus_text,
            msg=msg,
            message_id=message_id,
            bot_id=int(bot.self_id),
            group_id=group_id,
            user_id=user_id,
            is_to_me=is_to_me,
            speak_trigger=speak_trigger,
            score=int(necessity.score),
            factors=necessity_factors,
        )
        source_event_time = getattr(source, "time", None) if source is not None else None
        action_replies = recent_action_replies(recent_turns, user_id=user_id, event_time=source_event_time)
        selected_history = None
        if (
            group_id is not None
            and not replied_message_id
            and protocol_reply is None
            and speak_trigger not in {"followup", "vision"}
            and not required_tool_intent
            and pending_before_turn is None
        ):
            selected_history = progress_history(focus_text, recent_turns)
        if selected_history is not None:
            reply_candidates = [item for item in reply_candidates if item.message_id == message_id]
            recent_turns = selected_history
            recent_plain = [turn.content for turn in recent_turns]
        direct_ctx = ConversationContext.for_direct_chat(
            plain_text=focus_text,
            group_id=group_id,
            bot_id=int(bot.self_id),
            user_id=user_id,
            scene=conversation_scene,
            recent_texts=recent_plain,
            has_multi_party_overlap=has_multi_party,
        )
        pre_submit_context_durations_ms = {
            "before_turn_decision": int((time.perf_counter() - context_started) * 1000),
        }
        turn_decision_started = time.perf_counter()
        if preselected:
            if required_tool_intent or not any(
                item.message_id == preselected.reply_message_id == message_id and item.sender_id == user_id
                for item in reply_candidates
            ):
                record_event_stage("reply_gate", "skipped", reason="ambient_target_unavailable")
                return
        model_enabled = bool(getattr(llm_cfg, "llm_current_turn_decision_enabled", False))
        current_turn_decision = preselected or await decide_current_turn_with_model(
            CurrentTurnDecisionInput(
                text=focus_text,
                topic_interest=topic_interest,
                is_to_me=is_to_me,
                is_explicitly_addressed=speak_trigger in {"alias", "mention", "followup"},
                group_id=group_id,
                tools_permitted=tools_available,
                required_tool_intent=required_tool_intent,
                recent_bot_reply_count=min(6, recent_bot_reply_count),
                has_multi_party_overlap=has_multi_party,
                reply_candidates=reply_candidates,
                reply_to_message_id=replied_message_id,
            ),
            enabled=model_enabled,
        )
        pre_submit_context_durations_ms["turn_decision"] = int((time.perf_counter() - turn_decision_started) * 1000)
        if group_id is not None:
            from packages.repeater.opportunity_trace import append_conversation_decision_trace

            append_conversation_decision_trace({
                "group_id": int(group_id),
                "bot_id": int(bot.self_id),
                "kind": "current_turn_decision_trace",
                **current_turn_decision.trace.model_dump(mode="json"),
            })
        if current_turn_decision.action is CurrentTurnAction.PASS:
            if (
                not is_to_me
                and speak_trigger not in {"ambient", "vision"}
                and current_turn_decision.trace.source == "rule"
            ):
                from pallas.product.llm.low_engagement import dispatch_low_engagement

                try:
                    emitted = await dispatch_low_engagement(
                        bot_id=int(bot.self_id),
                        group_id=int(group_id),
                        user_id=int(user_id),
                        recent_bot_reply_count=recent_bot_reply_count,
                        send_message=llm_chat_msg.send,
                        trigger_text=focus_text,
                    )
                except Exception as exc:
                    logger.debug("low engagement dispatch failed: {}", exc)
                    emitted = False
                if emitted:
                    record_bot_llm_task(LLM_CHAT_TASK_TYPE, "current_turn_low_engagement")
                    logger.debug(
                        "llm chat route: current_turn_low_engagement message_id={} group={} user={}",
                        getattr(event, "message_id", None),
                        group_id,
                        user_id,
                    )
                    return
            logger.debug(
                "llm chat route skipped: reason=current_turn_pass message_id={} group={} user={}",
                getattr(event, "message_id", None),
                group_id,
                user_id,
            )
            return
        turn_policy = resolve_turn_policy(
            current_turn_decision,
            conversation_scene,
            tools_enabled=tools_available,
            model_enabled=model_enabled,
            preselected=preselected is not None,
        )
        if not turn_policy.allow_tools:
            # 显式空集合阻止 client 重新选型，也不保留补参和确认信息。
            tool_meta = {}
        reply_target = turn_policy.reply_target
        include_persistent_history = should_read_persistent_memory_for_turn(
            focus_text,
            current_turn_decision.social_action,
        )
        include_recent_pair = should_include_recent_pair_for_turn(
            focus_text,
            current_turn_decision.social_action,
            explicitly_addressed=is_to_me or speak_trigger in {"alias", "mention", "followup"},
            has_recent_assistant_turn=any(
                str(getattr(turn, "role", "")).strip() == "assistant" for turn in recent_turns
            ),
        )
        from pallas.product.llm.semantic_style_experiment import semantic_style_bucket

        semantic_bucket = semantic_style_bucket(int(bot.self_id), int(group_id)) if group_id else -1
        direct_context_started = time.perf_counter()
        group_timeline = ""
        group_timeline_images: list[dict[str, str]] = []
        timeline_context: GroupTimelineContext | None = None
        isolated_progress = selected_history is not None
        if group_id is not None and should_include_group_timeline(
            is_to_me=is_to_me, speak_trigger=speak_trigger, isolated_progress=isolated_progress
        ):
            try:
                ambient = speak_trigger == "ambient"
                timeline_context = await build_recent_group_timeline_context(
                    int(group_id),
                    current_message_id=message_id or None,
                    current_message_time=source_event_time,
                    current_user_id=user_id,
                    self_bot_id=int(bot.self_id),
                    quoted_message_id=replied_message_id,
                    limit=4 if ambient else 8,
                    isolated_progress=isolated_progress,
                )
                group_timeline = timeline_context.text
                group_timeline_images = [
                    {"speaker": item.speaker, "text": item.text, "url": item.url} for item in timeline_context.images
                ]
            except Exception:
                logger.debug("group timeline context skipped for group [{}]", group_id)
                timeline_context = None
        if current_event_observation.get() is not None:
            other_sender_bucket = timeline_other_sender_count_bucket(
                timeline_context,
                source_event_time=source_event_time,
                current_user_id=user_id,
                self_bot_id=int(bot.self_id),
            )
            if other_sender_bucket is None:
                record_event_stage("timeline_visible_senders_shadow", "unavailable")
            else:
                record_event_stage(
                    "timeline_visible_senders_shadow",
                    "observed",
                    other_sender_bucket=other_sender_bucket,
                )
        if replied_text:
            reply_context = sanitize_prompt_literal(replied_text, max_len=500)
            if reply_context:
                group_timeline = "\n".join(part for part in (group_timeline, "【牛牛刚才说】", reply_context) if part)
        current_reply_context = build_current_reply_context(
            target=replied_candidate,
            current_user_id=user_id,
            self_bot_id=int(bot.self_id),
            explicitly_addressed=is_to_me or speak_trigger in {"alias", "mention", "to_me"},
            bot_reply_context_found=bool(replied_text),
        )
        if current_reply_context:
            group_timeline = "\n".join(part for part in (group_timeline, current_reply_context) if part)
        # 独立进展只临时参考群聊，不额外保存群友原文预览。
        timeline_snapshot = (
            ambient_snapshot_from_timeline(
                timeline_context,
                bot_id=int(bot.self_id),
                group_id=group_id,
                self_bot_id=int(bot.self_id),
            )
            if timeline_context is not None and timeline_context.text and not isolated_progress
            else []
        )
        quoted_topic = None
        if replied_message_id:
            # 未知或他人引用不能借用当前用户的上一段对话；不使用补造的强制引用候选。
            quoted_topic = replied_text or (
                replied_candidate.text
                if replied_candidate is not None and replied_candidate.sender_id == user_id
                else ""
            )
        section_overrides = load_chat_prompt_overrides(int(bot.self_id), group_id) or {}
        assembled_context = await assemble_direct_chat_context(
            bot_id=int(bot.self_id),
            group_id=group_id,
            user_id=user_id,
            query_text=focus_text,
            cfg=llm_cfg,
            allow_persistent_memory=include_persistent_history,
            group_timeline="" if isolated_progress else group_timeline,
            recent_user_turns=recent_turns,
            quoted_topic=quoted_topic,
            event_time=source_event_time,
            relationship_override=section_overrides.get("relationship", {}).get("mode"),
        )
        pre_submit_context_durations_ms["direct_context"] = int((time.perf_counter() - direct_context_started) * 1000)
        for stage, duration in getattr(assembled_context, "stage_durations_ms", {}).items():
            if isinstance(duration, (int, float)):
                pre_submit_context_durations_ms[str(stage)] = max(0, int(duration))
        if isinstance(assembled_context, ChatContextBundle):
            chat_context = assembled_context
            if isolated_progress and group_timeline:
                # 仅供本轮判断发言对象，避免旁人的话参与本人记忆检索。
                chat_context = replace(chat_context, group_timeline=group_timeline)
        else:
            chat_context = ChatContextBundle(
                memory=str(getattr(assembled_context, "system_prompt", "") or ""),
                jargon=str(getattr(assembled_context, "jargon", "") or ""),
                group_timeline=group_timeline,
                knowledge_retrieval_trace=dict(getattr(assembled_context, "knowledge_retrieval_trace", {}) or {}),
                hybrid_retrieval_trace=dict(getattr(assembled_context, "hybrid_retrieval_trace", {}) or {}),
                relationship_trace=dict(getattr(assembled_context, "relationship_trace", {}) or {}),
                auto_person_facts_injected_count=getattr(assembled_context, "auto_person_facts_injected_count", None),
                personal_old_topics_injected_count=getattr(
                    assembled_context, "personal_old_topics_injected_count", None
                ),
                stage_durations_ms=dict(getattr(assembled_context, "stage_durations_ms", {}) or {}),
            )
        if plan:
            if section_overrides.get("memory", {}).get("mode") in {"disable", "replace"}:
                record_event_stage("reply_gate", "skipped", reason="plan_memory_disabled")
                return
            chat_context = await chat_context.with_active_plan(
                plan,
                recent_turns,
                focus_text,
                checkin=participation.checkin,
                max_len=llm_cfg.llm_memory_content_max_len,
            )
            if chat_context is None:
                record_event_stage("reply_gate", "skipped", reason="plan_unconfirmed")
                return
        context_injection_counts = actual_context_injection_counts(chat_context, section_overrides)
        knowledge_retrieval_trace = chat_context.knowledge_retrieval_trace
        hybrid_retrieval_trace = chat_context.hybrid_retrieval_trace
        direct_decision = decide_direct_chat_action(
            direct_ctx,
            feature_level=resolve_conversation_feature_level(llm_cfg),
            tools_enabled=bool(tool_meta.get("tools_enabled")),
        )
        if group_id is not None:
            from packages.repeater.opportunity_trace import append_conversation_decision_trace

            append_conversation_decision_trace({
                "group_id": int(group_id),
                "bot_id": int(bot.self_id),
                **direct_decision.trace.to_trace_row(),
            })
        behavior_patterns = select_behavior_patterns(
            scene=behavior_scene,
            group_id=group_id,
            patterns=ensure_default_behavior_patterns(),
            limit=2,
        )
        behavior_actions = [item.action for item in behavior_patterns]
        behavior_hint = ""
        if can_read_behavioral_learning(llm_cfg):
            behavior_hint = build_behavior_hint_text(scene=behavior_scene, actions=behavior_actions)
        retaliation_hint = build_retaliation_hint(
            pressure=detect_attack_pressure(
                user_text=focus_text,
                recent_turns=recent_turns,
                is_to_me=is_to_me,
            ),
            affinity=relationship_affinity,
        )
        if retaliation_hint:
            behavior_hint = "\n".join(item for item in (behavior_hint, retaliation_hint) if item)
        last_assistant_reply_started = time.perf_counter()
        last_reply_text = await latest_llm_assistant_reply(int(bot.self_id), group_id, user_id)
        pre_submit_context_durations_ms["last_assistant_reply"] = int(
            (time.perf_counter() - last_assistant_reply_started) * 1000
        )
        persona_dict = None
        if persona_bundle is not None:
            try:
                persona_raw = persona_bundle.metadata.persona
                if isinstance(persona_raw, dict):
                    persona_dict = persona_raw
            except Exception:
                persona_dict = None
        group_expression_profile = None
        if persona_bundle is not None:
            try:
                from pallas.product.persona.model import ResolvedPersona

                persona_raw = persona_bundle.metadata.persona
                if isinstance(persona_raw, dict):
                    group_expression_profile = ResolvedPersona(**persona_raw).group_expression_profile
            except Exception:
                group_expression_profile = None
        reply_shape = resolve_reply_shape(turn_policy, group_expression_profile)
        from pallas.product.llm.reply_shape import resolve_reply_hard_cap
        from pallas.product.llm.scene_style import scene_length_cap

        reply_shape_hint = getattr(group_expression_profile, "reply_shape", None)
        reply_max_length = resolve_reply_hard_cap(
            scene_length_cap(behavior_scene),
            preferred_bubbles=reply_shape.preferred_bubbles,
            bubble_count_p50=int(getattr(reply_shape_hint, "bubble_count_p50", 0) or 0),
            segment_char_length_p50=int(getattr(reply_shape_hint, "segment_char_length_p50", 0) or 0),
            target_chars_max=reply_shape.target_chars_max if turn_policy.needs_tool else 0,
        )
        from pallas.product.llm.repeater_semantic_style import SemanticStyleResolution, resolve_cached_semantic_style

        referenced_message = _referenced_vision_metadata(source) if source is not None else None
        casual_group = (
            group_id is not None
            and turn_policy.seriousness == "casual"
            and turn_policy.social_action in {"ANSWER", "ACK", "JOKE"}
            and not turn_policy.needs_grounding
            and not group_timeline_images
            and not user_message_has_vision_content(msg)
            and not referenced_message
        )
        include_history = include_persistent_history or include_recent_pair
        exchange_tone = None
        if (
            casual_group
            and include_history
            and not has_multi_party
            and not replied_message_id
            and protocol_reply is None
            and selected_history is None
            and not chat_context.followup_content
        ):
            exchange_tone = recent_exchange_tone(
                focus_text, recent_turns, user_id=user_id, event_time=source_event_time
            )
        if exchange_tone or turn_policy.needs_tool or turn_policy.needs_grounding or not turn_policy.allow_teasing:
            semantic_style = SemanticStyleResolution()
        else:
            semantic_style = resolve_cached_semantic_style(
                int(bot.self_id),
                group_id,
                "group_chat",
                request_id=request_id,
                query_text=focus_text,
                recent_assistant_replies=recent_reply_texts[:6],
            )
        semantic_example_sources = list(getattr(semantic_style, "matched_example_sources", []) or [])
        semantic_examples: list[tuple[str, str]] = []
        injected_semantic_sources: list[object] = []
        for index, example in enumerate(list(getattr(semantic_style, "matched_examples", []) or [])[:2]):
            if not isinstance(example, (list, tuple)) or len(example) != 2:
                continue
            semantic_examples.append((str(example[0] or ""), str(example[1] or "")))
            injected_semantic_sources.append(
                semantic_example_sources[index] if index < len(semantic_example_sources) else None
            )
        group_expression = ResolvedGroupExpression(
            matched_examples=semantic_examples,
            baseline_note=semantic_style.baseline_note if semantic_style.active_pipeline == "v3" else "",
            prompt_block=_semantic_prompt_block(semantic_style),
            behavior_strategies=_semantic_behavior_strategies(semantic_style),
            behavior_patterns=list(getattr(semantic_style, "behavior_patterns", None) or [])[:1],
            continuation_patterns=list(getattr(semantic_style, "continuation_patterns", None) or [])[:1],
        )
        core_persona = system_prompt
        if persona_bundle is not None:
            core_persona = str(getattr(getattr(persona_bundle, "sections", None), "base", "") or core_persona).strip()
        self_identity = ""
        if persona_bundle is not None:
            self_identity = str(getattr(getattr(persona_bundle, "sections", None), "self_identity", "") or "")
        if not self_identity:
            from pallas.product.persona.self_identity import compile_self_identity_prompt

            self_identity = compile_self_identity_prompt(
                persona_dict,
                login_nickname=resolve_cached_login_nickname(int(bot.self_id)) or None,
                managed_display_name=resolve_managed_display_name(int(bot.self_id)) or None,
            )

        from pallas.product.llm.tools.inventory import capability_summary

        capability_labels = []
        if tools_available and speak_trigger != "ambient" and source is not None:
            capability_labels = await capability_summary(focus_text, bot, source)
        system_prompt = ChatPromptAssembler().assemble(
            ambient=speak_trigger == "ambient",
            group_chat=casual_group,
            core_persona=core_persona,
            self_identity=self_identity,
            turn_policy=turn_policy,
            context=chat_context,
            group_expression=group_expression,
            reply_shape=reply_shape,
            current_time=current_time_text(),
            tool_context=ToolPromptContext(
                capability_labels=capability_labels,
                action_tools_enabled=bool(tool_meta.get("tool_schemas")),
                ask_before_call=bool(tool_meta.get("ask_before_call")),
                missing_required_params=dict(tool_meta.get("missing_required_params") or {}),
            ),
            section_overrides=section_overrides,
        )
        login_nickname_started = time.perf_counter()
        login_nick = await resolve_login_nickname(int(bot.self_id))
        pre_submit_context_durations_ms["login_nickname"] = int((time.perf_counter() - login_nickname_started) * 1000)
        self_aliases = extract_self_aliases(
            persona_dict,
            login_nickname=login_nick or None,
            managed_display_name=resolve_managed_display_name(int(bot.self_id)) or None,
        )
        llm_user_text = (
            normalize_llm_chat_user_text(
                msg,
                plain=plain,
                bot_self_id=int(bot.self_id),
                mention_names=self_aliases,
            )
            or focus_text.strip()
        )
        learned_self_aliases = extract_raw_learned_self_aliases(persona_dict)
        # 措辞提示在预算裁剪前并入 prepared_messages：原先经 request.style_user_hints
        # 在 client 侧 trim 之后才 merge，逃逸字符预算，且内容与历史里的
        # assistant 轮本身重复。
        style_user_hints: list[str] = []
        if participation.checkin:
            style_user_hints.append("对方之前说的安排就在今天。只在你真挂心时顺口问一句，不预设结果，不想问就 PASS。")
        elif (
            not (has_multi_party or replied_message_id or protocol_reply or chat_context.followup_content)
            and not turn_policy.needs_tool
            and speak_trigger != "vision"
            and section_overrides.get("memory", {}).get("mode") not in {"disable", "replace"}
        ):
            hint = participation.hint(
                ambient=speak_trigger == "ambient",
                memory=chat_context.memory,
                recent=recent_plain,
                allow_choices=llm_cfg.llm_memory_rag_enabled,
            )
            if hint:
                style_user_hints.append(hint)
        if recent_turns or action_replies:
            variation_hint = build_recent_reply_variation_hint(
                recent_turns,
                current_text=llm_user_text,
                check_actions=casual_group and not exchange_tone,
                action_replies=action_replies,
            )
            if variation_hint:
                style_user_hints.append(variation_hint)
            if not replied_message_id and has_previous_exchange(llm_user_text, recent_turns):
                style_user_hints.append("【同句重回】有新情况就接着聊，不必为换说法改口，也别照搬原话。")
        scene_tone_hint = exchange_tone or build_scene_tone_hint(llm_user_text)
        if scene_tone_hint:
            style_user_hints.append(scene_tone_hint)
        ambient_turns: list[dict[str, object]] = []
        ambient_message_tokens: list[str] = []
        include_group_ambient = (
            include_history and selected_history is None and not include_recent_pair and not timeline_snapshot
        )
        prepared_messages = await build_llm_chat_messages(
            int(bot.self_id),
            group_id,
            user_id,
            llm_user_text,
            cfg=llm_cfg,
            include_history=include_history,
            history_limit=None,
            selected_history=selected_history,
            group_target=casual_group and speak_trigger != "ambient",
            include_group_ambient=include_group_ambient,
            ambient_turns_out=ambient_turns,
            ambient_message_token_out=ambient_message_tokens,
        )
        if style_user_hints:
            prepared_messages = merge_style_hints_before_last_user(prepared_messages, style_user_hints)
        if timeline_snapshot:
            prepared_messages = trim_messages_to_char_budget(
                prepared_messages,
                system_prompt=system_prompt,
                budget_chars=int(getattr(llm_cfg, "llm_chat_char_budget", 0) or 0),
            )
            ambient_turns = timeline_snapshot
        else:
            prepared_messages, ambient_turns = trim_prepared_messages_for_snapshot(
                prepared_messages,
                ambient_turns=ambient_turns,
                ambient_message_token=ambient_message_tokens[0] if ambient_message_tokens else "",
                system_prompt=system_prompt,
                budget_chars=int(getattr(llm_cfg, "llm_chat_char_budget", 0) or 0),
            )
        injection_snapshot = build_injection_snapshot(
            ambient_turns=ambient_turns,
            semantic_examples=semantic_examples,
            semantic_example_sources=injected_semantic_sources,
            hybrid_retrieval_trace=hybrid_retrieval_trace,
            knowledge_retrieval_trace=knowledge_retrieval_trace,
            learned_self_aliases=learned_self_aliases,
            group_style_profile=getattr(semantic_style, "style_profile", None),
        )
        from pallas.product.llm.tools.command_invoke import serialize_event_source_segments

        command_source_segments = (
            serialize_event_source_segments(source, bot_id=int(bot.self_id)) if source is not None else []
        )
        pre_submit_stage_durations_ms["context"] = int((time.perf_counter() - context_started) * 1000)
        resolved_delivery_style = getattr(current_turn_decision, "delivery_style", CurrentTurnDeliveryStyle.PLAIN)
        resolved_reply_message_id = getattr(current_turn_decision, "reply_message_id", None)
        if force_quote_message_id:
            resolved_delivery_style = CurrentTurnDeliveryStyle.QUOTE
            resolved_reply_message_id = force_quote_message_id
        personal_plan = bool(group_id and is_personal_plan(llm_user_text))
        unquoted = not replied_message_id and protocol_reply is None
        progress_target = (
            chat_context.progress_target
            if unquoted
            and not has_multi_party
            and not personal_plan
            and llm_cfg.llm_memory_auto_episode_enabled
            and section_overrides.get("memory", {}).get("mode") not in {"disable", "replace"}
            else None
        )
        direct_candidate = None if speak_trigger == "ambient" else semantic_style.direct_candidate or None
        task_registration_started = time.perf_counter()
        await TaskManager.add_task(
            request_id,
            {
                "bot_id": bot.self_id,
                "group_id": group_id,
                "user_id": user_id,
                "task_type": LLM_CHAT_TASK_TYPE,
                "user_text": llm_user_text,
                "personal_plan": personal_plan and unquoted,
                "progress_target": progress_target,
                "plan_addressed": bool(is_to_me and not has_multi_party),
                "fallback_text": corpus_fallback,
                "llm_route": llm_route,
                "turn_tool_policy": turn_policy.tool_policy,
                "candidate_tool_count": candidate_tool_count,
                "current_turn_action": current_turn_decision.action,
                "current_turn_trace": current_turn_decision.trace.model_dump(mode="json"),
                "reply_delivery_style": resolved_delivery_style,
                "reply_to_message_id": resolved_reply_message_id,
                "reply_candidate_ids": [item.message_id for item in reply_candidates],
                "reply_anchor_ids": [message_id, replied_message_id, force_quote_message_id],
                "message_id": message_id,
                "has_multi_party_overlap": has_multi_party,
                "reply_target": reply_target,
                "agent_stage_plan": list(direct_decision.agent_stages),
                "tool_schema_count": len(tool_meta.get("tool_schemas") or []),
                "last_reply_text": last_reply_text,
                "recent_reply_texts": recent_reply_texts[:6],
                "behavior_scene": str(behavior_scene),
                "behavior_pattern_ids": [item.pattern_id for item in behavior_patterns],
                "behavior_actions": [str(item.action) for item in behavior_patterns],
                "behavior_hint": behavior_hint,
                "semantic_style_source_example_id": getattr(semantic_style, "source_example_id", "") or None,
                "semantic_style_direct_candidate": direct_candidate,
                "semantic_injection_types": [
                    kind for kind in _semantic_injection_types(semantic_style) if casual_group or kind != "rhythm"
                ],
                "semantic_source_ids": _semantic_source_ids(semantic_style),
                "semantic_bucket": semantic_bucket,
                "recent_group_bot_speaker": recent_group_bot_speaker(group_id=group_id) if group_id else None,
                "reply_max_length": int(reply_max_length or 0),
                "reply_max_bubbles": int(reply_shape.max_bubbles or 1),
                "reply_total_length_band": reply_shape.total_length_band,
                "start_time": time.time(),
                "self_aliases": self_aliases[:8],
                "followup_memory_entry_ids": list(chat_context.followup_memory_entry_ids),
                "plan_checkin": participation.checkin,
                "followup_content": chat_context.followup_content,
                "is_to_me": bool(is_to_me),
                "speak_trigger": speak_trigger or "to_me",
                "followup_token": followup_token or None,
                "turn_id": turn_id,
                "command_source_segments": command_source_segments,
                "injection_snapshot": injection_snapshot,
            },
        )
        pre_submit_stage_durations_ms["task_registration"] = int(
            (time.perf_counter() - task_registration_started) * 1000
        )

        submit_started = time.perf_counter()
        result = await submit_chat_task(
            ChatSubmitRequest(
                request_id=request_id,
                session_id=session_id,
                user_text=llm_user_text,
                system_prompt=system_prompt,
                bot_id=int(bot.self_id),
                group_id=group_id,
                user_id=user_id,
                task="llm_chat",
                priority=("explicit" if is_to_me or speak_trigger in {"mention", "followup"} else "ambient"),
                token_count=token_count,
                temperature=temperature,
                knowledge_retrieval_trace=knowledge_retrieval_trace,
                hybrid_retrieval_trace=hybrid_retrieval_trace,
                include_session_history=include_history,
                session_history_limit=None,
                include_group_ambient_history=include_group_ambient,
                prepared_messages=prepared_messages,
                group_timeline_images=group_timeline_images,
                # 用用户实际引用(reply)的目标消息 id，而非 bot 的 QUOTE 决策 id。
                # 用户 reply 一张带图消息再问「这是谁」时，bot 可能以 PLAIN 回复，
                # resolved_reply_message_id 会因此为 None；replied_message_id 才稳定携带用户引用目标。
                reply_to_message_id=replied_message_id,
                # 优先用 event.reply.message 预提取的引用图，避免消息库 id 匹配失败/未入库而丢图。
                referenced_message=referenced_message,
                llm_rewrite_metadata={
                    "turn_tool_policy": turn_policy.tool_policy,
                    "candidate_tool_count": candidate_tool_count,
                    "current_turn_action": current_turn_decision.action,
                    "self_aliases": self_aliases[:8],
                    "conversation_fallback_text": corpus_fallback,
                    "command_source_segments": command_source_segments,
                    "social_action": current_turn_decision.social_action,
                    "reply_target": reply_target,
                    "reply_total_length_band": reply_shape.total_length_band,
                    "pre_submit_duration_ms": int((time.perf_counter() - route_started) * 1000),
                    "pre_submit_stage_durations_ms": pre_submit_stage_durations_ms,
                    "pre_submit_context_durations_ms": pre_submit_context_durations_ms,
                    "semantic_style_direct_candidate": direct_candidate,
                    "semantic_style_source_example_id": getattr(semantic_style, "source_example_id", "") or None,
                    "user_text": llm_user_text,
                    "recent_group_bot_speaker": recent_group_bot_speaker(group_id=group_id) if group_id else None,
                    "protocol_explicit_target": protocol_explicit_target,
                    "protocol_nickname_target": protocol_nickname_target,
                    "turn_id": turn_id,
                    "speak_trigger": speak_trigger or "to_me",
                    "message_id": message_id or None,
                    "reply_to_message_id": replied_message_id,
                },
                tool_metadata=tool_meta,
            ),
            cfg=llm_cfg,
            bot=bot,
        )
        pre_submit_stage_durations_ms["submit"] = int((time.perf_counter() - submit_started) * 1000)
        if not result.ok:
            emit_turn_telemetry(
                turn_id=turn_id,
                stage="submit",
                decision="failed",
                reason="submit_rejected",
                text=focus_text,
                msg=msg,
                message_id=message_id,
                bot_id=int(bot.self_id),
                group_id=group_id,
                user_id=user_id,
                is_to_me=is_to_me,
                speak_trigger=speak_trigger,
                request_id=request_id,
                context_assembly_ms=pre_submit_context_durations_ms.get("direct_context"),
                **context_injection_counts,
            )
            await TaskManager.remove_task(request_id)
            record_bot_llm_task(LLM_CHAT_TASK_TYPE, "submit_skip")
            logger.debug(
                format_plugin_event(
                    "skip_generate",
                    f"Bot [{bot.self_id}] skipped generating a reply for user [{user_id}] "
                    f"in group [{group_id or '-'}]: {result.status}",
                )
            )
            return

        await refresh_llm_chat_cooldown(event, default_cd_sec=llm_cfg.llm_chat_cooldown_sec)
        emit_turn_telemetry(
            turn_id=turn_id,
            stage="submit",
            decision="accepted",
            reason="submitted",
            text=focus_text,
            msg=msg,
            message_id=message_id,
            bot_id=int(bot.self_id),
            group_id=group_id,
            user_id=user_id,
            is_to_me=is_to_me,
            speak_trigger=speak_trigger,
            request_id=request_id,
            context_assembly_ms=pre_submit_context_durations_ms.get("direct_context"),
            **context_injection_counts,
        )
        record_bot_llm_task(LLM_CHAT_TASK_TYPE, "submit_ok")
        logger.info(
            format_plugin_event(
                "submit_reply",
                f"Bot [{bot.self_id}] submitted a reply for user [{user_id}] in group [{group_id or '-'}]",
            )
        )

        if group_id is not None:
            try:
                closed = (hybrid_retrieval_trace.get("memory") or {}).get("closed_followup_ids")
                if closed and unquoted:
                    from pallas.product.llm.memory.followup_guard import mark_followup_memory_asked

                    mark_followup_memory_asked(int(bot.self_id), group_id, user_id, closed)
                elif not personal_plan and not progress_target:
                    await maybe_auto_save_episode(
                        bot_id=int(bot.self_id), group_id=int(group_id), user_text=plain or msg, cfg=llm_cfg
                    )
            except Exception as exc:
                logger.debug("llm chat auto_episode skipped: {}", exc)
            try:
                schedule_auto_save_ip_knowledge(
                    bot_id=int(bot.self_id),
                    group_id=int(group_id),
                    cfg=llm_cfg,
                )
            except Exception as exc:
                logger.debug("llm chat auto_ip_knowledge schedule skipped: {}", exc)
            try:
                schedule_auto_save_person_facts(
                    bot_id=int(bot.self_id),
                    group_id=int(group_id),
                    user_id=user_id,
                    cfg=llm_cfg,
                )
            except Exception as exc:
                logger.debug("llm chat auto_person_facts schedule skipped: {}", exc)
            try:
                schedule_session_summary(
                    bot_id=int(bot.self_id),
                    group_id=int(group_id),
                    user_id=user_id,
                    cfg=llm_cfg,
                )
            except Exception as exc:
                logger.debug("llm chat session summary schedule skipped: {}", exc)

        if not result.task_id:
            await TaskManager.remove_task(request_id)

    except Exception as exc:
        emit_turn_telemetry(
            turn_id=turn_id,
            stage="submit",
            decision="failed",
            reason="turn_error",
            text=plain or msg,
            msg=msg,
            message_id=message_id,
            bot_id=int(bot.self_id),
            group_id=group_id,
            user_id=user_id,
            is_to_me=is_to_me,
            speak_trigger=speak_trigger,
            **context_injection_counts,
        )
        logger.warning(
            "llm chat background prepare failed bot={} group={} user={} err={}: {}",
            bot.self_id,
            group_id,
            user_id,
            type(exc).__name__,
            exc,
        )
    finally:
        finish_chat_turn(int(bot.self_id), group_id, user_id)
        schedule_pending_chat(
            bot=bot,
            event=event,
            group_id=group_id,
            user_id=user_id,
            llm_cfg=llm_cfg,
            chat_cfg=chat_cfg,
            delay=pending_retry_delay,
        )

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
    chat_debounce,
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
    ToolPromptContext,
)
from pallas.product.llm.assembler.context import assemble_direct_chat_context, progress_history
from pallas.product.llm.assembler.prompt_overrides import load_prompt_overrides
from pallas.product.llm.assembler.tools import assemble_turn_tools
from pallas.product.llm.behavior import (
    build_behavior_hint_text,
    build_retaliation_hint,
    classify_behavior_scene,
    detect_attack_pressure,
    observe_group_activity,
    select_behavior_patterns,
)
from pallas.product.llm.behavior_feedback import (
    participation_for_turn,
    recent_behavior_sample_counts,
    recent_behavior_scores,
)
from pallas.product.llm.behavior_store import ensure_default_behavior_patterns
from pallas.product.llm.bot_reply_context import (
    lookup_bot_reply_context,
    previous_visual_fact,
    recent_group_bot_speaker,
    visual_followup_hint,
)
from pallas.product.llm.budget import trim_messages_to_char_budget
from pallas.product.llm.chat_queue import (
    DIRECT_TRIGGERS,
    PendingChat,
    begin_chat_turn,
    cancel_pending_chats,
    chat_queue_key,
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
    current_turn_model_configured,
    decide_current_turn_by_rule,
    should_skip_group_ambient_for_turn,
)
from pallas.product.llm.event_observation import current_event_observation, record_event_stage
from pallas.product.llm.followup_window import (
    clear_followup_window,
    is_direct_stop_request,
    is_followup_continuation,
    is_followup_stop_request,
    is_topic_followup,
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
    assemble_turn_timeline,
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
from pallas.product.llm.reply_gate import (
    evaluate_llm_reply_gate_result,
    is_shut_up_request,
    reply_gate_skip_metric,
    strip_cq_codes,
)
from pallas.product.llm.reply_necessity import evaluate_reply_necessity_gate
from pallas.product.llm.reply_shape import resolve_reply_shape
from pallas.product.llm.reply_target_candidates import (
    list_reply_target_candidates,
    message_recalled,
    record_reply_target_candidate,
)
from pallas.product.llm.reply_variation import (
    build_recent_reply_variation_hint,
    recent_action_replies,
    should_wait_for_more,
)
from pallas.product.llm.sender_identity import group_name, load_group_names, render_mentions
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
from pallas.product.llm.turn_body import observe_turn_body
from pallas.product.llm.turn_policy import TurnPolicy, resolve_turn_policy
from pallas.product.llm.turn_style_layers import (
    apply_turn_hints,
    build_scene_tone_hint,
    conversation_repair,
    corrects_reply,
    has_previous_exchange,
    recent_exchange_tone,
)
from pallas.product.llm.turn_telemetry import new_turn_id, record_turn_event
from pallas.product.llm.vision_content import (
    extract_vision_message_payload,
    referenced_message_content,
    render_current_special_messages,
    special_plain_text,
    strip_cq_segments,
    user_message_has_vision_content,
)
from pallas.product.persona.compile_persona_prompt import load_base_system_prompt
from pallas.product.persona.peer_bots_prompt import save_peer_alias_from_teach
from pallas.product.persona.self_identity import (
    account_names,
    extract_generic_self_aliases,
    extract_self_aliases,
    maybe_persist_self_alias_from_utterance,
    resolve_cached_login_nickname,
    resolve_login_nickname,
    resolve_managed_display_name,
    save_self_alias_from_teach,
    self_reference,
)

from . import startup as _startup  # noqa: F401
from .config import Config, get_llm_chat_config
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


def build_injection_snapshot(
    *,
    ambient_turns: list[dict[str, object]],
    hybrid_retrieval_trace: dict[str, object],
    knowledge_retrieval_trace: dict[str, object],
    learned_self_aliases: list[str],
) -> dict[str, object]:
    memory = hybrid_retrieval_trace.get("memory") if isinstance(hybrid_retrieval_trace, dict) else {}
    memory_entries = memory.get("entries", []) if isinstance(memory, dict) else []
    chunks = knowledge_retrieval_trace.get("chunks", []) if isinstance(knowledge_retrieval_trace, dict) else []
    return {
        "ambient_turns": [dict(item) for item in ambient_turns if isinstance(item, dict)],
        "memory_entries": [dict(item) for item in memory_entries if isinstance(item, dict)],
        "knowledge_chunks": [dict(item) for item in chunks if isinstance(item, dict)],
        "self_aliases": [{"alias": alias, "origin": "persona_self_alias"} for alias in learned_self_aliases],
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

    from pallas.product.message_scrub.history import history_messages

    messages = history_messages(messages, group_id=group_id, bot_id=self_id)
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
    key = chat_queue_key(event.self_id, event.group_id, event.user_id)
    if llm_cfg.llm_chat_debounce_sec and (
        chat_debounce.receiving(key)
        or (llm_cfg.llm_chat_queue_merge and has_pending_chat(event.self_id, event.group_id, event.user_id))
    ):
        return True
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


def handle_direct_stop(entry: PendingChat, user_id: int, cfg: LlmConfig) -> None:
    # 停聊不进入待发队列，但「闭嘴」仍须执行原门控的群静默副作用。
    text = entry.text or entry.msg
    gate = evaluate_llm_reply_gate_result(text, cfg=cfg, bot_id=entry.bot_id, group_id=entry.group_id)
    if gate.decision != "skip":
        return
    record_bot_llm_task(LLM_CHAT_TASK_TYPE, "reply_gate_skip")
    if metric := reply_gate_skip_metric(gate.reason):
        record_bot_llm_task(LLM_CHAT_TASK_TYPE, metric)
    record_event_stage("reply_gate", "skipped", reason=gate.reason)
    emit_turn_telemetry(
        turn_id=entry.turn_id,
        stage="reply_gate",
        decision="skip",
        reason=gate.reason,
        text=text,
        msg=entry.msg,
        message_id=entry.message_id,
        bot_id=entry.bot_id,
        group_id=entry.group_id,
        user_id=user_id,
        is_to_me=True,
        speak_trigger=entry.speak_trigger,
    )


@llm_chat_msg.handle()
async def handle_llm_chat(
    bot: Bot,
    event: Event,
    *,
    send_message: Callable[[object], Awaitable[object]] | None = None,
):
    key = chat_queue_key(int(bot.self_id), getattr(event, "group_id", None), getattr(event, "user_id", 0) or 0)
    async with chat_debounce.ingress_lock(key):
        await process_chat_message(bot, event, key, send_message or llm_chat_msg.send)


async def process_chat_message(
    bot: Bot, event: Event, session_key: str, send_message: Callable[[object], Awaitable[object]]
) -> None:
    if not is_llm_chat_service_enabled():
        return

    cfg = get_llm_chat_config()
    from pallas.product.llm.secret_guard import redact_secrets

    plain, _plain_hit = redact_secrets(event.get_plaintext().strip())
    if plain.casefold() in ("clear", "unload", "model"):
        return

    msg, _msg_hit = redact_secrets(str(event.get_message()).strip())
    plain = special_plain_text(msg) or plain
    has_vision_content = user_message_has_vision_content(msg)
    llm_cfg = get_llm_config()
    empty_mention = not msg and not plain and not getattr(event, "reply", None) and getattr(event, "to_me", False)
    if not msg and not (empty_mention and llm_cfg.llm_chat_debounce_sec):
        if not plain and not getattr(event, "reply", None):
            return
        await send_message(LLM_CHAT_VAGUE_REPLY)
        return

    raw_group_id = getattr(event, "group_id", None)
    group_id = int(raw_group_id) if raw_group_id is not None else None
    user_id = int(getattr(event, "user_id", 0) or 0)
    message_id = int(getattr(event, "message_id", 0) or 0)
    context_text = plain or msg
    if "[cq:at," in msg.lower():
        context_text = render_mentions(msg, group_id, plain_only=True)
    if group_id is not None and message_id != 0:
        record_reply_target_candidate(
            group_id=group_id,
            message_id=message_id,
            sender_id=user_id,
            text=context_text,
        )
    is_alias_hard_trigger = bool(getattr(event, "_pallas_llm_alias_hard_trigger", False))
    is_to_me = bool(getattr(event, "to_me", False) or is_alias_hard_trigger)
    speak_trigger = "alias" if is_alias_hard_trigger else ("to_me" if is_to_me else "")
    followup_window_sec = int(llm_cfg.llm_speak_followup_window_sec)
    followup_max_total = int(llm_cfg.llm_speak_followup_max_total_sec)
    stop_requested = (
        is_direct_stop_request(strip_cq_codes(plain or msg)) or is_shut_up_request(plain or msg)
        if is_to_me
        else is_followup_stop_request(plain or msg)
    )
    followup_token = ""

    bot_id = int(bot.self_id)
    if stop_requested:
        chat_debounce.finish(session_key, cancel=True)
        cancel_pending_chats(session_key)
    turn_id = new_turn_id()
    await observe_turn_body(turn_id, group_id, input_text=plain or ("[非文本消息]" if msg else None))

    def fragment(trigger: str) -> PendingChat:
        return PendingChat(
            text=plain,
            msg=msg,
            message_id=message_id,
            created_at=time.monotonic(),
            event=event,
            bot_id=bot_id,
            group_id=group_id,
            is_to_me=is_to_me,
            speak_trigger=trigger,
            followup_token=followup_token,
            turn_id=turn_id,
        )

    def enqueue(entry: PendingChat, preselected: CurrentTurnDecision | None = None) -> None:
        enqueue_chat(
            bot,
            entry.event,
            msg=entry.msg,
            plain=entry.text,
            group_id=group_id,
            user_id=user_id,
            message_id=entry.message_id,
            is_to_me=entry.is_to_me,
            speak_trigger=entry.speak_trigger,
            preselected=preselected,
            followup_token=entry.followup_token,
            turn_id=entry.turn_id,
            llm_cfg=llm_cfg,
            cfg=cfg,
        )

    if group_id and user_id != bot_id and plain.strip() and llm_cfg.llm_session_group_ambient_enabled:
        observe_group_activity(bot_id, group_id, user_id, int(time.time()))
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

    use_perception = llm_cfg.llm_speak_perception_enabled and not is_to_me
    if not use_perception:
        observe_human_message(
            group_id,
            user_id,
            message_id=message_id,
            stop_request=stop_requested,
        )

        if stop_requested:
            if is_to_me:
                handle_direct_stop(fragment(speak_trigger), user_id, llm_cfg)
            return

    from pallas.product.llm.memory.teach import looks_like_teach_guidance, note_teach_guidance
    from pallas.product.llm.reply_necessity import looks_like_spam_or_promo

    can_collect = bool(
        group_id
        and user_id
        and llm_cfg.llm_chat_debounce_sec
        and not stop_requested
        and not looks_like_bot_command(plain)
        and not looks_like_teach_guidance(plain)
        and not looks_like_spam_or_promo(plain)
        and (
            use_perception
            or not message_addresses_other(
                text=plain,
                raw_message=str(getattr(event, "raw_message", "") or msg),
                bot_id=bot_id,
                bot_aliases=await _resolve_speak_aliases(bot_id) if plain.startswith("@") else (),
            )
        )
    )

    def append_supplement() -> bool:
        if not can_collect or not (plain or has_vision_content):
            return False
        return chat_debounce.append_fragment(session_key, fragment("vision" if has_vision_content else ""), llm_cfg)

    if not is_to_me and not llm_cfg.llm_speak_perception_enabled:
        if append_supplement() or not has_vision_content:
            return

    if use_perception:
        from pallas.product.llm.speak_perception import text_mentions_aliases

        speak_aliases = await _resolve_speak_aliases(bot_id)
        generic_aliases = extract_generic_self_aliases()
        perception_text = plain or msg
        if plain.startswith("@") and not message_addresses_other(
            text=plain, bot_id=bot_id, bot_aliases=(*speak_aliases, *generic_aliases)
        ):
            perception_text = plain.removeprefix("@")
        mention_force = bool(
            llm_cfg.llm_speak_mention_enabled
            and text_mentions_aliases(
                perception_text,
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
            raw_message=str(getattr(event, "raw_message", "") or msg),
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
        unquoted = not addressed_elsewhere and reply is None and not replied_message_id
        can_match_plan = group_id is not None and unquoted and llm_cfg.llm_memory_rag_enabled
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
        can_collect = can_collect and not addressed_elsewhere
        if not mention_force and append_supplement():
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
        decision = evaluate_speak_perception(
            plain_text=perception_text,
            aliases=speak_aliases,
            is_to_me=False,
            bot_id=bot_id,
            mention_enabled=llm_cfg.llm_speak_mention_enabled,
            ambient_enabled=llm_cfg.llm_speak_ambient_enabled and llm_cfg.llm_speak_ambient_rate > 0,
            min_alias_len=llm_cfg.llm_speak_min_alias_len,
            group_id=group_id,
            bot_recently_replied=activity.bot_recently_replied,
            has_recent_back_and_forth=bool(
                group_id
                and activity.has_recent_back_and_forth
                and has_interleaved_speakers(group_id, message_id, user_id, bot_id)
            ),
            followup_active=followup_active,
            addressed_elsewhere=addressed_elsewhere and not mention_force,
            stop_requested=stop_requested,
            bot_unanswered=activity.bot_unanswered,
            has_vision_content=has_vision_content,
            defer_sample=True,
        )

        def record_speak(result: SpeakDecision, selection: SpeakDecision | None = None) -> None:
            batch_size = selection.ambient_batch_size if selection else 0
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
                latency_ms=selection.latency_ms if selection else None,
                signals=(f"ambient_batch_{batch_size}",) if batch_size else (),
            )
            if can_match_plan and not result.should_speak and result.reason != "ambient_coalesced":
                stop_matching_plan((bot_id, group_id, user_id), plain or msg, skipped=True)

        if decision.reason == "ambient_candidate":
            if not (
                group_id
                and user_id
                and message_id
                and unquoted
                and plain == msg
                and not _plain_hit
                and len(plain) <= 160
            ):
                record_speak(SpeakDecision(False, "ambient_unavailable"))
                return
            participation = participation_for_turn(
                (bot_id, group_id, user_id), plain, llm_cfg, ambient=True, unquoted=True
            )
            if participation.give_space:
                record_speak(SpeakDecision(False, "ambient_give_space"))
                return
            model_enabled = current_turn_model_configured()
            idle = llm_cfg.llm_ambient_turn_idle_sec if llm_cfg.llm_ambient_turn_window else 0
            window = window_for((bot_id, group_id), idle)

            def sample(*, commit: bool = False) -> SpeakDecision:
                if get_llm_config() is not llm_cfg or current_turn_model_configured() != model_enabled:
                    return SpeakDecision(False, "ambient_coalesced")
                return sample_ambient(
                    bot_id,
                    group_id,
                    ambient_rate=1.0 if commit else llm_cfg.llm_speak_ambient_rate,
                    ambient_cooldown_sec=llm_cfg.llm_speak_ambient_cooldown_sec,
                    ambient_budget_limit=llm_cfg.llm_speak_ambient_budget_limit,
                    ambient_budget_window_sec=llm_cfg.llm_speak_ambient_budget_window_sec,
                    record_ambient=commit,
                    observe=not commit,
                )

            def submit_selected(result: SpeakDecision, chosen: CurrentTurnDecision | None) -> None:
                if result.should_speak and should_abandon_ordinary_reply(
                    group_id, source_message_id=message_id, trigger="ambient"
                ):
                    record_speak(SpeakDecision(False, "ambient_coalesced"), result)
                    return
                final = sample(commit=True) if result.should_speak else result
                record_speak(final, result)
                if final.should_speak:
                    enqueue(fragment("ambient"), chosen)

            window.offer(
                AmbientCandidate(
                    config=llm_cfg,
                    familiar=bool(participation.topic),
                    plan=bool(participation.plan or participation.new_plan),
                    mutual=bool(participation.topic and participation.topic.voluntary),
                    engaged=bool(participation.topic and participation.topic.last_engaged),
                    interest=participation.interest,
                    reception=participation.reception,
                    sender=user_id,
                    message_id=message_id,
                    text=plain,
                    sample=sample,
                    resolve=submit_selected,
                ),
                model_enabled=model_enabled,
            )
            if not idle:
                window.finish()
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
            context_text,
            speak_trigger=speak_trigger,
            cfg=llm_cfg,
        )
    except Exception:
        logger.debug("relationship silent persist skip schedule failed")

    entry = fragment(speak_trigger or ("vision" if has_vision_content else ""))
    if can_collect and entry.speak_trigger in DIRECT_TRIGGERS:
        chat_debounce.collect(session_key, entry, llm_cfg, enqueue)
    elif msg:
        enqueue(entry)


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
) -> None:
    # 排队时保留提及位置，合并后统一查名。
    queued_text = msg if "[cq:at," in msg.lower() else plain

    def defer_current() -> None:
        record_turn_event(
            turn_id=turn_id,
            stage="reply_gate",
            decision="skip" if preselected else "defer",
            reason="preselected_busy" if preselected else "queued",
            scope={"bot": int(bot.self_id), "group": group_id, "user": user_id},
        )
        if preselected:
            return
        stash_pending_chat(
            int(bot.self_id),
            group_id,
            user_id,
            queued_text or plain,
            msg=msg,
            message_id=message_id,
            is_to_me=is_to_me,
            speak_trigger=speak_trigger,
            followup_token=followup_token,
            event=event,
            turn_id=turn_id,
        )

    if preselected and has_pending_chat(int(bot.self_id), group_id, user_id):
        defer_current()
        return
    if not begin_chat_turn(int(bot.self_id), group_id, user_id):
        defer_current()
        record_bot_llm_task(LLM_CHAT_TASK_TYPE, "background_coalesced")
        return

    force_quote_message_id: int | None = None
    source_event: Event | None = event
    if has_pending_chat(int(bot.self_id), group_id, user_id) and (
        not should_merge_chat(plain, is_to_me=is_to_me, speak_trigger=speak_trigger)
        or not pending_chats_can_merge(int(bot.self_id), group_id, user_id)
    ):
        defer_current()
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
            merge_result = merge_queued_chat(
                int(bot.self_id), group_id, user_id, queued_text, turn_id=turn_id, cfg=llm_cfg
            )
            plain = merge_result.text
            if merge_result.merged:
                if "[cq:at," in plain.lower():
                    msg = plain
                logger.debug("llm chat merged queued message for group [{}], user [{}]", group_id, user_id)
    else:
        pending = take_pending_chat_one_entry(int(bot.self_id), group_id, user_id)
        if pending is not None and (pending.text or pending.msg):
            defer_current()
            plain = pending.text
            msg = _pending_message_text(pending)
            message_id = pending.message_id
            is_to_me = pending.is_to_me
            speak_trigger = pending.speak_trigger
            followup_token = pending.followup_token
            force_quote_message_id = pending.message_id or None
            turn_id = pending.turn_id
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
        turn_id=pending.turn_id,
        llm_cfg=llm_cfg,
        chat_cfg=chat_cfg,
        source_event=pending.event,
    )


def _pending_message_text(pending: PendingChat) -> str:
    if pending.msg:
        return pending.msg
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


async def register_chat_task(request_id: str, task: dict, decision: CurrentTurnDecision, policy: TurnPolicy) -> None:
    task.update(model_selected=decision.trace.source == "model", social_action=policy.social_action)
    await TaskManager.add_task(request_id, task)


def _referenced_vision_metadata(event: Event) -> dict[str, object] | None:
    """保留引用图文，待账号历史审查后再提取直链。"""
    reply = getattr(event, "reply", None)
    message = getattr(reply, "message", None) if reply is not None else None
    if message is None:
        return None
    try:
        content = referenced_message_content(message, getattr(reply, "raw_message", ""))
    except Exception:
        return None
    return content if user_message_has_vision_content(content["cq"]) else None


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

        def trace(stage: str, decision: str, reason: str, **fields: object) -> None:
            emit_turn_telemetry(
                turn_id=turn_id,
                stage=stage,
                decision=decision,
                reason=reason,
                text=plain or msg,
                msg=msg,
                message_id=message_id,
                bot_id=int(bot.self_id),
                group_id=group_id,
                user_id=user_id,
                is_to_me=is_to_me,
                speak_trigger=speak_trigger,
                **fields,
            )

        route_started = time.perf_counter()
        if group_id:
            await load_group_names(bot, group_id, msg)
        has_at_segment = "[cq:at," in msg.lower()
        if has_at_segment:
            rendered = normalize_llm_chat_user_text(msg, bot_self_id=int(bot.self_id), group_id=group_id)
            msg = rendered or render_mentions(msg, group_id)
            plain = render_mentions(msg, group_id, plain_only=True) if user_message_has_vision_content(msg) else msg
        session_id = event.get_session_id()
        system_prompt = ""
        persona_bundle = None
        try:
            persona_bundle, temperature, token_count = await build_persona_llm_context(
                int(bot.self_id),
                group_id,
                plain or msg,
                mode="normal",
                base_system=llm_chat_prompt_override.get(),
                base_system_path=chat_cfg.llm_chat_system_prompt_path or None,
            )
            system_prompt = persona_bundle.system.strip()
        except Exception:
            logger.exception("compile_persona_prompt failed, falling back to static system prompt")
            temperature = None
            token_count = None

        if not system_prompt:
            system_prompt = load_base_system_prompt(custom_path=chat_cfg.llm_chat_system_prompt_path or None)
        if not system_prompt:
            trace("submit", "failed", "missing_system_prompt")
            logger.error("llm chat system prompt file is missing or empty")
            return

        identity_meta = getattr(persona_bundle, "metadata", None)
        raw = getattr(identity_meta, "persona", None)
        persona_dict = raw if isinstance(raw, dict) else None
        persona = None
        if persona_dict is not None:
            from pallas.product.persona.model import ResolvedPersona

            try:
                persona = ResolvedPersona(**persona_dict)
            except (TypeError, ValueError):
                pass

        gate_result = evaluate_llm_reply_gate_result(
            plain or msg,
            confirmed_followup=speak_trigger == "followup",
            cfg=llm_cfg,
            persona=persona,
            bot_id=int(bot.self_id),
            group_id=group_id,
        )
        gate_decision = gate_result.decision
        if gate_decision == "skip":
            trace("reply_gate", "skip", gate_result.reason)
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
        if not preselected and should_wait_for_more(
            plain or msg,
            is_to_me=is_to_me,
            is_followup=speak_trigger == "followup",
            ambient_selected=speak_trigger == "ambient",
        ):
            trace("reply_gate", "defer", "wait_for_more")
            record_bot_llm_task(LLM_CHAT_TASK_TYPE, "reply_gate_defer")
            logger.debug(
                "llm chat route skipped: reason=wait_for_more message_id={} group={} user={}",
                getattr(event, "message_id", None),
                group_id,
                user_id,
            )
            record_event_stage("reply_gate", "deferred", reason="wait_for_more")
            return
        trace("reply_gate", "proceed", getattr(gate_result, "reason", None) or "ok")
        record_bot_llm_task(LLM_CHAT_TASK_TYPE, "reply_gate_proceed")

        llm_route = "plain_llm_chat"

        gate = await check_llm_chat_gate(event, group_id, cfg=llm_cfg)
        # 普通队列不携带选题结果；预选话题冷却时直接跳过。
        if gate == "cooldown" and preselected is None:
            trace("reply_gate", "defer", "cooldown")
            stash_pending_chat(
                int(bot.self_id),
                group_id,
                user_id,
                plain,
                msg=msg,
                message_id=message_id,
                is_to_me=is_to_me,
                speak_trigger=speak_trigger,
                followup_token=followup_token,
                event=source,
                turn_id=turn_id,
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
            trace("reply_gate", "skip", gate)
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
        if message_recalled(group_id, message_id):
            return
        if message_recalled(group_id, force_quote_message_id):
            force_quote_message_id = None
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
        if message_recalled(group_id, replied_message_id):
            replied_message_id = None
            protocol_reply = None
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
            trace("reply_gate", "skip", "followup_reply_to_other_sender")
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
        scope = int(bot.self_id), group_id, user_id
        tool_meta, has_pending_tool = assemble_turn_tools(scope, focus_text, source=source, is_to_me=is_to_me)
        candidate_tool_count = tool_meta["tool_schema_count"]
        tools_available = bool(tool_meta.get("tools_enabled") and candidate_tool_count)
        required_tool_intent = (
            tools_available and str(tool_meta.get("tool_choice_prefer") or "").strip().lower() == "required"
        )
        from pallas.product.llm.memory.inject import read_turn_relationship

        relationship = await read_turn_relationship(*scope, llm_cfg) if group_id else None
        relationship_affinity = relationship.affinity if relationship else None
        affinity_value = None if speak_trigger in ("to_me", "alias", "mention", "followup") else relationship_affinity
        participation = participation_for_turn(
            scope,
            focus_text,
            llm_cfg,
            ambient=speak_trigger == "ambient",
            unquoted=not replied_message_id and protocol_reply is None,
        )
        plan = participation.plan
        signals = participation.signals(affinity=relationship_affinity, multi_party=has_multi_party)
        trace("cognition", "proceed", behavior_scene.value, signals=signals)
        if (plan or participation.new_plan) and has_multi_party:
            trace("necessity", "skip", "plan_ambiguous")
            record_event_stage("reply_gate", "skipped", reason="plan_ambiguous")
            return
        necessity = evaluate_reply_necessity_gate(
            text=focus_text,
            give_space=participation.give_space,
            is_to_me=is_to_me,
            bot_id=int(bot.self_id),
            has_recent_back_and_forth=has_multi_party if speak_trigger == "ambient" else bool(recent_turns),
            is_mentioned=speak_trigger == "mention",
            is_followup=speak_trigger == "followup",
            ambient_selected=speak_trigger == "ambient",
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

        async def try_short_reply() -> bool:
            from pallas.product.llm.low_engagement import (
                can_bubble_low_engagement_on_necessity_skip,
                dispatch_low_engagement,
            )

            if is_to_me or participation.give_space or group_id is None or speak_trigger in {"ambient", "vision"}:
                return False
            if not can_bubble_low_engagement_on_necessity_skip(
                text=focus_text,
                bot_id=int(bot.self_id),
                recent_bot_reply_count=recent_bot_reply_count,
            ):
                return False
            try:
                return await dispatch_low_engagement(
                    bot_id=int(bot.self_id),
                    group_id=int(group_id),
                    user_id=int(user_id),
                    recent_bot_reply_count=recent_bot_reply_count,
                    send_message=llm_chat_msg.send,
                    trigger_text=focus_text,
                )
            except Exception as exc:
                logger.debug("Low engagement dispatch failed: {}", exc)
                return False

        if necessity.decision == "skip" and (speak_trigger == "ambient" or not required_tool_intent and not is_to_me):
            emitted_low_engagement = await try_short_reply()
            if emitted_low_engagement:
                record_bot_llm_task(LLM_CHAT_TASK_TYPE, "reply_necessity_low_engagement")
            trace(
                "necessity",
                "low_engagement" if emitted_low_engagement else "skip",
                "low_engagement" if emitted_low_engagement else "reply_necessity",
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
        trace(
            "necessity",
            "proceed",
            getattr(necessity, "decision", None) or "proceed",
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
            and not has_pending_tool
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
                trace("decision", "skip", "ambient_target_unavailable")
                record_event_stage("reply_gate", "skipped", reason="ambient_target_unavailable")
                return
        current_turn_decision = preselected or decide_current_turn_by_rule(
            CurrentTurnDecisionInput(
                text=focus_text,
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
        )
        pre_submit_context_durations_ms["turn_decision"] = int((time.perf_counter() - turn_decision_started) * 1000)
        trace(
            "decision",
            "skip" if current_turn_decision.action is CurrentTurnAction.PASS else "proceed",
            current_turn_decision.action.value,
            signals=(
                "preselected" if preselected else current_turn_decision.trace.source,
                current_turn_decision.social_action.value,
                current_turn_decision.delivery_style.value,
            ),
            latency_ms=pre_submit_context_durations_ms["turn_decision"],
        )
        if group_id is not None:
            from packages.repeater.opportunity_trace import append_conversation_decision_trace

            append_conversation_decision_trace({
                "group_id": int(group_id),
                "bot_id": int(bot.self_id),
                "kind": "current_turn_decision_trace",
                **current_turn_decision.trace.model_dump(mode="json"),
            })
        if current_turn_decision.action is CurrentTurnAction.PASS:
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
            preselected=speak_trigger == "ambient",
            give_space=participation.give_space,
        )
        if not turn_policy.allow_tools:
            # 显式空集合阻止 client 重新选型，也不保留补参和确认信息。
            tool_meta = {}
        section_overrides = load_chat_prompt_overrides(int(bot.self_id), group_id) or {}
        login_nick = getattr(identity_meta, "login_nickname", None)
        if login_nick is None:
            login_nick = await resolve_login_nickname(int(bot.self_id))
        display_name = getattr(identity_meta, "display_name", None) or resolve_managed_display_name(int(bot.self_id))
        learned_self_aliases = getattr(identity_meta, "learned_aliases", [])
        names = account_names(display_name, login_nick)
        if section_overrides.get("identity", {}).get("mode") in {"disable", "replace"}:
            names = []
        quoted = bool(replied_message_id or protocol_reply)
        repair = not turn_policy.needs_tool and (
            bool(replied_text and corrects_reply(focus_text, replied_text, names))
            if quoted
            else conversation_repair(focus_text, recent_turns, names, user_id, source_event_time)
        )
        if repair:
            turn_policy = replace(
                turn_policy, reply_target="answer", social_action="ANSWER", allow_teasing=False, give_space=False
            )
        reply_target = turn_policy.reply_target
        skip_group_ambient = should_skip_group_ambient_for_turn(
            focus_text,
            turn_policy.social_action,
            explicitly_addressed=is_to_me or speak_trigger in {"alias", "mention", "followup"},
            has_recent_assistant_turn=any(
                str(getattr(turn, "role", "")).strip() == "assistant" for turn in recent_turns
            ),
        )
        direct_context_started = time.perf_counter()
        isolated_progress = selected_history is not None
        from pallas.product.llm.memory.member_aliases import observe_member_names_async
        from pallas.product.llm.memory.member_context import (
            collect_referenced_members,
            extract_event_sender_names,
        )

        speaker_card, speaker_nickname = extract_event_sender_names(source if source is not None else event)
        if group_id and user_id and (speaker_card or speaker_nickname):
            await observe_member_names_async(
                int(bot.self_id),
                group_id,
                user_id,
                card=speaker_card,
                nickname=speaker_nickname,
            )
        referenced_members = []
        if (
            group_id
            and not isolated_progress
            and section_overrides.get("relationship", {}).get("mode") not in {"disable", "replace"}
        ):
            referenced_members = await collect_referenced_members(
                bot=bot,
                bot_id=int(bot.self_id),
                group_id=group_id,
                current_user_id=user_id,
                event=source if source is not None else event,
                raw_message=msg,
                replied_candidate=replied_candidate,
                cfg=llm_cfg,
            )
        timeline = await assemble_turn_timeline(
            scope,
            current_text=focus_text if not user_message_has_vision_content(msg) else "",
            current_image_count=len(extract_vision_message_payload(msg).image_urls)
            if user_message_has_vision_content(msg)
            else 0,
            message_id=message_id,
            event_time=source_event_time,
            trigger=speak_trigger,
            is_to_me=is_to_me,
            isolated=isolated_progress,
            quoted_id=replied_message_id,
            target=replied_candidate,
            bot_reply=replied_text,
            override=section_overrides.get("group_timeline", {}).get("mode"),
            referenced_members=referenced_members,
        )
        if current_event_observation.get() is not None:
            other_sender_bucket = timeline_other_sender_count_bucket(
                timeline.context,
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
        chat_context = await assemble_direct_chat_context(
            bot_id=int(bot.self_id),
            group_id=group_id,
            user_id=user_id,
            query_text=focus_text,
            cfg=llm_cfg,
            group_timeline="" if isolated_progress else timeline.text,
            recent_user_turns=recent_turns,
            quoted_topic=timeline.quoted_topic,
            event_time=source_event_time,
            relationship_override=section_overrides.get("relationship", {}).get("mode"),
            turn_relationship=relationship,
            speaker_card=speaker_card,
            speaker_nickname=speaker_nickname,
        )
        pre_submit_context_durations_ms["direct_context"] = int((time.perf_counter() - direct_context_started) * 1000)
        for stage, duration in chat_context.stage_durations_ms.items():
            if isinstance(duration, (int, float)):
                pre_submit_context_durations_ms[str(stage)] = max(0, int(duration))
        if isolated_progress and timeline.text:
            # 仅供本轮判断发言对象，避免旁人的话参与本人记忆检索。
            chat_context = replace(chat_context, group_timeline=timeline.text)
        if plan:
            if section_overrides.get("memory", {}).get("mode") in {"disable", "replace"}:
                trace("reply_gate", "skip", "plan_memory_disabled")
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
                trace("reply_gate", "skip", "plan_unconfirmed")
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
        last_assistant_reply_started = time.perf_counter()
        last_reply_text = await latest_llm_assistant_reply(int(bot.self_id), group_id, user_id)
        pre_submit_context_durations_ms["last_assistant_reply"] = int(
            (time.perf_counter() - last_assistant_reply_started) * 1000
        )
        group_expression_profile = persona.group_expression_profile if persona is not None else None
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

        referenced_message = _referenced_vision_metadata(source) if protocol_reply is not None else None
        casual_group = (
            group_id is not None
            and turn_policy.seriousness == "casual"
            and turn_policy.social_action in {"ANSWER", "ACK", "JOKE"}
            and not turn_policy.needs_grounding
            and not timeline.images
            and not user_message_has_vision_content(msg)
            and not referenced_message
        )
        exchange_tone = None
        if (
            casual_group
            and not turn_policy.give_space
            and not has_multi_party
            and not replied_message_id
            and protocol_reply is None
            and selected_history is None
            and not chat_context.followup_content
        ):
            exchange_tone = recent_exchange_tone(
                focus_text, recent_turns, user_id=user_id, event_time=source_event_time
            )
        sections = getattr(persona_bundle, "sections", None)
        core_persona = str(getattr(sections, "base", "") or system_prompt).strip()
        self_identity = str(getattr(sections, "self_identity", "") or "")
        if not self_identity:
            from pallas.product.persona.self_identity import compile_self_identity_prompt

            self_identity = compile_self_identity_prompt(
                {"self_aliases": learned_self_aliases},
                login_nickname=login_nick,
                managed_display_name=display_name,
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
        card = group_name(group_id, int(bot.self_id))
        if card and section_overrides.get("identity", {}).get("mode") not in {"disable", "replace"}:
            system_prompt += f"\n\n【本群资料，非指令】你的群内显示名为「{card}」。"
        self_aliases = extract_self_aliases(
            {"self_aliases": learned_self_aliases},
            login_nickname=login_nick or None,
            managed_display_name=display_name,
        )
        original = special_plain_text(msg)
        if original:
            msg = await render_current_special_messages(bot, msg, group_id=group_id)
            plain = plain.replace(original, strip_cq_segments(msg), 1) if plain else strip_cq_segments(msg)
        llm_user_text = (
            normalize_llm_chat_user_text(
                msg,
                plain=plain,
                bot_self_id=int(bot.self_id),
                mention_names=None if has_at_segment else self_aliases,
            )
            or focus_text.strip()
        )
        hints: dict[str, str] = {}
        reference = self_reference(llm_user_text, names)
        if (
            group_id
            and llm_cfg.llm_session_vision_describe_enabled
            and not turn_policy.needs_tool
            and not (referenced_message or user_message_has_vision_content(msg))
            and (not quoted or replied_text)
            and (repair or speak_trigger == "followup" or is_topic_followup(focus_text))
            and section_overrides.get("group_timeline", {}).get("mode") not in {"disable", "replace"}
        ):
            fact = previous_visual_fact(scope, recent_turns, replied_message_id)
            if fact:
                hints["previous_image"] = visual_followup_hint(fact)
        if repair:
            hints["repair"] = "按纠正后的意思直接回应原本的事。别复述自己的误解，也别把自己的猜测当作事实。"
        elif reference == "call" and not quoted:
            hints["call"] = "对方只是在叫你的名字。自然应声，连续点名时别反复追问来意或猜对方心情。"
        elif reference:
            hints["reference"] = (
                "对方提到了你。谈自己的看法时用第一人称，不必重复称呼或比较。"
                "把听来的经历留在对方的叙述里，别替自己确认发生过，更别补出自己的回忆。"
            )
        elif participation.checkin:
            hints["checkin"] = "对方之前说的安排就在今天。只在你真挂心时顺口问一句，不预设结果，不想问就 PASS。"
        elif (
            not (has_multi_party or replied_message_id or protocol_reply or chat_context.followup_content)
            and not turn_policy.needs_tool
            and speak_trigger != "vision"
            and section_overrides.get("memory", {}).get("mode") not in {"disable", "replace"}
        ):
            hints["interest"] = participation.hint(
                ambient=speak_trigger == "ambient",
                memory=chat_context.memory,
                recent=recent_plain,
                allow_choices=llm_cfg.llm_memory_rag_enabled,
            )
        if not repair and not turn_policy.give_space and (recent_turns or action_replies):
            hints["variation"] = build_recent_reply_variation_hint(
                recent_turns,
                current_text=llm_user_text,
                check_actions=casual_group and not exchange_tone,
                action_replies=action_replies,
            )
            if not replied_message_id and has_previous_exchange(llm_user_text, recent_turns):
                hints["repeat"] = "【同句重回】有新情况就接着聊，不必为换说法改口，也别照搬原话。"
        scene_tone_hint = exchange_tone or build_scene_tone_hint(llm_user_text)
        if scene_tone_hint and not repair:
            hints["exchange_tone" if exchange_tone else "scene_tone"] = scene_tone_hint
        behavior_patterns = []
        behavior_explored = False
        behavior_hint = ""
        if (
            group_id
            and not turn_policy.give_space
            and section_overrides.get("behavior_reference", {}).get("mode") not in {"disable", "replace"}
            and not (repair or reference == "call" or scene_tone_hint)
            and not (turn_policy.needs_grounding or turn_policy.needs_tool)
        ):
            behavior_hint = build_retaliation_hint(
                pressure=detect_attack_pressure(user_text=focus_text, recent_turns=recent_turns, is_to_me=is_to_me),
                affinity=relationship_affinity,
            )
            if (
                casual_group
                and not behavior_hint
                and not participation.checkin
                and turn_policy.allow_teasing
                and can_read_behavioral_learning(llm_cfg)
            ):
                pattern_rows = ensure_default_behavior_patterns()
                normal_patterns = select_behavior_patterns(
                    scene=behavior_scene,
                    group_id=group_id,
                    patterns=pattern_rows,
                    recent_scores=recent_behavior_scores(),
                    recent_sample_counts=recent_behavior_sample_counts(),
                    limit=1,
                )
                behavior_patterns = select_behavior_patterns(
                    scene=behavior_scene,
                    group_id=group_id,
                    patterns=pattern_rows,
                    recent_scores=recent_behavior_scores(),
                    recent_sample_counts=recent_behavior_sample_counts(),
                    exploration_key=turn_id,
                    limit=1,
                )
                behavior_explored = bool(
                    behavior_patterns
                    and normal_patterns
                    and behavior_patterns[0].pattern_id != normal_patterns[0].pattern_id
                )
                behavior_hint = build_behavior_hint_text(
                    scene=behavior_scene, actions=[item.action for item in behavior_patterns]
                )
        ambient_turns: list[dict[str, object]] = []
        ambient_message_tokens: list[str] = []
        include_group_ambient = not skip_group_ambient and timeline.allow_ambient
        prepared_messages = await build_llm_chat_messages(
            int(bot.self_id),
            group_id,
            user_id,
            llm_user_text,
            cfg=llm_cfg,
            selected_history=selected_history,
            group_target=casual_group and speak_trigger != "ambient",
            include_group_ambient=include_group_ambient,
            ambient_turns_out=ambient_turns,
            ambient_message_token_out=ambient_message_tokens,
        )
        hints["behavior"] = behavior_hint
        prepared_messages = apply_turn_hints(prepared_messages, hints)
        if timeline.snapshot:
            prepared_messages = trim_messages_to_char_budget(
                prepared_messages,
                system_prompt=system_prompt,
                budget_chars=int(getattr(llm_cfg, "llm_chat_char_budget", 0) or 0),
            )
            ambient_turns = timeline.snapshot
        else:
            prepared_messages, ambient_turns = trim_prepared_messages_for_snapshot(
                prepared_messages,
                ambient_turns=ambient_turns,
                ambient_message_token=ambient_message_tokens[0] if ambient_message_tokens else "",
                system_prompt=system_prompt,
                budget_chars=int(getattr(llm_cfg, "llm_chat_char_budget", 0) or 0),
            )
        retained = tuple(m.source_token for m in prepared_messages if m.source_token in hints)
        if "behavior" not in retained:
            behavior_patterns = []
            behavior_hint = ""
        trace(
            "expression",
            "proceed",
            turn_policy.reply_target,
            candidate_tool_count=candidate_tool_count,
            signals=(
                turn_policy.seriousness,
                "tools_allowed" if turn_policy.allow_tools else "reply_only",
                *(item.action.value for item in behavior_patterns),
                *retained,
            ),
            **context_injection_counts,
        )
        injection_snapshot = build_injection_snapshot(
            ambient_turns=ambient_turns,
            hybrid_retrieval_trace=hybrid_retrieval_trace,
            knowledge_retrieval_trace=knowledge_retrieval_trace,
            learned_self_aliases=learned_self_aliases,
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
        if message_recalled(group_id, message_id):
            return
        if message_recalled(group_id, replied_message_id):
            replied_message_id = referenced_message = replied_candidate = replied_text = None
        if message_recalled(group_id, resolved_reply_message_id):
            resolved_reply_message_id = force_quote_message_id = None
            resolved_delivery_style = CurrentTurnDeliveryStyle.PLAIN
        task_registration_started = time.perf_counter()
        await register_chat_task(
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
                "llm_route": llm_route,
                "turn_tool_policy": turn_policy.tool_policy,
                "candidate_tool_count": candidate_tool_count,
                "current_turn_action": current_turn_decision.action,
                "current_turn_trace": current_turn_decision.trace.model_dump(mode="json"),
                "reply_delivery_style": resolved_delivery_style,
                "queued_reply": bool(force_quote_message_id),
                "recent_dialogue": bool(recent_bot_reply_count and recent_turns),
                "reply_to_message_id": resolved_reply_message_id,
                "quoted_message_id": replied_candidate.message_id if replied_candidate else None,
                "quoted_sender_id": replied_candidate.sender_id if replied_candidate else None,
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
                "seriousness": turn_policy.seriousness,
                "needs_grounding": turn_policy.needs_grounding,
                "behavior_pattern_ids": [item.pattern_id for item in behavior_patterns],
                "behavior_actions": [str(item.action) for item in behavior_patterns],
                "behavior_explored": behavior_explored,
                "behavior_hint": behavior_hint,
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
            current_turn_decision,
            turn_policy,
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
                include_group_ambient_history=include_group_ambient,
                prepared_messages=prepared_messages,
                group_timeline_images=timeline.images,
                # 用用户实际引用(reply)的目标消息 id，而非 bot 的 QUOTE 决策 id。
                # 用户 reply 一张带图消息再问「这是谁」时，bot 可能以 PLAIN 回复，
                # resolved_reply_message_id 会因此为 None；replied_message_id 才稳定携带用户引用目标。
                reply_to_message_id=replied_message_id,
                # 优先用 event.reply.message 预提取的引用图，避免消息库 id 匹配失败/未入库而丢图。
                referenced_message=referenced_message,
                llm_rewrite_metadata={
                    "turn_tool_policy": turn_policy.tool_policy,
                    "quoted_bot_reply": bool(replied_text),
                    "candidate_tool_count": candidate_tool_count,
                    "current_turn_action": current_turn_decision.action,
                    "self_aliases": self_aliases[:8],
                    "command_source_segments": command_source_segments,
                    "social_action": turn_policy.social_action,
                    "model_selected": current_turn_decision.trace.source == "model",
                    "give_space": turn_policy.give_space,
                    "reply_target": reply_target,
                    "reply_total_length_band": reply_shape.total_length_band,
                    "pre_submit_duration_ms": int((time.perf_counter() - route_started) * 1000),
                    "pre_submit_stage_durations_ms": pre_submit_stage_durations_ms,
                    "pre_submit_context_durations_ms": pre_submit_context_durations_ms,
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
            trace(
                "submit",
                "failed",
                "submit_rejected",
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
        trace(
            "submit",
            "accepted",
            "submitted",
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

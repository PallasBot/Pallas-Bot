from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from pallas.product.llm.turn_telemetry import build_turn_event


def _event(text: str, *, to_me: bool = False, group_id: int | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        to_me=to_me,
        self_id="10001",
        group_id=group_id,
        user_id=30003,
        message_id=40004,
        reply=None,
        raw_message=text,
        get_plaintext=lambda: text,
        get_message=lambda: text,
        get_session_id=lambda: "group_20002_30003",
    )


def _llm_config(**overrides: object) -> SimpleNamespace:
    values = {
        "llm_chat_enabled": True,
        "llm_chat_cooldown_sec": 3,
        "llm_chat_queue_merge": False,
        "llm_memory_rag_enabled": False,
        "llm_relationship_notes_enabled": False,
        "llm_speak_followup_enabled": False,
        "llm_speak_followup_window_sec": 45,
        "llm_speak_followup_max_total_sec": 180,
        "llm_speak_perception_enabled": False,
        "llm_speak_mention_enabled": False,
        "llm_speak_min_alias_len": 2,
        "llm_speak_ambient_enabled": False,
        "llm_speak_ambient_rate": 0.0,
        "llm_speak_ambient_min_score": 0,
        "llm_speak_ambient_cooldown_sec": 0,
        "llm_speak_ambient_budget_limit": 0,
        "llm_speak_ambient_budget_window_sec": 900,
        "llm_chat_system_prompt_path": "",
        "llm_chat_min_priority": 40,
        "llm_current_turn_decision_enabled": False,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _capture_events(events: list[dict[str, object]]):
    def capture(**fields: object) -> None:
        events.append(build_turn_event(hash_key=b"test-telemetry-key", **fields))

    return capture


def _install_common_handle_stubs(monkeypatch: pytest.MonkeyPatch, mod) -> None:
    monkeypatch.setattr(mod, "is_llm_chat_service_enabled", lambda: True)
    monkeypatch.setattr(mod, "get_llm_chat_config", lambda: _llm_config())
    monkeypatch.setattr(mod, "get_llm_config", lambda: _llm_config())
    monkeypatch.setattr(mod, "parse_memory_teach", lambda _text: None)
    monkeypatch.setattr(mod, "parse_relationship_teach", lambda _text: None)
    monkeypatch.setattr(mod, "save_self_alias_from_teach", AsyncMock(return_value=False))
    monkeypatch.setattr(mod, "save_peer_alias_from_teach", AsyncMock(return_value=False))
    monkeypatch.setattr(mod, "maybe_persist_self_alias_from_utterance", AsyncMock(return_value=False))
    monkeypatch.setattr(mod, "schedule_persist_relationship_from_utterance", lambda *args, **kwargs: None)
    monkeypatch.setattr(mod, "begin_chat_turn", lambda *args: True)


@pytest.mark.asyncio
async def test_handle_emits_ingress_before_prepare_with_privacy_safe_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from packages.llm_chat import chat_message as mod

    _install_common_handle_stubs(monkeypatch, mod)
    captured: list[object] = []

    def fake_create_task(coro, *, name=None):
        captured.append(coro)
        return SimpleNamespace(add_done_callback=lambda _callback: None)

    events: list[dict[str, object]] = []
    monkeypatch.setattr(mod.asyncio, "create_task", fake_create_task)
    monkeypatch.setattr(mod, "record_turn_event", _capture_events(events))
    bot = SimpleNamespace(self_id="10001")

    await mod.handle_llm_chat(bot, _event("在吗", to_me=True, group_id=20002))

    assert captured
    ingress = next(event for event in events if event["stage"] == "ingress")
    assert ingress["decision"] == "accepted"
    assert ingress["is_to_me"] is True
    assert ingress["turn_id"]
    assert "text" not in ingress
    assert all(event["turn_id"] == ingress["turn_id"] for event in events)
    for coro in captured:
        coro.close()


@pytest.mark.asyncio
async def test_handle_emits_speak_proceed_for_direct_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from packages.llm_chat import chat_message as mod

    _install_common_handle_stubs(monkeypatch, mod)
    captured: list[object] = []

    def fake_create_task(coro, *, name=None):
        captured.append(coro)
        return SimpleNamespace(add_done_callback=lambda _callback: None)

    events: list[dict[str, object]] = []
    monkeypatch.setattr(mod.asyncio, "create_task", fake_create_task)
    monkeypatch.setattr(mod, "record_turn_event", _capture_events(events))

    await mod.handle_llm_chat(SimpleNamespace(self_id="10001"), _event("在吗", to_me=True, group_id=20002))

    ingress = next(event for event in events if event["stage"] == "ingress")
    speak = next(event for event in events if event["stage"] == "speak")
    assert speak["decision"] == "proceed"
    assert speak["reason"] == "to_me"
    assert speak["turn_id"] == ingress["turn_id"]
    assert speak["is_to_me"] is True
    for coro in captured:
        coro.close()


@pytest.mark.asyncio
async def test_handle_emits_speak_skip_for_ambient_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from packages.llm_chat import chat_message as mod

    _install_common_handle_stubs(monkeypatch, mod)
    monkeypatch.setattr(mod, "_resolve_speak_aliases", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        "pallas.product.llm.ambient_turn_window.note_ambient_turn_and_should_flush",
        lambda **kwargs: (True, None),
    )
    monkeypatch.setattr(
        "pallas.product.llm.speak_perception.text_mentions_aliases",
        lambda *args, **kwargs: False,
    )
    monkeypatch.setattr(
        mod,
        "get_llm_config",
        lambda: _llm_config(
            llm_speak_perception_enabled=True,
            llm_speak_ambient_enabled=True,
        ),
    )
    monkeypatch.setattr(
        mod,
        "evaluate_speak_perception",
        lambda **kwargs: SimpleNamespace(should_speak=False, reason="ambient_probability", score=3),
    )
    events: list[dict[str, object]] = []
    monkeypatch.setattr(mod, "record_turn_event", _capture_events(events))

    await mod.handle_llm_chat(SimpleNamespace(self_id="10001"), _event("哈哈", group_id=20002))

    ingress = next(event for event in events if event["stage"] == "ingress")
    speak = next(event for event in events if event["stage"] == "speak")
    assert speak["decision"] == "skip"
    assert speak["reason"] == "ambient_probability"
    assert speak["turn_id"] == ingress["turn_id"]
    assert speak["shape"] == ingress["shape"]
    assert "text" not in speak


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "expected_evaluated"),
    [
        ("漂亮牛牛", ["普通聊天"]),
        ("牛牛放一首歌", ["普通聊天", "牛牛放一首歌"]),
    ],
)
async def test_handle_only_forces_ambient_flush_for_standalone_generic_alias(
    monkeypatch: pytest.MonkeyPatch,
    text: str,
    expected_evaluated: list[str],
) -> None:
    from packages.llm_chat import chat_message as mod
    from pallas.product.llm import ambient_turn_window

    _install_common_handle_stubs(monkeypatch, mod)
    monkeypatch.setattr(
        mod,
        "get_llm_config",
        lambda: _llm_config(
            llm_speak_perception_enabled=True,
            llm_speak_mention_enabled=True,
            llm_speak_ambient_enabled=False,
        ),
    )
    monkeypatch.setattr(mod, "_resolve_speak_aliases", AsyncMock(return_value=["牛牛"]))
    monkeypatch.setattr(ambient_turn_window, "_BUFFERS", {})
    monkeypatch.setattr(ambient_turn_window, "ambient_turn_window_enabled", lambda: True)
    monkeypatch.setattr(ambient_turn_window, "ambient_turn_idle_sec", lambda: 10.0)
    monkeypatch.setattr(mod, "record_turn_event", lambda **_fields: None)
    monkeypatch.setattr(mod, "record_bot_llm_task", lambda *_args: None)
    monkeypatch.setattr(
        "pallas.product.persona.loader.resolve_persona",
        AsyncMock(return_value=SimpleNamespace(speak_bias=1.0)),
    )
    evaluated_texts: list[str] = []

    def evaluate(**kwargs: object) -> SimpleNamespace:
        evaluated_texts.append(str(kwargs["plain_text"]))
        return SimpleNamespace(should_speak=False, reason="ambient_off", score=0)

    monkeypatch.setattr(mod, "evaluate_speak_perception", evaluate)
    bot = SimpleNamespace(self_id="10001")

    await mod.handle_llm_chat(bot, _event("普通聊天", group_id=20002))
    await mod.handle_llm_chat(bot, _event(text, group_id=20002))

    assert evaluated_texts == expected_evaluated


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["current", "deferred_with_event", "deferred_without_event"])
async def test_handle_passes_reply_context_for_current_or_deferred_message(
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    from packages.llm_chat import chat_message as mod

    _install_common_handle_stubs(monkeypatch, mod)
    current_event = _event("later message", group_id=20002)
    current_event.raw_message = "[CQ:reply,id=900]later message"
    deferred_event = _event("earlier message", group_id=20002)
    deferred_event.raw_message = "[CQ:reply,id=800]earlier message"
    is_deferred = path != "current"
    pending_event = deferred_event if path == "deferred_with_event" else None
    pending = SimpleNamespace(
        text="earlier message",
        message_id=700,
        is_to_me=False,
        speak_trigger="ambient",
        event=pending_event,
    )
    prepare = AsyncMock()
    monkeypatch.setattr(mod, "prepare_and_submit_llm_chat_turn", prepare)
    monkeypatch.setattr(mod, "record_turn_event", lambda **_fields: None)
    monkeypatch.setattr(mod, "record_bot_llm_task", lambda *_args: None)
    monkeypatch.setattr(mod, "record_reply_target_candidate", lambda **_kwargs: None)
    monkeypatch.setattr(mod, "stash_pending_chat", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(mod, "finish_chat_turn", lambda *_args: None)
    monkeypatch.setattr(mod, "has_pending_chat", lambda *_args: is_deferred)
    monkeypatch.setattr(mod, "should_merge_chat", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(mod, "pending_chats_can_merge", lambda *_args: True)
    monkeypatch.setattr(mod, "take_pending_chat_one_entry", lambda *_args: pending if is_deferred else None)

    def discard_task(coro, *, name=None):
        coro.close()
        return SimpleNamespace(add_done_callback=lambda _callback: None)

    monkeypatch.setattr(mod.asyncio, "create_task", discard_task)

    await mod.handle_llm_chat(SimpleNamespace(self_id="10001"), current_event)

    kwargs = prepare.call_args.kwargs
    expected_reply_event = current_event if path == "current" else pending_event
    assert kwargs["source_event"] is expected_reply_event
    assert "reply_context_event" not in kwargs
    assert kwargs["force_quote_message_id"] == (700 if is_deferred else None)


@pytest.mark.asyncio
async def test_run_pending_chat_turn_keeps_missing_reply_context_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from packages.llm_chat import chat_message as mod

    prepare = AsyncMock()
    monkeypatch.setattr(mod, "prepare_and_submit_llm_chat_turn", prepare)
    current_event = _event("later message", group_id=20002)
    current_event.raw_message = "[CQ:reply,id=900]later message"
    pending = SimpleNamespace(
        text="earlier message",
        message_id=700,
        is_to_me=False,
        speak_trigger="ambient",
        event=None,
    )

    await mod.run_pending_chat_turn(
        pending=pending,
        bot=SimpleNamespace(self_id="10001"),
        event=current_event,
        group_id=20002,
        user_id=30003,
        llm_cfg=_llm_config(),
        chat_cfg=SimpleNamespace(llm_chat_system_prompt_path=""),
    )

    kwargs = prepare.await_args.kwargs
    assert kwargs["event"] is current_event
    assert kwargs["msg"] == "earlier message"
    assert kwargs["plain"] == "earlier message"
    assert kwargs["message_id"] == 700
    assert kwargs["source_event"] is None
    assert "reply_context_event" not in kwargs


@pytest.mark.asyncio
async def test_prepare_cooldown_retry_keeps_missing_source_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    from packages.llm_chat import chat_message as mod

    current_event = _event("later message", group_id=20002)
    current_event.raw_message = "[CQ:reply,id=900]later message"
    stashed: list[dict[str, object]] = []
    monkeypatch.setattr(mod, "record_turn_event", lambda **_fields: None)
    monkeypatch.setattr(mod, "record_bot_llm_task", lambda *_args: None)
    monkeypatch.setattr(
        mod,
        "build_persona_llm_context",
        AsyncMock(return_value=(SimpleNamespace(system="sys", metadata=SimpleNamespace(persona={})), None, None)),
    )
    monkeypatch.setattr(
        mod,
        "evaluate_llm_reply_gate_result",
        lambda *_args, **_kwargs: SimpleNamespace(decision="proceed"),
    )
    monkeypatch.setattr(mod, "should_wait_for_more", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(mod, "check_llm_chat_gate", AsyncMock(return_value="cooldown"))
    monkeypatch.setattr(mod, "stash_pending_chat", lambda *_args, **kwargs: stashed.append(kwargs))
    monkeypatch.setattr(mod, "finish_chat_turn", lambda *_args: None)
    monkeypatch.setattr(mod, "schedule_pending_chat", lambda **_kwargs: None)

    await mod.prepare_and_submit_llm_chat_turn(
        bot=SimpleNamespace(self_id="10001"),
        event=current_event,
        msg="earlier message",
        plain="earlier message",
        group_id=20002,
        user_id=30003,
        message_id=700,
        is_to_me=False,
        speak_trigger="ambient",
        llm_cfg=_llm_config(),
        chat_cfg=SimpleNamespace(llm_chat_system_prompt_path=""),
        source_event=None,
    )

    assert len(stashed) == 1
    assert stashed[0]["event"] is None
    assert stashed[0]["message_id"] == 700


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source_kind", "expected_time", "expected_topic"),
    [("pending", 100, "下周考试"), ("other", 100, ""), ("missing", None, None), ("untimed", None, None)],
)
@pytest.mark.parametrize("timeline_fails", [False, True], ids=["timeline-empty", "query-failed"])
async def test_prepare_uses_only_source_event_time_for_group_timeline(
    monkeypatch: pytest.MonkeyPatch,
    source_kind: str,
    expected_time: int | None,
    expected_topic: str | None,
    timeline_fails: bool,
) -> None:
    from packages.llm_chat import chat_message as mod
    from pallas.product.llm.current_turn_decision import ReplyTargetCandidate
    from pallas.product.llm.event_observation import current_event_observation

    event = SimpleNamespace(
        time=200,
        raw_message="earlier message",
        get_session_id=lambda: "group_20002_30003",
    )
    source_event = (
        SimpleNamespace(time=100, raw_message="[CQ:reply,id=900]然后呢")
        if source_kind in {"pending", "other"}
        else None
        if source_kind == "missing"
        else SimpleNamespace()
    )
    timeline = (
        AsyncMock(side_effect=RuntimeError("timeline query failed"))
        if timeline_fails
        else AsyncMock(return_value=SimpleNamespace(text="", images=(), snapshot_sources=()))
    )
    monkeypatch.setattr(mod, "record_turn_event", lambda **_fields: None)
    monkeypatch.setattr(mod, "record_bot_llm_task", lambda *_args: None)
    monkeypatch.setattr(
        mod,
        "build_persona_llm_context",
        AsyncMock(return_value=(SimpleNamespace(system="sys", metadata=SimpleNamespace(persona={})), None, None)),
    )
    monkeypatch.setattr(mod, "get_system_prompt", lambda: "sys")
    monkeypatch.setattr(
        mod,
        "evaluate_llm_reply_gate_result",
        lambda *_args, **_kwargs: SimpleNamespace(decision="proceed", reason="ok"),
    )
    monkeypatch.setattr(mod, "should_wait_for_more", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(mod, "check_llm_chat_gate", AsyncMock(return_value=None))
    monkeypatch.setattr(mod, "list_user_llm_messages", AsyncMock(return_value=[]))
    monkeypatch.setattr(mod, "load_recent_bot_plain_replies", AsyncMock(return_value=[]))
    monkeypatch.setattr(mod, "classify_behavior_scene", lambda **_kwargs: "normal")
    monkeypatch.setattr(mod, "behavior_scene_to_conversation_scene", lambda _scene: "normal")
    monkeypatch.setattr(
        mod,
        "assemble_tool_bundle",
        lambda **_kwargs: {"tools_enabled": False, "tool_schemas": []},
    )
    monkeypatch.setattr(mod.ConversationContext, "for_direct_chat", lambda **_kwargs: SimpleNamespace())
    monkeypatch.setattr(
        mod,
        "evaluate_reply_necessity_gate",
        lambda **_kwargs: SimpleNamespace(
            decision="proceed",
            score=0,
            detail="",
        ),
    )
    monkeypatch.setattr(
        mod,
        "decide_current_turn_with_model",
        AsyncMock(
            return_value=SimpleNamespace(
                action=mod.CurrentTurnAction.REPLY,
                social_action="ACK",
                delivery_style=mod.CurrentTurnDeliveryStyle.PLAIN,
                reply_message_id=None,
                trace=SimpleNamespace(model_dump=lambda **_kwargs: {}),
            )
        ),
    )
    monkeypatch.setattr(mod, "resolve_turn_policy", lambda *_args, **_kwargs: SimpleNamespace(reply_target=None))
    monkeypatch.setattr(mod, "should_read_persistent_memory_for_turn", lambda *_args: True)
    monkeypatch.setattr(mod, "should_include_recent_pair_for_turn", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(mod, "build_recent_group_timeline_context", timeline)
    quoted = ReplyTargetCandidate(message_id=900, sender_id=30004 if source_kind == "other" else 30003, text="下周考试")
    monkeypatch.setattr(mod, "list_reply_target_candidates", lambda **_kwargs: [quoted])
    monkeypatch.setattr(mod, "lookup_bot_reply_context", lambda **_kwargs: None)
    monkeypatch.setattr(
        "pallas.product.llm.repeater_semantic_style.resolve_cached_semantic_style",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr("pallas.product.llm.semantic_style_experiment.semantic_style_bucket", lambda *_args: 0)
    monkeypatch.setattr(
        "pallas.product.llm.memory.relationship_store.retrieve_relationship_profile",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "packages.repeater.opportunity_trace.append_conversation_decision_trace",
        lambda _trace: None,
    )

    stop_after_timeline = AsyncMock(side_effect=RuntimeError("stop after timeline"))
    monkeypatch.setattr(mod, "assemble_direct_chat_context", stop_after_timeline)

    observation = SimpleNamespace(stages=[], prompt_hits=[])
    observation_token = current_event_observation.set(observation)
    try:
        await mod.prepare_and_submit_llm_chat_turn(
            bot=SimpleNamespace(self_id="10001"),
            event=event,
            msg="earlier message",
            plain="earlier message",
            group_id=20002,
            user_id=30003,
            message_id=40004,
            is_to_me=False,
            speak_trigger="ambient",
            llm_cfg=_llm_config(),
            chat_cfg=SimpleNamespace(llm_chat_system_prompt_path=""),
            source_event=source_event,
        )
    finally:
        current_event_observation.reset(observation_token)

    assert timeline.await_args.kwargs["current_message_time"] == expected_time
    assert stop_after_timeline.await_args.kwargs["event_time"] == expected_time
    assert stop_after_timeline.await_args.kwargs["quoted_topic"] == expected_topic
    assert observation.stages == [
        {
            "stage": "timeline_visible_senders_shadow",
            "status": "unavailable",
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source_event", "expected_reply_id", "expected_replied_recent"),
    [
        ("current", 900, True),
        ("default", 900, True),
        (None, None, False),
    ],
)
async def test_prepare_uses_reply_context_for_reply_decisions(
    monkeypatch: pytest.MonkeyPatch,
    source_event: str | None,
    expected_reply_id: int | None,
    expected_replied_recent: bool,
) -> None:
    from packages.llm_chat import chat_message as mod
    from pallas.product.llm.current_turn_decision import ReplyTargetCandidate

    event = _event("普通聊天", group_id=20002)
    event.raw_message = "[CQ:reply,id=900]普通聊天"
    reply_event = event if source_event in {"current", "default"} else None
    candidates = [ReplyTargetCandidate(message_id=900, sender_id=30003, text="原消息", is_current=False)]
    turn_inputs: list[object] = []
    necessity_calls: list[dict[str, object]] = []

    class StopAfterDecisionInputError(Exception):
        pass

    async def stop_at_decision(turn_input, *, enabled: bool):
        turn_inputs.append(turn_input)
        raise StopAfterDecisionInputError

    def capture_necessity(**kwargs: object) -> SimpleNamespace:
        necessity_calls.append(kwargs)
        return SimpleNamespace(decision="proceed", score=0, detail="")

    monkeypatch.setattr(mod, "record_turn_event", lambda **_fields: None)
    monkeypatch.setattr(mod, "record_bot_llm_task", lambda *_args: None)
    monkeypatch.setattr(
        mod,
        "build_persona_llm_context",
        AsyncMock(return_value=(SimpleNamespace(system="sys", metadata=SimpleNamespace(persona={})), None, None)),
    )
    monkeypatch.setattr(mod, "get_system_prompt", lambda: "sys")
    monkeypatch.setattr(
        mod,
        "evaluate_llm_reply_gate_result",
        lambda *_args, **_kwargs: SimpleNamespace(decision="proceed", reason="ok"),
    )
    monkeypatch.setattr(mod, "should_wait_for_more", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(mod, "check_llm_chat_gate", AsyncMock(return_value=None))
    monkeypatch.setattr(mod, "list_user_llm_messages", AsyncMock(return_value=[]))
    monkeypatch.setattr(mod, "load_recent_bot_plain_replies", AsyncMock(return_value=[]))
    monkeypatch.setattr(mod, "list_reply_target_candidates", lambda **_kwargs: candidates)
    monkeypatch.setattr(mod, "assemble_tool_bundle", lambda **_kwargs: {"tools_enabled": False, "tool_schemas": []})
    monkeypatch.setattr(mod, "evaluate_reply_necessity_gate", capture_necessity)
    monkeypatch.setattr(mod, "decide_current_turn_with_model", stop_at_decision)
    monkeypatch.setattr(mod, "finish_chat_turn", lambda *_args: None)
    monkeypatch.setattr(mod, "schedule_pending_chat", lambda **_kwargs: None)
    monkeypatch.setattr(
        "pallas.product.llm.memory.relationship_store.retrieve_relationship_profile",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr("packages.repeater.opportunity_trace.append_conversation_decision_trace", lambda _trace: None)

    prepare_kwargs = {
        "bot": SimpleNamespace(self_id="10001"),
        "event": event,
        "msg": "普通聊天",
        "plain": "普通聊天",
        "group_id": 20002,
        "user_id": 30003,
        "message_id": 40004,
        "is_to_me": False,
        "speak_trigger": "ambient",
        "turn_id": "turn-reply-context",
        "llm_cfg": _llm_config(
            llm_relationship_affinity_silence_threshold=-0.5,
            llm_relationship_affinity_silence_max_penalty=25,
        ),
        "chat_cfg": SimpleNamespace(llm_chat_system_prompt_path=""),
        "force_quote_message_id": 700 if reply_event is None else None,
    }
    if source_event != "default":
        prepare_kwargs["source_event"] = reply_event

    await mod.prepare_and_submit_llm_chat_turn(
        **prepare_kwargs,
    )

    assert len(turn_inputs) == 1
    assert turn_inputs[0].reply_to_message_id == expected_reply_id
    assert necessity_calls[0]["replied_recent_message"] is expected_replied_recent
    assert necessity_calls[0]["affinity_silence_threshold"] == -0.5
    assert necessity_calls[0]["affinity_silence_max_penalty"] == 25


@pytest.mark.parametrize(
    ("gate_decision", "expected_decision", "expected_reason"),
    [("skip", "skip", "noise"), ("defer", "defer", "wait_for_more")],
)
async def test_prepare_emits_reply_gate_terminal_event(
    monkeypatch: pytest.MonkeyPatch,
    gate_decision: str,
    expected_decision: str,
    expected_reason: str,
) -> None:
    from packages.llm_chat import chat_message as mod

    events: list[dict[str, object]] = []
    monkeypatch.setattr(mod, "record_turn_event", _capture_events(events))
    monkeypatch.setattr(
        mod,
        "build_persona_llm_context",
        AsyncMock(return_value=(SimpleNamespace(system="sys", metadata=SimpleNamespace(persona={})), None, None)),
    )
    monkeypatch.setattr(mod, "get_system_prompt", lambda: "sys")
    monkeypatch.setattr(
        mod,
        "evaluate_llm_reply_gate_result",
        lambda *args, **kwargs: SimpleNamespace(decision=gate_decision, reason="noise"),
    )
    monkeypatch.setattr(mod, "should_wait_for_more", lambda *args, **kwargs: gate_decision == "defer")
    monkeypatch.setattr(mod, "record_bot_llm_task", lambda *args: None)

    await mod.prepare_and_submit_llm_chat_turn(
        bot=SimpleNamespace(self_id="10001"),
        event=_event("???", to_me=False, group_id=20002),
        msg="???",
        plain="???",
        group_id=20002,
        user_id=30003,
        message_id=40004,
        is_to_me=False,
        speak_trigger="ambient",
        turn_id="turn-gate",
        llm_cfg=_llm_config(),
        chat_cfg=SimpleNamespace(llm_chat_system_prompt_path=""),
    )

    gate_event = next(event for event in events if event["stage"] == "reply_gate")
    assert gate_event["decision"] == expected_decision
    assert gate_event["reason"] == expected_reason
    assert gate_event["turn_id"] == "turn-gate"
    assert "text" not in gate_event


@pytest.mark.asyncio
async def test_prepare_emits_necessity_skip_without_low_engagement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from packages.llm_chat import chat_message as mod

    events: list[dict[str, object]] = []
    monkeypatch.setattr(mod, "record_turn_event", _capture_events(events))
    monkeypatch.setattr(
        mod,
        "build_persona_llm_context",
        AsyncMock(return_value=(SimpleNamespace(system="sys", metadata=SimpleNamespace(persona={})), None, None)),
    )
    monkeypatch.setattr(
        mod, "evaluate_llm_reply_gate_result", lambda *args, **kwargs: SimpleNamespace(decision="proceed")
    )
    monkeypatch.setattr(mod, "should_wait_for_more", lambda *args, **kwargs: False)
    monkeypatch.setattr(mod, "check_llm_chat_gate", AsyncMock(return_value=None))
    monkeypatch.setattr(mod, "list_user_llm_messages", AsyncMock(return_value=[]))
    monkeypatch.setattr(mod, "assemble_tool_bundle", lambda **kwargs: {"tools_enabled": False, "tool_schemas": []})
    monkeypatch.setattr(
        mod,
        "evaluate_reply_necessity_gate",
        lambda **kwargs: SimpleNamespace(decision="skip", score=-40, detail="noise-40"),
    )
    monkeypatch.setattr(mod, "record_bot_llm_task", lambda *args: None)

    await mod.prepare_and_submit_llm_chat_turn(
        bot=SimpleNamespace(self_id="10001"),
        event=_event("???", group_id=None),
        msg="???",
        plain="???",
        group_id=None,
        user_id=30003,
        message_id=40004,
        is_to_me=False,
        speak_trigger="ambient",
        turn_id="turn-necessity",
        llm_cfg=_llm_config(),
        chat_cfg=SimpleNamespace(llm_chat_system_prompt_path=""),
    )

    necessity_event = next(event for event in events if event["stage"] == "necessity")
    assert necessity_event["decision"] == "skip"
    assert necessity_event["necessity"] == {"score": -40, "factors": ["noise-40"]}
    assert necessity_event["turn_id"] == "turn-necessity"
    assert "text" not in necessity_event


@pytest.mark.asyncio
async def test_prepare_emits_low_engagement_necessity_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from packages.llm_chat import chat_message as mod

    events: list[dict[str, object]] = []
    monkeypatch.setattr(mod, "record_turn_event", _capture_events(events))
    monkeypatch.setattr(
        mod,
        "build_persona_llm_context",
        AsyncMock(return_value=(SimpleNamespace(system="sys", metadata=SimpleNamespace(persona={})), None, None)),
    )
    monkeypatch.setattr(
        mod, "evaluate_llm_reply_gate_result", lambda *args, **kwargs: SimpleNamespace(decision="proceed")
    )
    monkeypatch.setattr(mod, "should_wait_for_more", lambda *args, **kwargs: False)
    monkeypatch.setattr(mod, "check_llm_chat_gate", AsyncMock(return_value=None))
    monkeypatch.setattr(mod, "list_user_llm_messages", AsyncMock(return_value=[]))
    monkeypatch.setattr(mod, "assemble_tool_bundle", lambda **kwargs: {"tools_enabled": False, "tool_schemas": []})
    monkeypatch.setattr(
        mod,
        "evaluate_reply_necessity_gate",
        lambda **kwargs: SimpleNamespace(decision="skip", score=-35, detail="low_social-35"),
    )
    monkeypatch.setattr(mod, "record_bot_llm_task", lambda *args: None)
    monkeypatch.setattr(
        "packages.repeater.opportunity_trace.append_conversation_decision_trace",
        lambda _trace: None,
    )
    monkeypatch.setattr(
        "pallas.product.llm.low_engagement.can_bubble_low_engagement_on_necessity_skip",
        lambda **kwargs: True,
    )
    monkeypatch.setattr(
        "pallas.product.llm.low_engagement.dispatch_low_engagement",
        AsyncMock(return_value=True),
    )

    await mod.prepare_and_submit_llm_chat_turn(
        bot=SimpleNamespace(self_id="10001"),
        event=_event("今天好闲", group_id=20002),
        msg="今天好闲",
        plain="今天好闲",
        group_id=20002,
        user_id=30003,
        message_id=40004,
        is_to_me=False,
        speak_trigger="ambient",
        turn_id="turn-low-engagement",
        llm_cfg=_llm_config(),
        chat_cfg=SimpleNamespace(llm_chat_system_prompt_path=""),
    )

    necessity_event = next(event for event in events if event["stage"] == "necessity")
    assert necessity_event["decision"] == "low_engagement"
    assert necessity_event["reason"] == "low_engagement"
    assert necessity_event["necessity"] == {"score": -35, "factors": ["low_social-35"]}
    assert necessity_event["turn_id"] == "turn-low-engagement"


def _install_offline_prepare_stubs(
    monkeypatch: pytest.MonkeyPatch,
    mod,
    events: list[dict[str, object]],
) -> tuple[AsyncMock, AsyncMock]:
    monkeypatch.setattr(
        mod,
        "time",
        SimpleNamespace(perf_counter=lambda: 123.0, time=lambda: 1_700_000_000.0),
    )
    monkeypatch.setattr(mod, "ULID", lambda: "01ARZ3NDEKTSV4RRFFQ69G5FAV")
    monkeypatch.setattr(mod, "record_turn_event", _capture_events(events))
    monkeypatch.setattr(mod, "record_bot_llm_task", lambda *_args: None)
    monkeypatch.setattr(
        mod,
        "build_persona_llm_context",
        AsyncMock(return_value=(SimpleNamespace(system="sys", metadata=SimpleNamespace(persona={})), None, None)),
    )
    monkeypatch.setattr(mod, "get_system_prompt", lambda: "sys")
    monkeypatch.setattr(
        mod,
        "evaluate_llm_reply_gate_result",
        lambda *_args, **_kwargs: SimpleNamespace(decision="proceed", reason="ok"),
    )
    monkeypatch.setattr(mod, "should_wait_for_more", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(mod, "check_llm_chat_gate", AsyncMock(return_value=None))
    monkeypatch.setattr(mod, "list_user_llm_messages", AsyncMock(return_value=[]))
    monkeypatch.setattr(mod, "load_recent_bot_plain_replies", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        mod,
        "assemble_tool_bundle",
        lambda **_kwargs: {"tools_enabled": False, "tool_schemas": []},
    )
    monkeypatch.setattr(mod, "list_reply_target_candidates", lambda **_kwargs: [])
    monkeypatch.setattr(mod, "lookup_bot_reply_context", lambda **_kwargs: None)
    monkeypatch.setattr(mod, "finish_chat_turn", lambda *_args: None)
    monkeypatch.setattr(mod, "schedule_pending_chat", lambda **_kwargs: None)
    monkeypatch.setattr(
        "pallas.product.llm.memory.relationship_store.retrieve_relationship_profile",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "packages.repeater.opportunity_trace.append_conversation_decision_trace",
        lambda _trace: None,
    )
    monkeypatch.setattr("pallas.product.llm.task_metrics.record_bot_llm_task", lambda *_args: None)
    send = AsyncMock()
    submit = AsyncMock(return_value=SimpleNamespace(ok=True, task_id="offline-task"))
    monkeypatch.setattr(mod.llm_chat_msg, "send", send)
    monkeypatch.setattr(mod, "submit_chat_task", submit)
    return send, submit


def _fix_low_engagement_random(monkeypatch: pytest.MonkeyPatch, *, roll: float) -> list[float]:
    from pallas.product.llm import low_engagement

    draws: list[float] = []

    def fixed_roll() -> float:
        draws.append(roll)
        return roll

    monkeypatch.setattr(
        low_engagement,
        "random",
        SimpleNamespace(random=fixed_roll, choice=lambda choices: choices[0]),
    )
    monkeypatch.setattr(low_engagement, "_last_used_cache", {})
    return draws


async def _run_offline_prepare_turn(
    mod,
    *,
    text: str,
    turn_id: str,
    llm_cfg: object,
    is_to_me: bool = False,
    speak_trigger: str | None = None,
    raw_message: str | None = None,
    force_quote_message_id: int | None = None,
) -> None:
    event = _event(text, to_me=is_to_me, group_id=20002)
    event.time = 1_700_000_000
    if raw_message is not None:
        event.raw_message = raw_message
    await mod.prepare_and_submit_llm_chat_turn(
        bot=SimpleNamespace(self_id="10001"),
        event=event,
        msg=text,
        plain=text,
        group_id=20002,
        user_id=30003,
        message_id=40004,
        is_to_me=is_to_me,
        speak_trigger=speak_trigger or ("to_me" if is_to_me else "ambient"),
        turn_id=turn_id,
        llm_cfg=llm_cfg,
        chat_cfg=SimpleNamespace(llm_chat_system_prompt_path=""),
        force_quote_message_id=force_quote_message_id,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("roll", "send_error", "expected_decision"),
    [
        (0.0, None, "low_engagement"),
        (1.0, None, "skip"),
        (0.0, "offline send", "skip"),
    ],
    ids=["emitted", "roll-miss", "send-failure"],
)
async def test_prepare_low_engagement_outbound_outcomes(
    monkeypatch: pytest.MonkeyPatch,
    roll: float,
    send_error: str | None,
    expected_decision: str,
) -> None:
    from packages.llm_chat import chat_message as mod

    events: list[dict[str, object]] = []
    send, submit = _install_offline_prepare_stubs(monkeypatch, mod, events)
    if send_error:
        send.side_effect = RuntimeError(send_error)
    draws = _fix_low_engagement_random(monkeypatch, roll=roll)

    await _run_offline_prepare_turn(
        mod,
        text="今天好闲",
        turn_id="turn-low-engagement-outbound",
        llm_cfg=_llm_config(),
    )

    if roll == 0.0:
        send.assert_awaited_once_with("哈哈")
    else:
        send.assert_not_awaited()
    submit.assert_not_awaited()
    assert draws == [roll]
    necessity = next(event for event in events if event["stage"] == "necessity")
    assert necessity["decision"] == expected_decision
    assert necessity["reason"] == ("low_engagement" if expected_decision == "low_engagement" else "reply_necessity")


@pytest.mark.asyncio
@pytest.mark.parametrize("rule_pass", [False, True])
async def test_skipped_vision_turn_never_sends_a_blind_reaction(monkeypatch, rule_pass):
    from packages.llm_chat import chat_message as mod

    events = []
    send, submit = _install_offline_prepare_stubs(monkeypatch, mod, events)
    draws = _fix_low_engagement_random(monkeypatch, roll=0.0)
    if rule_pass:
        monkeypatch.setattr(
            mod, "evaluate_reply_necessity_gate", lambda **kw: SimpleNamespace(decision="proceed", score=60, detail="")
        )
        monkeypatch.setattr(
            mod, "decide_current_turn_with_model", AsyncMock(return_value=_forced_current_turn_pass("rule"))
        )
    await _run_offline_prepare_turn(
        mod,
        text="看这个",
        raw_message="[CQ:image,file=test.jpg]看这个",
        speak_trigger="vision",
        turn_id="vision-skipped",
        llm_cfg=_llm_config(),
    )
    assert any(e["stage"] == "necessity" and e["decision"] == ("proceed" if rule_pass else "skip") for e in events)
    send.assert_not_awaited()
    submit.assert_not_awaited()
    assert not draws


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "trigger"),
    [("今天要下雨吗", "to_me"), ("然后呢", "followup"), ("还有呢？", "followup"), ("能不能帮我看看这是谁", "vision")],
)
async def test_prepare_normal_reply_submits_offline_without_low_engagement_send(
    monkeypatch: pytest.MonkeyPatch,
    text: str,
    trigger: str,
) -> None:
    from packages.llm_chat import chat_message as mod
    from pallas.product.llm.config import LlmConfig
    from pallas.product.llm.group_timeline import GroupTimelineContext
    from pallas.product.llm.reply_variation import should_wait_for_more

    events: list[dict[str, object]] = []
    send, submit = _install_offline_prepare_stubs(monkeypatch, mod, events)
    monkeypatch.setattr(mod, "should_wait_for_more", should_wait_for_more)
    llm_cfg = LlmConfig(llm_chat_enabled=True, llm_current_turn_decision_enabled=False)
    monkeypatch.setattr(
        "pallas.product.llm.reply_shape.random",
        SimpleNamespace(random=lambda: 0.0, choice=lambda choices: choices[0]),
    )
    monkeypatch.setattr(mod, "classify_behavior_scene", lambda **_kwargs: "smalltalk")
    monkeypatch.setattr(mod, "build_recent_group_timeline_context", AsyncMock(return_value=GroupTimelineContext()))
    monkeypatch.setattr(mod, "assemble_direct_chat_context", AsyncMock(return_value=SimpleNamespace()))
    monkeypatch.setattr(mod, "load_chat_prompt_overrides", lambda *_args: {})
    monkeypatch.setattr(
        "pallas.product.llm.repeater_semantic_style.resolve_cached_semantic_style",
        lambda *_args, **_kwargs: SimpleNamespace(
            matched_examples=[],
            matched_example_sources=[],
            prompt_block="",
            behavior_strategies=[],
            behavior_patterns=[],
            continuation_patterns=[],
            style_profile=None,
            source_example_id="",
            direct_candidate="",
        ),
    )
    monkeypatch.setattr("pallas.product.llm.semantic_style_experiment.semantic_style_bucket", lambda *_args: 0)
    monkeypatch.setattr(mod, "ensure_default_behavior_patterns", lambda: [])
    monkeypatch.setattr(mod, "select_behavior_patterns", lambda **_kwargs: [])
    monkeypatch.setattr(mod, "build_behavior_hint_text", lambda **_kwargs: "")
    monkeypatch.setattr(mod, "detect_attack_pressure", lambda **_kwargs: None)
    monkeypatch.setattr(mod, "build_retaliation_hint", lambda **_kwargs: "")
    monkeypatch.setattr(mod, "latest_llm_assistant_reply", AsyncMock(return_value=""))
    monkeypatch.setattr(mod, "resolve_login_nickname", AsyncMock(return_value=""))
    monkeypatch.setattr(mod, "resolve_cached_login_nickname", lambda *_args: "")
    monkeypatch.setattr(mod, "resolve_managed_display_name", lambda *_args: "")
    monkeypatch.setattr(mod, "current_time_text", lambda: "2026-12-14 12:00")
    monkeypatch.setattr(mod, "build_llm_chat_messages", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        "pallas.product.llm.tools.command_invoke.serialize_event_source_segments",
        lambda *_args, **_kwargs: [],
    )
    monkeypatch.setattr(mod.TaskManager, "add_task", AsyncMock())
    monkeypatch.setattr(mod, "refresh_llm_chat_cooldown", AsyncMock())
    monkeypatch.setattr(mod, "maybe_auto_save_episode", AsyncMock())
    monkeypatch.setattr(mod, "schedule_auto_save_ip_knowledge", lambda **_kwargs: None)
    monkeypatch.setattr(mod, "schedule_auto_save_person_facts", lambda **_kwargs: None)
    monkeypatch.setattr(mod, "schedule_session_summary", lambda **_kwargs: None)

    await _run_offline_prepare_turn(
        mod,
        text=text,
        turn_id="turn-normal-reply",
        llm_cfg=llm_cfg,
        is_to_me=trigger == "to_me",
        speak_trigger=trigger,
    )

    send.assert_not_awaited()
    submit.assert_awaited_once()
    assert submit.await_args.kwargs["cfg"] is llm_cfg
    necessity = next(event for event in events if event["stage"] == "necessity")
    assert necessity["decision"] == "proceed"
    assert any(event["stage"] == "submit" and event["decision"] == "accepted" for event in events)


def _forced_current_turn_pass(source: str):
    from pallas.product.llm.current_turn_decision import (
        CurrentTurnAction,
        CurrentTurnDecision,
        CurrentTurnDecisionTrace,
        CurrentTurnDeliveryStyle,
        CurrentTurnSocialAction,
    )

    return CurrentTurnDecision(
        action=CurrentTurnAction.PASS,
        social_action=CurrentTurnSocialAction.ACK,
        delivery_style=CurrentTurnDeliveryStyle.PLAIN,
        trace=CurrentTurnDecisionTrace(
            action=CurrentTurnAction.PASS,
            social_action=CurrentTurnSocialAction.ACK,
            delivery_style=CurrentTurnDeliveryStyle.PLAIN,
            source=source,
            reason="forced_pass_test",
        ),
    )


def _install_isolated_low_engagement_sayings(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm import low_engagement

    monkeypatch.setattr(
        low_engagement,
        "list_gentle_short_sayings",
        lambda _group_id: ["隔离短句"],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("roll", "expected_send"),
    [(0.0, True), (1.0, False)],
    ids=["hit", "miss"],
)
async def test_prepare_non_direct_forced_rule_pass_low_engagement(
    monkeypatch: pytest.MonkeyPatch,
    roll: float,
    expected_send: bool,
) -> None:
    from packages.llm_chat import chat_message as mod

    events: list[dict[str, object]] = []
    send, submit = _install_offline_prepare_stubs(monkeypatch, mod, events)
    _install_isolated_low_engagement_sayings(monkeypatch)
    draws = _fix_low_engagement_random(monkeypatch, roll=roll)
    monkeypatch.setattr(
        mod,
        "evaluate_reply_necessity_gate",
        lambda **_kwargs: SimpleNamespace(decision="proceed", score=60, detail="forced_test_proceed"),
    )
    decide = AsyncMock(return_value=_forced_current_turn_pass("rule"))
    monkeypatch.setattr(mod, "decide_current_turn_with_model", decide)

    # Force the PASS return to reach chat_message.py's PASS branch; this does not
    # establish that the default rule PASS is reachable after the necessity gate.
    await _run_offline_prepare_turn(
        mod,
        text="聊得真开心",
        turn_id="turn-rule-pass",
        llm_cfg=_llm_config(llm_current_turn_decision_enabled=False),
    )

    decide.assert_awaited_once()
    assert decide.return_value.trace.source == "rule"
    decision_input = decide.await_args.args[0]
    assert decision_input.is_to_me is False
    assert decide.await_args.kwargs["enabled"] is False
    if expected_send:
        send.assert_awaited_once_with("隔离短句")
    else:
        send.assert_not_awaited()
    submit.assert_not_awaited()
    assert draws == [roll]


@pytest.mark.asyncio
async def test_prepare_non_direct_forced_model_pass_does_not_send_short_phrase(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from packages.llm_chat import chat_message as mod

    events: list[dict[str, object]] = []
    send, submit = _install_offline_prepare_stubs(monkeypatch, mod, events)
    _install_isolated_low_engagement_sayings(monkeypatch)
    draws = _fix_low_engagement_random(monkeypatch, roll=0.0)
    monkeypatch.setattr(
        mod,
        "evaluate_reply_necessity_gate",
        lambda **_kwargs: SimpleNamespace(decision="proceed", score=60, detail="forced_test_proceed"),
    )
    decide = AsyncMock(return_value=_forced_current_turn_pass("model"))
    monkeypatch.setattr(mod, "decide_current_turn_with_model", decide)

    # As above, the upstream necessity gate is forced so this isolates the model-PASS guard.
    await _run_offline_prepare_turn(
        mod,
        text="聊得真开心",
        turn_id="turn-model-pass",
        llm_cfg=_llm_config(llm_current_turn_decision_enabled=True),
    )

    decide.assert_awaited_once()
    assert decide.return_value.trace.source == "model"
    assert decide.await_args.args[0].is_to_me is False
    assert decide.await_args.kwargs["enabled"] is True
    send.assert_not_awaited()
    submit.assert_not_awaited()
    assert draws == []


@pytest.mark.asyncio
async def test_prepare_followup_quote_to_other_sender_exits_before_fallbacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from packages.llm_chat import chat_message as mod
    from pallas.product.llm.current_turn_decision import ReplyTargetCandidate

    events: list[dict[str, object]] = []
    send, submit = _install_offline_prepare_stubs(monkeypatch, mod, events)
    _install_isolated_low_engagement_sayings(monkeypatch)
    draws = _fix_low_engagement_random(monkeypatch, roll=0.0)
    monkeypatch.setattr(
        mod,
        "list_reply_target_candidates",
        lambda **_kwargs: [ReplyTargetCandidate(message_id=900, sender_id=30004, text="原话")],
    )
    monkeypatch.setattr(
        mod,
        "evaluate_reply_necessity_gate",
        lambda **_kwargs: SimpleNamespace(decision="proceed", score=60, detail="forced_test_proceed"),
    )
    decide = AsyncMock(return_value=_forced_current_turn_pass("rule"))
    monkeypatch.setattr(mod, "decide_current_turn_with_model", decide)

    await _run_offline_prepare_turn(
        mod,
        text="然后呢",
        turn_id="turn-followup-other-sender",
        llm_cfg=_llm_config(),
        speak_trigger="followup",
        raw_message="[CQ:reply,id=900]然后呢",
    )

    send.assert_not_awaited()
    submit.assert_not_awaited()
    assert draws == []
    assert decide.await_count == 0
    assert not any(event["stage"] == "necessity" for event in events)
    reply_gate = next(event for event in events if event["stage"] == "reply_gate" and event["decision"] == "skip")
    assert reply_gate["reason"] == "followup_reply_to_other_sender"
    assert reply_gate["turn_id"] == "turn-followup-other-sender"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "reply_id", "candidate_sender_id", "candidate_is_current", "is_to_me", "force_quote_message_id"),
    [
        ("missing", None, 30004, False, False, None),
        ("unknown", 901, 30004, False, False, None),
        ("same-sender", 900, 30003, False, False, None),
        ("bot-sender", 900, 10001, False, False, None),
        ("current-message", 900, 30004, True, False, None),
        ("invalid-sender", 900, 0, False, False, None),
        ("direct-mention", 900, 30004, False, True, None),
        ("synthetic-candidate", 900, None, False, False, 900),
    ],
    ids=lambda value: str(value),
)
async def test_prepare_followup_quote_exceptions_keep_existing_path(
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    reply_id: int | None,
    candidate_sender_id: int | None,
    candidate_is_current: bool,
    is_to_me: bool,
    force_quote_message_id: int | None,
) -> None:
    from packages.llm_chat import chat_message as mod
    from pallas.product.llm.current_turn_decision import ReplyTargetCandidate

    events: list[dict[str, object]] = []
    send, submit = _install_offline_prepare_stubs(monkeypatch, mod, events)
    _install_isolated_low_engagement_sayings(monkeypatch)
    _fix_low_engagement_random(monkeypatch, roll=0.0)
    candidate = (
        ReplyTargetCandidate(
            message_id=900,
            sender_id=candidate_sender_id,
            text="原话",
            is_current=candidate_is_current,
        )
        if candidate_sender_id is not None
        else None
    )
    monkeypatch.setattr(
        mod,
        "list_reply_target_candidates",
        lambda **_kwargs: [candidate] if candidate is not None else [],
    )
    monkeypatch.setattr(
        mod,
        "evaluate_reply_necessity_gate",
        lambda **_kwargs: SimpleNamespace(decision="proceed", score=60, detail="forced_test_proceed"),
    )
    decide = AsyncMock(return_value=_forced_current_turn_pass("rule"))
    monkeypatch.setattr(mod, "decide_current_turn_with_model", decide)

    raw_message = (
        "[CQ:reply,id=900]然后呢"
        if reply_id == 900
        else (f"[CQ:reply,id={reply_id}]然后呢" if reply_id is not None else "然后呢")
    )
    await _run_offline_prepare_turn(
        mod,
        text="然后呢",
        turn_id=f"turn-followup-{case}",
        llm_cfg=_llm_config(),
        is_to_me=is_to_me,
        speak_trigger="followup",
        raw_message=raw_message,
        force_quote_message_id=force_quote_message_id,
    )

    decide.assert_awaited_once()
    assert not any(
        event["stage"] == "reply_gate"
        and event["decision"] == "skip"
        and event["reason"] == "followup_reply_to_other_sender"
        for event in events
    )
    if is_to_me:
        send.assert_not_awaited()
    else:
        send.assert_awaited_once_with("隔离短句")
    submit.assert_not_awaited()
    if case == "synthetic-candidate":
        candidates = decide.await_args.args[0].reply_candidates
        assert [(item.message_id, item.sender_id) for item in candidates] == [(900, 30003)]

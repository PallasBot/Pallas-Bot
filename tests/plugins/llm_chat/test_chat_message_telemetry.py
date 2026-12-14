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
        "llm_cfg": _llm_config(),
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

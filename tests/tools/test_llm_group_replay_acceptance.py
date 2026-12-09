from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import nonebot
import pytest
from nonebot.adapters.onebot.v11 import Adapter

from pallas.core.foundation.db import Message
from pallas.core.shared.reply_command_rule import event_targets_self, extract_reply_id_from_raw_message
from pallas.product.llm import group_timeline, provider_client, reply_target_candidates, sender_identity
from pallas.product.llm.current_turn_decision import (
    CurrentTurnAction,
    CurrentTurnDecisionInput,
    CurrentTurnDeliveryStyle,
    decide_current_turn_by_rule,
    decide_current_turn_with_model,
)
from pallas.product.llm.delivery import resolve_llm_reply_delivery
from pallas.product.llm.event_observation import record_event_stage, record_provider_prompt_hit
from pallas.product.llm.group_timeline import (
    build_recent_group_timeline_context,
    timeline_other_sender_count_bucket,
)
from pallas.product.llm.reply_target_candidates import (
    clear_reply_target_candidates,
    list_reply_target_candidates,
    record_reply_target_candidate,
)
from tools.llm_event_harness import (
    REDACTION_MASK,
    EventFixture,
    EventResult,
    build_group_message_payload,
    run_event_case,
)

BOT_ID = 91001
GROUP_ID = 92002
CURRENT_USER_ID = 93003
CURRENT_MESSAGE_ID = 94004
SOURCE_MESSAGE_ID = -95001
CURRENT_TEXT = "帮我查一下今天的天气"
SOURCE_TEXT = "前面那条合成群聊内容"
PROMPT_TEXT = "Classify this synthetic replay turn"


def _payload(
    text: str,
    *,
    user_id: int = CURRENT_USER_ID,
    message_id: int = CURRENT_MESSAGE_ID,
    event_time: int = 1000,
    to_me: bool = False,
    reply_id: int | None = None,
) -> dict:
    payload = build_group_message_payload(
        text=text,
        images=[],
        to_me=to_me,
        bot_id=str(BOT_ID),
        group_id=GROUP_ID,
        user_id=user_id,
        message_id=message_id,
        sender_nickname="synthetic-user",
        sender_role="member",
    )
    payload["time"] = event_time
    if reply_id is not None:
        payload["message"] = [
            {"type": "reply", "data": {"id": str(reply_id)}},
            {"type": "text", "data": {"text": text}},
        ]
        payload["raw_message"] = f"[CQ:reply,id={reply_id}]{text}"
        payload["original_message"] = payload["raw_message"]
    return payload


async def _run_case(name: str, payload: dict, dispatch) -> EventResult:
    return await run_event_case(
        EventFixture(name, payload, journey="llm"),
        prompt=PROMPT_TEXT,
        provider="offline-test-provider",
        model="offline-test-model",
        temperature=0,
        timeout=2,
        runtime=SimpleNamespace(adapter=Adapter(nonebot.get_driver()), dispatch=dispatch),
    )


def _mock_provider(monkeypatch: pytest.MonkeyPatch, response: str, calls: list[dict]) -> None:
    async def complete(messages: list[dict], **kwargs: object) -> dict[str, str]:
        calls.append({"messages": messages, "kwargs": kwargs})
        # Mirror the production provider observation while returning a fixed local response.
        record_provider_prompt_hit(messages)
        return {"content": response}

    monkeypatch.setattr(provider_client, "complete_chat_message", complete)


def _install_timeline_repository(monkeypatch: pytest.MonkeyPatch, messages: list[Message]) -> AsyncMock:
    repository = SimpleNamespace(find_recent_in_group=AsyncMock(return_value=messages))
    monkeypatch.setattr(group_timeline, "make_message_repository", lambda: repository)
    monkeypatch.setattr(sender_identity, "peer_bot_ids", lambda: frozenset())
    return repository.find_recent_in_group


def _timeline_message(
    *,
    message_id: int,
    user_id: int,
    text: str,
    created_at: int,
    reply_to_message_id: int | None = None,
) -> Message:
    return Message.model_construct(
        group_id=GROUP_ID,
        user_id=user_id,
        bot_id=BOT_ID,
        plain_text=text,
        raw_message=text,
        sender_name=f"synthetic-{user_id}",
        message_id=message_id,
        reply_to_message_id=reply_to_message_id,
        time=created_at,
    )


@pytest.mark.asyncio
async def test_multiplayer_timeline_shadow_does_not_change_decision_tool_or_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real adapter, harness, timeline/count, decision and FakeBot; dispatch/repo/provider/tool are stubs."""
    sources = [
        _timeline_message(message_id=-1, user_id=81001, text="交叉讨论甲", created_at=900),
        _timeline_message(
            message_id=-2,
            user_id=81002,
            text="交叉讨论乙",
            created_at=950,
            reply_to_message_id=-1,
        ),
        _timeline_message(message_id=-3, user_id=81003, text="超出 shadow 窗口", created_at=879),
        _timeline_message(message_id=-4, user_id=CURRENT_USER_ID, text="当前用户此前发言", created_at=970),
        _timeline_message(message_id=-5, user_id=BOT_ID, text="本 bot 此前发言", created_at=990),
        _timeline_message(message_id=-6, user_id=81004, text="同秒消息", created_at=1000),
        _timeline_message(message_id=-7, user_id=81005, text="未来消息", created_at=1001),
    ]
    repository_call = _install_timeline_repository(monkeypatch, sources)
    provider_calls: list[dict] = []
    _mock_provider(monkeypatch, '{"action":"TOOL"}', provider_calls)

    async def run_with_shadow(enabled: bool) -> tuple[EventResult, dict]:
        state: dict = {"tool_calls": [], "decision": None, "turn": None, "context": None}

        async def dispatch(bot, event) -> None:
            context = await build_recent_group_timeline_context(
                GROUP_ID,
                current_message_id=event.message_id,
                current_message_time=event.time,
                self_bot_id=BOT_ID,
            )
            state["context"] = context
            if enabled:
                bucket = timeline_other_sender_count_bucket(
                    context,
                    source_event_time=event.time,
                    current_user_id=event.user_id,
                    self_bot_id=BOT_ID,
                )
                record_event_stage(
                    "timeline_visible_senders_shadow",
                    "unavailable" if bucket is None else "observed",
                    **({"other_sender_bucket": bucket} if bucket is not None else {}),
                )
            # Shadow is deliberately not copied into this official decision input.
            turn = CurrentTurnDecisionInput(
                text=event.get_plaintext(),
                group_id=GROUP_ID,
                tools_permitted=True,
                has_multi_party_overlap=False,
            )
            state["turn"] = turn
            decision = await decide_current_turn_with_model(turn, enabled=True)
            state["decision"] = decision
            assert decision.action is CurrentTurnAction.TOOL
            state["tool_calls"].append(turn.text)
            await bot.call_api("send_group_msg", group_id=GROUP_ID, message="合成工具结果")

        result = await _run_case("multiplayer-shadow", _payload(CURRENT_TEXT), dispatch)
        return result, state

    enabled, enabled_state = await run_with_shadow(True)
    disabled, disabled_state = await run_with_shadow(False)

    enabled_context = enabled_state["context"]
    assert "交叉讨论甲" in enabled_context.text
    assert "交叉讨论乙" in enabled_context.text
    assert "synthetic-81002（回synthetic-81001的话）" in enabled_context.text
    assert "同秒消息" not in enabled_context.text
    assert "未来消息" not in enabled_context.text
    assert repository_call.await_count == 2
    assert enabled_state["turn"].has_multi_party_overlap is False
    assert disabled_state["turn"].has_multi_party_overlap is False
    assert enabled_state["decision"].model_dump(mode="json") == disabled_state["decision"].model_dump(mode="json")
    assert enabled_state["tool_calls"] == disabled_state["tool_calls"] == [CURRENT_TEXT]
    assert enabled.outbound_actions == disabled.outbound_actions
    assert enabled.api_calls == disabled.api_calls
    assert enabled.status == disabled.status == "delivered"

    shadow_stages = [stage for stage in enabled.stages if stage["stage"] == "timeline_visible_senders_shadow"]
    assert shadow_stages == [
        {
            "stage": "timeline_visible_senders_shadow",
            "status": "observed",
            "other_sender_bucket": "2+",
        }
    ]
    assert not any(stage["stage"] == "timeline_visible_senders_shadow" for stage in disabled.stages)
    assert len(provider_calls) == 2
    assert all(call["kwargs"]["task"] == "turn_decision" for call in provider_calls)

    row = enabled.as_dict(redact=True)
    serialized = json.dumps(row, ensure_ascii=False)
    for private_text in (CURRENT_TEXT, "交叉讨论甲", "交叉讨论乙", "合成工具结果", PROMPT_TEXT):
        assert private_text not in serialized
    assert row["prompt_hits"] == [REDACTION_MASK]
    # The existing result contract intentionally retains the synthetic recipient group id.
    assert row["outbound_actions"][0]["params"]["group_id"] == GROUP_ID


@pytest.mark.asyncio
async def test_low_value_unaddressed_group_message_stays_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    """Real adapter, harness, rule decision and FakeBot; provider is forbidden and dispatch is a stub."""
    provider_calls: list[dict] = []

    async def forbidden_provider(*_args: object, **_kwargs: object) -> dict[str, str]:
        provider_calls.append({})
        raise AssertionError("rule-only low-value replay must not call a provider")

    monkeypatch.setattr(provider_client, "complete_chat_message", forbidden_provider)
    state: dict = {}

    async def dispatch(bot, event) -> None:
        turn = CurrentTurnDecisionInput(
            text=event.get_plaintext(),
            group_id=GROUP_ID,
            is_to_me=False,
            is_explicitly_addressed=False,
        )
        state["decision"] = await decide_current_turn_with_model(turn, enabled=False)

    result = await _run_case("low-value-silence", _payload("哈哈哈"), dispatch)

    assert state["decision"].action is CurrentTurnAction.PASS
    assert state["decision"].trace.reason == "rule_low_value_social_pass"
    assert provider_calls == []
    assert result.outbound_actions == []
    assert result.api_calls == []
    assert result.status == "direct_handled"


@pytest.mark.asyncio
async def test_explicit_mention_with_reply_obligation_cannot_be_silenced(monkeypatch: pytest.MonkeyPatch) -> None:
    """Real adapter, target detector and current-turn rule; provider response and outgoing reply are local stubs."""
    provider_calls: list[dict] = []
    _mock_provider(monkeypatch, '{"action":"PASS","social_action":"ACK"}', provider_calls)
    state: dict = {}
    text = "你还在吗？"

    async def dispatch(bot, event) -> None:
        explicitly_addressed = event_targets_self(event)
        turn = CurrentTurnDecisionInput(
            text=event.get_plaintext(),
            group_id=GROUP_ID,
            is_to_me=explicitly_addressed,
            is_explicitly_addressed=explicitly_addressed,
        )
        decision = await decide_current_turn_with_model(turn, enabled=True)
        state["decision"] = decision
        if decision.action is CurrentTurnAction.REPLY:
            await bot.call_api("send_group_msg", group_id=GROUP_ID, message="合成回复")

    result = await _run_case("explicit-mention", _payload(text, to_me=True), dispatch)

    assert state["decision"].action is CurrentTurnAction.REPLY
    assert state["decision"].trace.reason == "addressed_obligation_reply"
    assert len(provider_calls) == 1
    assert result.status == "delivered"
    assert result.outbound_actions[0]["params"]["message"] == "合成回复"

    row = result.as_dict(redact=True)
    serialized = json.dumps(row, ensure_ascii=False)
    assert text not in serialized
    assert "Return only a JSON object" not in serialized
    assert row["prompt_hits"] == [REDACTION_MASK]


@pytest.mark.asyncio
async def test_reply_to_negative_candidate_keeps_quote_target_through_fake_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real adapter, reply parser, candidate registry, rule decision and delivery resolver; send is FakeBot."""
    clear_reply_target_candidates()
    monkeypatch.setattr(reply_target_candidates, "should_emit_quote", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(reply_target_candidates, "note_quote_emitted", lambda *_args, **_kwargs: None)
    record_reply_target_candidate(
        group_id=GROUP_ID,
        message_id=SOURCE_MESSAGE_ID,
        sender_id=81001,
        text=SOURCE_TEXT,
    )
    state: dict = {}
    current_text = "哈哈哈哈"

    async def dispatch(bot, event) -> None:
        record_reply_target_candidate(
            group_id=GROUP_ID,
            message_id=event.message_id,
            sender_id=event.user_id,
            text=event.get_plaintext(),
        )
        candidates = list_reply_target_candidates(
            group_id=GROUP_ID,
            current_message_id=event.message_id,
        )
        reply_id = extract_reply_id_from_raw_message(event.raw_message)
        decision = decide_current_turn_by_rule(
            CurrentTurnDecisionInput(
                text=event.get_plaintext(),
                group_id=GROUP_ID,
                reply_candidates=candidates,
                reply_to_message_id=reply_id,
            )
        )
        state["decision"] = decision
        reply_to, at_user = resolve_llm_reply_delivery(
            {
                "task_type": "llm_chat",
                "reply_delivery_style": decision.delivery_style,
                "reply_to_message_id": decision.reply_message_id,
                "reply_candidate_ids": [candidate.message_id for candidate in candidates],
            },
            group_id=GROUP_ID,
            mention_cooldown_sec=120,
        )
        state["resolved"] = (reply_to, at_user)
        message = f"[CQ:reply,id={reply_to}]已引用" if reply_to is not None else "已引用"
        await bot.call_api("send_group_msg", group_id=GROUP_ID, message=message)

    try:
        result = await _run_case(
            "negative-reply-target",
            _payload(current_text, message_id=CURRENT_MESSAGE_ID + 1, reply_id=SOURCE_MESSAGE_ID),
            dispatch,
        )
    finally:
        clear_reply_target_candidates()

    assert state["decision"].action is CurrentTurnAction.REPLY
    assert state["decision"].delivery_style is CurrentTurnDeliveryStyle.QUOTE
    assert state["decision"].reply_message_id == SOURCE_MESSAGE_ID
    assert state["resolved"] == (SOURCE_MESSAGE_ID, None)
    assert f"[CQ:reply,id={SOURCE_MESSAGE_ID}]" in result.reply
    assert result.status == "delivered"
    assert result.outbound_actions[0]["params"]["message"].endswith("已引用")

    row = result.as_dict(redact=True)
    serialized = json.dumps(row, ensure_ascii=False)
    assert SOURCE_TEXT not in serialized
    assert current_text not in serialized
    assert str(SOURCE_MESSAGE_ID) not in serialized
    assert row["outbound_actions"][0]["params"]["message"] == REDACTION_MASK
    assert row["outbound_actions"][0]["params"]["group_id"] == GROUP_ID


@pytest.mark.asyncio
async def test_timeline_shadow_excludes_same_second_future_and_out_of_window_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real adapter, repository-backed timeline builder/count and decision; repo/provider/send are isolated."""
    current_text = "换个话题，今晚吃什么？"
    repository_call = _install_timeline_repository(
        monkeypatch,
        [
            _timeline_message(message_id=-11, user_id=81101, text="旧话题", created_at=879),
            _timeline_message(message_id=-12, user_id=81102, text="同秒来源", created_at=1000),
            _timeline_message(message_id=-13, user_id=81103, text="未来来源", created_at=1001),
        ],
    )
    provider_calls: list[dict] = []
    _mock_provider(monkeypatch, '{"action":"REPLY","social_action":"ANSWER"}', provider_calls)
    state: dict = {}

    async def dispatch(bot, event) -> None:
        context = await build_recent_group_timeline_context(
            GROUP_ID,
            current_message_id=event.message_id,
            current_message_time=event.time,
            self_bot_id=BOT_ID,
        )
        bucket = timeline_other_sender_count_bucket(
            context,
            source_event_time=event.time,
            current_user_id=event.user_id,
            self_bot_id=BOT_ID,
        )
        record_event_stage(
            "timeline_visible_senders_shadow",
            "unavailable" if bucket is None else "observed",
            **({"other_sender_bucket": bucket} if bucket is not None else {}),
        )
        turn = CurrentTurnDecisionInput(
            text=event.get_plaintext(),
            group_id=GROUP_ID,
            has_multi_party_overlap=False,
        )
        state["turn"] = turn
        state["context"] = context
        state["decision"] = await decide_current_turn_with_model(turn, enabled=True)
        await bot.call_api("send_group_msg", group_id=GROUP_ID, message="针对当前问题的合成回答")

    result = await _run_case("timeline-time-exclusion", _payload(current_text), dispatch)

    assert repository_call.await_args.kwargs == {"before_time": 1000, "limit": 32}
    assert "旧话题" in state["context"].text
    assert "同秒来源" not in state["context"].text
    assert "未来来源" not in state["context"].text
    assert state["turn"].text == current_text
    assert state["decision"].action is CurrentTurnAction.REPLY
    shadow_stage = next(stage for stage in result.stages if stage["stage"] == "timeline_visible_senders_shadow")
    assert shadow_stage == {
        "stage": "timeline_visible_senders_shadow",
        "status": "observed",
        "other_sender_bucket": "0",
    }
    assert result.status == "delivered"
    assert len(provider_calls) == 1

    row = result.as_dict(redact=True)
    serialized = json.dumps(row, ensure_ascii=False)
    for private_text in (current_text, "旧话题", "Return only a JSON object", "针对当前问题的合成回答"):
        assert private_text not in serialized
    assert row["prompt_hits"] == [REDACTION_MASK]

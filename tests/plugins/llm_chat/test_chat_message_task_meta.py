from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from pallas.product.llm.behavior import BehaviorAction, BehaviorPattern, BehaviorScene
from pallas.product.llm.models import ChatCompletionMessage
from pallas.product.llm.reply_variation import build_recent_reply_variation_hint
from pallas.product.llm.session_store import LlmChatTurn


@pytest.fixture(autouse=True)
def _clean_chat_queue() -> None:
    from pallas.product.llm.chat_queue import clear_chat_queue_for_tests

    clear_chat_queue_for_tests()
    yield
    clear_chat_queue_for_tests()


@pytest.fixture
def capture_create_task(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    from packages.llm_chat import chat_message as mod

    captured: list[object] = []

    def fake_create_task(coro, *, name=None):
        captured.append(coro)
        return SimpleNamespace(add_done_callback=lambda _cb: None)

    monkeypatch.setattr(mod.asyncio, "create_task", fake_create_task)
    yield captured
    for coro in captured:
        if hasattr(coro, "close"):
            coro.close()


def test_semantic_injection_types_include_only_prompted_strategy_and_v2_style() -> None:
    from packages.llm_chat.chat_message import _semantic_injection_types

    strategy = SimpleNamespace(scene="闲聊", action="顺着接一句")
    invalid_strategy = SimpleNamespace(scene="闲聊", action="  ")
    style = SimpleNamespace(
        matched_examples=[],
        behavior_patterns=[],
        continuation_patterns=[],
        behavior_strategies=[invalid_strategy, strategy],
        active_pipeline="v2",
        prompt_block="旧版风格",
        direct_candidate="候选回复",
    )

    assert _semantic_injection_types(style) == ["behavior_strategy", "v2_style"]

    # 和 ResolvedGroupExpression 一样，先取前两条再过滤；第三条不会被提升补位。
    style.behavior_strategies = [invalid_strategy, invalid_strategy, strategy]
    assert _semantic_injection_types(style) == ["v2_style"]

    # v2 prompt_block 未参与其他 pipeline，候选文本本身也不代表已注入。
    style.active_pipeline = "v3"
    style.direct_candidate = ""
    assert _semantic_injection_types(style) == []


def test_semantic_injection_types_does_not_count_strategy_when_patterns_take_precedence() -> None:
    from packages.llm_chat.chat_message import _semantic_injection_types

    style = SimpleNamespace(
        matched_examples=[],
        behavior_patterns=[object()],
        continuation_patterns=[],
        behavior_strategies=[SimpleNamespace(scene="闲聊", action="顺着接一句")],
        active_pipeline="v3",
        prompt_block="不注入",
    )

    assert _semantic_injection_types(style) == ["behavior_pattern"]


def test_semantic_injection_types_ignore_content_removed_by_prompt_sanitization() -> None:
    from packages.llm_chat.chat_message import _semantic_injection_types

    style = SimpleNamespace(
        matched_examples=[],
        behavior_patterns=[],
        continuation_patterns=[],
        behavior_strategies=[SimpleNamespace(scene="\x00", action="接一句")],
        active_pipeline="v2",
        prompt_block="\x00",
    )

    assert _semantic_injection_types(style) == []


@pytest.mark.parametrize(
    ("section", "field"),
    [
        ("person_facts", "auto_person_facts_injected_count"),
        ("mid_term", "personal_old_topics_injected_count"),
    ],
)
@pytest.mark.parametrize("mode", ["disable", "replace"])
def test_actual_context_injection_counts_exclude_replaced_or_disabled_sections(section, field, mode) -> None:
    from packages.llm_chat.chat_message import actual_context_injection_counts

    context = SimpleNamespace(
        auto_person_facts_injected_count=2,
        personal_old_topics_injected_count=3,
    )

    counts = actual_context_injection_counts(
        context,
        {section: {"mode": mode, "content": "MANUAL-SECTION-SENTINEL"}},
    )

    assert counts[field] == 0
    assert "MANUAL-SECTION-SENTINEL" not in json.dumps(counts)
    other = "personal_old_topics_injected_count" if section == "person_facts" else "auto_person_facts_injected_count"
    assert counts[other] == (3 if other == "personal_old_topics_injected_count" else 2)


def test_actual_context_injection_counts_keep_append_auto_items_and_unknowns_missing() -> None:
    from packages.llm_chat.chat_message import actual_context_injection_counts

    counts = actual_context_injection_counts(
        SimpleNamespace(
            auto_person_facts_injected_count=0,
            personal_old_topics_injected_count=2,
        ),
        {"person_facts": {"mode": "append", "content": "MANUAL-SECTION-SENTINEL"}},
    )
    unknown = actual_context_injection_counts(SimpleNamespace(), {})

    assert counts == {
        "auto_person_facts_injected_count": 0,
        "personal_old_topics_injected_count": 2,
    }
    assert unknown == {
        "auto_person_facts_injected_count": None,
        "personal_old_topics_injected_count": None,
    }


def test_build_recent_reply_variation_hint_flags_repeated_structure_without_exact_duplicate() -> None:
    turns = [
        LlmChatTurn(role="assistant", content="其实这事可以慢慢来，你先别急。", user_id=1, created_at=1),
        LlmChatTurn(role="assistant", content="感觉这事不用一下说满，你先收一收。", user_id=1, created_at=2),
        LlmChatTurn(role="assistant", content="确实不用讲太整套，你先按这个做。", user_id=1, created_at=3),
    ]

    hint = build_recent_reply_variation_hint(turns)

    assert "最近几轮别再用这些开头" in hint
    assert "最近解释偏满，这轮优先短一点，像顺手接一句" in hint
    assert "最近句式有点一个模子" in hint


def test_build_recent_reply_variation_hint_flags_repeated_laugh_opener() -> None:
    turns = [
        LlmChatTurn(role="assistant", content="哈哈，这事还真挺怪。", user_id=1, created_at=1),
        LlmChatTurn(role="assistant", content="哈哈，先别急。", user_id=1, created_at=2),
        LlmChatTurn(role="assistant", content="哈哈哈，你这波也太巧了。", user_id=1, created_at=3),
    ]

    hint = build_recent_reply_variation_hint(turns)

    assert "最近几轮别再用这些开头：哈哈类" in hint


def test_build_recent_reply_variation_hint_flags_repeated_sigh_opener() -> None:
    turns = [
        LlmChatTurn(role="assistant", content="欸，这也太巧了。", user_id=1, created_at=1),
        LlmChatTurn(role="assistant", content="哎，先别急。", user_id=1, created_at=2),
        LlmChatTurn(role="assistant", content="唉，你这波真离谱。", user_id=1, created_at=3),
    ]

    hint = build_recent_reply_variation_hint(turns)

    assert "最近几轮别再用这些开头：语气词类" in hint


def test_build_recent_reply_variation_hint_flags_generic_prefix_cluster() -> None:
    turns = [
        LlmChatTurn(role="assistant", content="行吧，那就先这样。", user_id=1, created_at=1),
        LlmChatTurn(role="assistant", content="行吧，你先忙。", user_id=1, created_at=2),
        LlmChatTurn(role="assistant", content="行吧，回头再说。", user_id=1, created_at=3),
    ]

    hint = build_recent_reply_variation_hint(turns)

    assert "最近几轮别再用这些开头：行吧" in hint


def test_build_injection_snapshot_uses_only_selected_json_safe_sources() -> None:
    from packages.llm_chat.chat_message import build_injection_snapshot
    from pallas.product.llm.repeater_semantic_style import SemanticStyleDirectPair, SemanticStyleResolution

    snapshot = build_injection_snapshot(
        ambient_turns=[
            {
                "turn_id": "ambient:1",
                "user_id": 2,
                "text_hash": "hash",
                "text_preview": "群友说的话",
            }
        ],
        semantic_style=SemanticStyleResolution(
            matched_examples=[("触发", "回复")],
            matched_example_sources=[
                SemanticStyleDirectPair(trigger_text="触发", reply_text="回复", source_example_id="semantic-1")
            ],
        ),
        hybrid_retrieval_trace={
            "memory": {
                "entries": [
                    {
                        "entry_id": "memory:1",
                        "source": "teach",
                        "score": 90,
                        "text_hash": "memory-hash",
                        "text_preview": "记忆",
                    }
                ]
            }
        },
        knowledge_retrieval_trace={"chunks": [{"source_id": "faq", "chunk_id": "faq:1", "title": "帮助", "score": 80}]},
        learned_self_aliases=["小牛"],
        group_style_profile={"profile_ref": "1:2:group_chat", "sample_count": 4},
    )

    assert snapshot == {
        "ambient_turns": [{"turn_id": "ambient:1", "user_id": 2, "text_hash": "hash", "text_preview": "群友说的话"}],
        "semantic_examples": [{"example_id": "semantic-1", "trigger": "触发", "reply": "回复"}],
        "memory_entries": [
            {
                "entry_id": "memory:1",
                "source": "teach",
                "score": 90,
                "text_hash": "memory-hash",
                "text_preview": "记忆",
            }
        ],
        "knowledge_chunks": [{"source_id": "faq", "chunk_id": "faq:1", "title": "帮助", "score": 80}],
        "self_aliases": [{"alias": "小牛", "origin": "persona_self_alias"}],
        "style_profile": {"profile_ref": "1:2:group_chat", "sample_count": 4},
    }
    json.dumps(snapshot)


def test_build_injection_snapshot_keeps_only_prompted_semantic_pairs_with_stable_fallback_id() -> None:
    from packages.llm_chat.chat_message import build_injection_snapshot
    from pallas.product.llm.repeater_semantic_style import SemanticStyleDirectPair

    snapshot = build_injection_snapshot(
        ambient_turns=[],
        semantic_examples=[("第一句", "第一回"), ("第二句", "第二回")],
        semantic_example_sources=[
            SemanticStyleDirectPair(trigger_text="第一句", reply_text="第一回", source_example_id="native-1"),
            SemanticStyleDirectPair(trigger_text="第二句", reply_text="第二回"),
            SemanticStyleDirectPair(trigger_text="第三句", reply_text="第三回", source_example_id="native-3"),
        ],
        hybrid_retrieval_trace={},
        knowledge_retrieval_trace={},
        learned_self_aliases=[],
        group_style_profile=None,
    )

    assert snapshot["semantic_examples"][0] == {
        "example_id": "native-1",
        "trigger": "第一句",
        "reply": "第一回",
    }
    assert snapshot["semantic_examples"][1]["trigger"] == "第二句"
    assert snapshot["semantic_examples"][1]["reply"] == "第二回"
    assert str(snapshot["semantic_examples"][1]["example_id"]).startswith("semantic:")
    assert len(snapshot["semantic_examples"]) == 2


def test_semantic_snapshot_fallback_id_matches_feedback_filter(tmp_path, monkeypatch) -> None:
    from packages.llm_chat.chat_message import build_injection_snapshot
    from pallas.product.llm.injection_feedback import apply_negative_outcome
    from pallas.product.llm.repeater_semantic_style import (
        SemanticStyleDirectPair,
        filter_semantic_style_pairs_by_feedback,
        semantic_style_source_example_id,
    )

    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    monkeypatch.setattr("pallas.product.llm.injection_feedback.time.time", lambda: 100)
    pair = SemanticStyleDirectPair(trigger_text="触发", reply_text="回复")
    snapshot = build_injection_snapshot(
        ambient_turns=[],
        semantic_examples=[("触发", "回复")],
        semantic_example_sources=[pair],
        hybrid_retrieval_trace={},
        knowledge_retrieval_trace={},
        learned_self_aliases=[],
        group_style_profile=None,
    )
    source_id = str(snapshot["semantic_examples"][0]["example_id"])
    assert source_id == semantic_style_source_example_id(pair)
    for index in range(2):
        apply_negative_outcome(
            outcome_id=f"fallback-{index}",
            bot_id=99,
            group_id=42,
            reply_text="不合适",
            injection_snapshot={"semantic_examples": [{"example_id": source_id, "reply": "回复"}]},
            now=100,
        )

    assert filter_semantic_style_pairs_by_feedback([pair], bot_id=99, group_id=42) == []


def test_trim_prepared_messages_drops_ambient_snapshot_when_budget_removes_ambient() -> None:
    from packages.llm_chat.chat_message import trim_prepared_messages_for_snapshot
    from pallas.product.llm.models import ChatCompletionMessage

    ambient = [{"turn_id": "ambient:1", "user_id": 2, "text_hash": "hash", "text_preview": "群友说的话"}]
    _messages, captured_ambient = trim_prepared_messages_for_snapshot(
        [
            ChatCompletionMessage(role="user", content="【群环境摘录】\n群友说的话", source_token="ambient:actual"),
            ChatCompletionMessage(role="user", content="【用户消息】当前提问"),
        ],
        ambient_turns=ambient,
        ambient_message_token="ambient:actual",
        system_prompt="系统提示很长",
        budget_chars=18,
    )

    assert captured_ambient == []


def test_trim_prepared_messages_uses_ambient_token_not_marker_text() -> None:
    from packages.llm_chat.chat_message import trim_prepared_messages_for_snapshot
    from pallas.product.llm.models import ChatCompletionMessage

    ambient = [{"turn_id": "ambient:1"}]
    _messages, captured_ambient = trim_prepared_messages_for_snapshot(
        [
            ChatCompletionMessage(role="user", content="【群环境摘录】\n真实环境", source_token="ambient:actual"),
            ChatCompletionMessage(role="user", content="用户复述：【群环境摘录】"),
        ],
        ambient_turns=ambient,
        ambient_message_token="ambient:actual",
        system_prompt="系统提示很长",
        budget_chars=20,
    )

    assert captured_ambient == []


def test_llm_chat_rule_accepts_federated_alias_winner(monkeypatch: pytest.MonkeyPatch) -> None:
    from packages.llm_chat import chat_message as mod

    event = SimpleNamespace(
        to_me=False,
        _pallas_llm_alias_hard_trigger=True,
        raw_message="泰坦牛牛吃饭了没",
        get_plaintext=lambda: "泰坦牛牛吃饭了没",
    )

    monkeypatch.setattr(mod, "is_llm_chat_service_enabled", lambda: True)

    assert mod.llm_chat_rule(event) is True


def test_llm_chat_rule_accepts_group_vision_message_without_perception(monkeypatch: pytest.MonkeyPatch) -> None:
    from nonebot.adapters.onebot.v11 import GroupMessageEvent, Message

    from packages.llm_chat import chat_message as mod
    from pallas.product.llm.config import LlmConfig

    raw_message = "[CQ:image,file=photo,url=https://example.com/a.png] 看这个"
    event = GroupMessageEvent(
        time=1,
        self_id=10001,
        post_type="message",
        message_type="group",
        sub_type="normal",
        message_id=40004,
        user_id=30003,
        message=Message(raw_message),
        raw_message=raw_message,
        font=0,
        sender={"user_id": 30003, "nickname": "兔兔", "card": "", "role": "member"},
        group_id=20002,
    )

    monkeypatch.setattr(mod, "is_llm_chat_service_enabled", lambda: True)
    monkeypatch.setattr(
        mod,
        "get_llm_config",
        lambda: LlmConfig(
            llm_speak_perception_enabled=False,
            llm_speak_mention_enabled=False,
            llm_speak_ambient_enabled=False,
            llm_speak_followup_enabled=False,
        ),
    )

    assert mod.llm_chat_rule(event) is True


@pytest.mark.asyncio
async def test_resolve_speak_aliases_caches_bot_persona(monkeypatch: pytest.MonkeyPatch) -> None:
    from packages.llm_chat import chat_message as mod

    repo = SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(persona={"self_aliases": ["牛牛"]})))
    monkeypatch.setattr("pallas.core.foundation.db.make_bot_config_repository", lambda: repo)
    monkeypatch.setattr(mod, "resolve_login_nickname", AsyncMock(return_value=""))
    monkeypatch.setattr(mod, "resolve_cached_login_nickname", lambda _bot_id: "")
    monkeypatch.setattr(mod, "resolve_managed_display_name", lambda _bot_id: "")
    mod.clear_speak_alias_cache_for_tests()

    assert await mod._resolve_speak_aliases(10001) == ["牛牛"]
    assert await mod._resolve_speak_aliases(10001) == ["牛牛"]

    repo.get.assert_awaited_once_with(10001)


@pytest.mark.asyncio
async def test_handle_llm_chat_skips_empty_to_me_without_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    from packages.llm_chat import chat_message as mod

    event = SimpleNamespace(
        to_me=True,
        self_id="10001",
        group_id=20002,
        user_id=30003,
        message_id=40004,
        time=123456,
        reply=None,
        raw_message="[CQ:at,qq=10001]",
        get_plaintext=lambda: "",
        get_message=lambda: "",
        get_session_id=lambda: "group_20002_30003",
    )
    bot = SimpleNamespace(self_id="10001")

    send_mock = AsyncMock()
    submit_mock = AsyncMock()

    monkeypatch.setattr(mod, "is_llm_chat_service_enabled", lambda: True)
    monkeypatch.setattr(mod.llm_chat_msg, "send", send_mock)
    monkeypatch.setattr(mod, "submit_chat_task", submit_mock)

    await mod.handle_llm_chat(bot, event)

    send_mock.assert_not_awaited()
    submit_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_handle_llm_chat_sends_low_value_direct_social_to_turn_decision(
    monkeypatch: pytest.MonkeyPatch,
    capture_create_task: list[object],
) -> None:
    from packages.llm_chat import chat_message as mod
    from pallas.product.llm.config import LlmConfig

    event = SimpleNamespace(
        to_me=True,
        group_id=20002,
        user_id=30003,
        reply=None,
        get_plaintext=lambda: "你好",
        get_message=lambda: "[CQ:at,qq=10001] 你好",
        get_session_id=lambda: "group_20002_30003",
    )
    bot = SimpleNamespace(self_id="10001")

    monkeypatch.setattr(mod, "is_llm_chat_service_enabled", lambda: True)
    monkeypatch.setattr(
        mod,
        "get_llm_chat_config",
        lambda: SimpleNamespace(llm_chat_system_prompt_path="", llm_chat_min_priority=40),
    )
    monkeypatch.setattr(mod, "get_llm_config", lambda: LlmConfig(llm_chat_enabled=True))
    monkeypatch.setattr(
        mod,
        "build_persona_llm_context",
        AsyncMock(return_value=(SimpleNamespace(system="sys", metadata=SimpleNamespace(persona={})), None, None)),
    )
    monkeypatch.setattr(
        mod,
        "evaluate_llm_reply_gate_result",
        lambda *_args, **_kwargs: SimpleNamespace(decision="proceed", reason=""),
    )
    monkeypatch.setattr(mod, "check_llm_chat_gate", AsyncMock(return_value=None))
    monkeypatch.setattr(mod, "list_user_llm_messages", AsyncMock(return_value=[]))
    monkeypatch.setattr(mod, "latest_llm_assistant_reply", AsyncMock(return_value=""))
    monkeypatch.setattr(
        mod,
        "load_recent_bot_plain_replies",
        AsyncMock(return_value=[]),
    )
    turn_decision = AsyncMock(side_effect=AssertionError("explicit trigger must reach current-turn decision"))
    monkeypatch.setattr(mod, "decide_current_turn_with_model", turn_decision)
    submit_mock = AsyncMock()
    monkeypatch.setattr(mod, "submit_chat_task", submit_mock)

    await mod.handle_llm_chat(bot, event)
    assert len(capture_create_task) == 1
    await capture_create_task[0]

    turn_decision.assert_awaited_once()
    submit_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_handle_llm_chat_dispatch_low_engagement_on_rule_pass_without_model_enabled(
    monkeypatch: pytest.MonkeyPatch,
    capture_create_task: list[object],
) -> None:
    from packages.llm_chat import chat_message as mod
    from pallas.product.llm.config import LlmConfig
    from pallas.product.llm.current_turn_decision import (
        CurrentTurnAction,
        CurrentTurnDecision,
        CurrentTurnDecisionTrace,
        CurrentTurnSocialAction,
    )
    from pallas.product.llm.low_engagement import clear_low_engagement_last_used

    clear_low_engagement_last_used()

    event = SimpleNamespace(
        to_me=False,
        group_id=20002,
        user_id=30003,
        message_id=40004,
        time=123456,
        reply=None,
        get_plaintext=lambda: "哈哈哈哈哈",
        get_message=lambda: "哈哈哈哈哈",
        get_session_id=lambda: "group_20002_30003",
    )
    bot = SimpleNamespace(self_id="10001")

    captured: list[str] = []

    async def fake_send(text: str) -> None:
        captured.append(text)

    monkeypatch.setattr(mod, "is_llm_chat_service_enabled", lambda: True)
    monkeypatch.setattr(
        mod,
        "get_llm_chat_config",
        lambda: SimpleNamespace(llm_chat_system_prompt_path="", llm_chat_min_priority=40),
    )
    llm_cfg = LlmConfig(
        llm_chat_enabled=True,
        llm_current_turn_decision_enabled=False,
        llm_speak_followup_enabled=False,
        llm_speak_perception_enabled=False,
    )
    monkeypatch.setattr(mod, "get_llm_config", lambda: llm_cfg)
    monkeypatch.setattr(
        mod,
        "build_persona_llm_context",
        AsyncMock(return_value=(SimpleNamespace(system="sys", metadata=SimpleNamespace(persona={})), None, None)),
    )
    monkeypatch.setattr(
        mod,
        "evaluate_llm_reply_gate_result",
        lambda *_args, **_kwargs: SimpleNamespace(decision="proceed", reason=""),
    )
    monkeypatch.setattr(
        mod,
        "evaluate_reply_necessity_gate",
        lambda *_args, **_kwargs: SimpleNamespace(decision="proceed", score=80, detail="test"),
    )
    monkeypatch.setattr(mod, "check_llm_chat_gate", AsyncMock(return_value=None))
    monkeypatch.setattr(mod, "list_user_llm_messages", AsyncMock(return_value=[]))
    monkeypatch.setattr(mod, "latest_llm_assistant_reply", AsyncMock(return_value=""))
    monkeypatch.setattr(
        mod,
        "load_recent_bot_plain_replies",
        AsyncMock(return_value=[]),
    )

    rule_pass = CurrentTurnDecision(
        action=CurrentTurnAction.PASS,
        social_action=CurrentTurnSocialAction.ACK,
        delivery_style=mod.CurrentTurnDeliveryStyle.PLAIN,
        reply_message_id=None,
        trace=CurrentTurnDecisionTrace(
            action=CurrentTurnAction.PASS,
            social_action=CurrentTurnSocialAction.ACK,
            delivery_style=mod.CurrentTurnDeliveryStyle.PLAIN,
            source="rule",
            reason="rule_low_value_social_pass",
        ),
    )
    monkeypatch.setattr(mod, "decide_current_turn_with_model", AsyncMock(return_value=rule_pass))
    submit_mock = AsyncMock()
    monkeypatch.setattr(mod, "submit_chat_task", submit_mock)

    dispatch_mock = AsyncMock(return_value=True)
    monkeypatch.setattr("pallas.product.llm.low_engagement.dispatch_low_engagement", dispatch_mock)
    monkeypatch.setattr(mod.llm_chat_msg, "send", fake_send)

    from packages.repeater import opportunity_trace

    traced: list[dict[str, object]] = []

    def fake_append(payload: dict[str, object]) -> None:
        traced.append(payload)

    monkeypatch.setattr(opportunity_trace, "append_conversation_decision_trace", fake_append)

    await mod.handle_llm_chat(bot, event)
    assert len(capture_create_task) == 1
    await capture_create_task[0]

    dispatch_mock.assert_awaited_once()
    submit_mock.assert_not_awaited()

    _, kwargs = dispatch_mock.await_args
    assert kwargs["bot_id"] == 10001
    assert kwargs["group_id"] == 20002
    assert kwargs["user_id"] == 30003
    assert kwargs["recent_bot_reply_count"] == 0
    assert kwargs["send_message"] is fake_send


@pytest.mark.asyncio
async def test_handle_llm_chat_dispatch_low_engagement_on_necessity_skip(
    monkeypatch: pytest.MonkeyPatch,
    capture_create_task: list[object],
) -> None:
    from packages.llm_chat import chat_message as mod
    from pallas.product.llm.config import LlmConfig
    from pallas.product.llm.low_engagement import clear_low_engagement_last_used

    clear_low_engagement_last_used()

    event = SimpleNamespace(
        to_me=False,
        group_id=20002,
        user_id=30003,
        message_id=40004,
        time=123456,
        reply=None,
        get_plaintext=lambda: "哈哈哈哈哈",
        get_message=lambda: "哈哈哈哈哈",
        get_session_id=lambda: "group_20002_30003",
    )
    bot = SimpleNamespace(self_id="10001")

    captured: list[str] = []

    async def fake_send(text: str) -> None:
        captured.append(text)

    monkeypatch.setattr(mod, "is_llm_chat_service_enabled", lambda: True)
    monkeypatch.setattr(
        mod,
        "get_llm_chat_config",
        lambda: SimpleNamespace(llm_chat_system_prompt_path="", llm_chat_min_priority=40),
    )
    llm_cfg = LlmConfig(
        llm_chat_enabled=True,
        llm_current_turn_decision_enabled=False,
        llm_speak_followup_enabled=False,
        llm_speak_perception_enabled=False,
    )
    monkeypatch.setattr(mod, "get_llm_config", lambda: llm_cfg)
    monkeypatch.setattr(
        mod,
        "build_persona_llm_context",
        AsyncMock(return_value=(SimpleNamespace(system="sys", metadata=SimpleNamespace(persona={})), None, None)),
    )
    monkeypatch.setattr(
        mod,
        "evaluate_llm_reply_gate_result",
        lambda *_args, **_kwargs: SimpleNamespace(decision="proceed", reason=""),
    )
    monkeypatch.setattr(
        mod,
        "evaluate_reply_necessity_gate",
        lambda *_args, **_kwargs: SimpleNamespace(decision="skip", score=-20, detail="low_social-35"),
    )
    monkeypatch.setattr(mod, "check_llm_chat_gate", AsyncMock(return_value=None))
    monkeypatch.setattr(mod, "list_user_llm_messages", AsyncMock(return_value=[]))
    monkeypatch.setattr(mod, "latest_llm_assistant_reply", AsyncMock(return_value=""))
    monkeypatch.setattr(
        mod,
        "load_recent_bot_plain_replies",
        AsyncMock(return_value=[]),
    )
    submit_mock = AsyncMock()
    monkeypatch.setattr(mod, "submit_chat_task", submit_mock)

    dispatch_mock = AsyncMock(return_value=True)
    monkeypatch.setattr("pallas.product.llm.low_engagement.dispatch_low_engagement", dispatch_mock)
    monkeypatch.setattr(mod.llm_chat_msg, "send", fake_send)

    from packages.repeater import opportunity_trace

    traced: list[dict[str, object]] = []

    def fake_append(payload: dict[str, object]) -> None:
        traced.append(payload)

    monkeypatch.setattr(opportunity_trace, "append_conversation_decision_trace", fake_append)

    await mod.handle_llm_chat(bot, event)
    assert len(capture_create_task) == 1
    await capture_create_task[0]

    dispatch_mock.assert_awaited_once()
    submit_mock.assert_not_awaited()

    _, kwargs = dispatch_mock.await_args
    assert kwargs["bot_id"] == 10001
    assert kwargs["group_id"] == 20002
    assert kwargs["user_id"] == 30003
    assert kwargs["recent_bot_reply_count"] == 0
    assert kwargs["send_message"] is fake_send


@pytest.mark.asyncio
async def test_handle_llm_chat_necessity_skip_hard_silent_does_not_dispatch(
    monkeypatch: pytest.MonkeyPatch,
    capture_create_task: list[object],
) -> None:
    from packages.llm_chat import chat_message as mod
    from pallas.product.llm.config import LlmConfig

    event = SimpleNamespace(
        to_me=False,
        group_id=20002,
        user_id=30003,
        message_id=40004,
        time=123456,
        reply=None,
        get_plaintext=lambda: "😄😄😄",
        get_message=lambda: "😄😄😄",
        get_session_id=lambda: "group_20002_30003",
    )
    bot = SimpleNamespace(self_id="10001")

    monkeypatch.setattr(mod, "is_llm_chat_service_enabled", lambda: True)
    monkeypatch.setattr(
        mod,
        "get_llm_chat_config",
        lambda: SimpleNamespace(llm_chat_system_prompt_path="", llm_chat_min_priority=40),
    )
    llm_cfg = LlmConfig(
        llm_chat_enabled=True,
        llm_current_turn_decision_enabled=False,
        llm_speak_followup_enabled=False,
        llm_speak_perception_enabled=False,
    )
    monkeypatch.setattr(mod, "get_llm_config", lambda: llm_cfg)
    monkeypatch.setattr(
        mod,
        "build_persona_llm_context",
        AsyncMock(return_value=(SimpleNamespace(system="sys", metadata=SimpleNamespace(persona={})), None, None)),
    )
    monkeypatch.setattr(
        mod,
        "evaluate_llm_reply_gate_result",
        lambda *_args, **_kwargs: SimpleNamespace(decision="proceed", reason=""),
    )
    monkeypatch.setattr(
        mod,
        "evaluate_reply_necessity_gate",
        lambda *_args, **_kwargs: SimpleNamespace(decision="skip", score=-60, detail="noise-40"),
    )
    monkeypatch.setattr(mod, "check_llm_chat_gate", AsyncMock(return_value=None))
    monkeypatch.setattr(mod, "list_user_llm_messages", AsyncMock(return_value=[]))
    monkeypatch.setattr(mod, "latest_llm_assistant_reply", AsyncMock(return_value=""))
    monkeypatch.setattr(
        mod,
        "load_recent_bot_plain_replies",
        AsyncMock(return_value=[]),
    )
    submit_mock = AsyncMock()
    monkeypatch.setattr(mod, "submit_chat_task", submit_mock)

    dispatch_mock = AsyncMock(return_value=True)
    monkeypatch.setattr("pallas.product.llm.low_engagement.dispatch_low_engagement", dispatch_mock)

    await mod.handle_llm_chat(bot, event)
    assert len(capture_create_task) == 1
    await capture_create_task[0]

    dispatch_mock.assert_not_awaited()
    submit_mock.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("target_message_id", "current_message_id"),
    [(40003, 40004), (-40003, -40004)],
    ids=["positive", "negative"],
)
async def test_handle_llm_chat_replied_recent_candidate_reaches_necessity_gate(
    monkeypatch: pytest.MonkeyPatch,
    capture_create_task: list[object],
    target_message_id: int,
    current_message_id: int,
) -> None:
    from packages.llm_chat import chat_message as mod
    from pallas.product.llm.config import LlmConfig
    from pallas.product.llm.reply_target_candidates import (
        clear_reply_target_candidates,
        record_reply_target_candidate,
    )

    clear_reply_target_candidates()
    record_reply_target_candidate(
        group_id=20002,
        message_id=target_message_id,
        sender_id=30004,
        text="笑死我了",
    )

    event = SimpleNamespace(
        to_me=False,
        group_id=20002,
        user_id=30003,
        message_id=current_message_id,
        time=123456,
        raw_message=f"[CQ:reply,id={target_message_id}] 笑死我了",
        get_plaintext=lambda: "笑死我了",
        get_message=lambda: f"[CQ:reply,id={target_message_id}] 笑死我了",
        get_session_id=lambda: "group_20002_30003",
    )
    bot = SimpleNamespace(self_id="10001")
    turn_inputs = []
    real_turn_decision = mod.decide_current_turn_with_model

    async def capture_turn_decision(turn, **kwargs):
        turn_inputs.append(turn)
        return await real_turn_decision(turn, **kwargs)

    monkeypatch.setattr(mod, "decide_current_turn_with_model", capture_turn_decision)

    monkeypatch.setattr(mod, "is_llm_chat_service_enabled", lambda: True)
    monkeypatch.setattr(
        mod,
        "get_llm_chat_config",
        lambda: SimpleNamespace(llm_chat_system_prompt_path="", llm_chat_min_priority=40),
    )
    llm_cfg = LlmConfig(
        llm_chat_enabled=True,
        llm_current_turn_decision_enabled=False,
        llm_speak_followup_enabled=False,
        llm_speak_perception_enabled=False,
    )
    monkeypatch.setattr(mod, "get_llm_config", lambda: llm_cfg)
    monkeypatch.setattr(
        mod,
        "build_persona_llm_context",
        AsyncMock(return_value=(SimpleNamespace(system="sys", metadata=SimpleNamespace(persona={})), None, None)),
    )
    monkeypatch.setattr(
        mod,
        "evaluate_llm_reply_gate_result",
        lambda *_args, **_kwargs: SimpleNamespace(decision="proceed", reason=""),
    )
    # 好感度检索读真实关系库，会读到前序用例落库的状态并左右 gate 判定：
    # 固定为 None，保证本用例对 necessity gate 的断言只取决于事件本身。
    monkeypatch.setattr(
        "pallas.product.llm.memory.relationship_store.retrieve_relationship_profile",
        AsyncMock(return_value=None),
    )
    gate_kwargs: dict[str, object] = {}
    real_gate = mod.evaluate_reply_necessity_gate

    def fake_gate(**kwargs):
        gate_kwargs.update(kwargs)
        return real_gate(**kwargs)

    monkeypatch.setattr(mod, "evaluate_reply_necessity_gate", fake_gate)
    # should_emit_quote 按群概率决定是否走 QUOTE 回复：固定为 False，
    # 保证用例稳定落在 PASS → necessity gate → 低活跃度路径上。
    monkeypatch.setattr(
        "pallas.product.llm.reply_target_candidates.should_emit_quote",
        lambda group_id: False,
    )
    monkeypatch.setattr(mod, "check_llm_chat_gate", AsyncMock(return_value=None))
    monkeypatch.setattr(mod, "list_user_llm_messages", AsyncMock(return_value=[]))
    monkeypatch.setattr(mod, "latest_llm_assistant_reply", AsyncMock(return_value=""))
    monkeypatch.setattr(
        mod,
        "load_recent_bot_plain_replies",
        AsyncMock(return_value=["笑死我了"]),
    )
    submit_mock = AsyncMock(return_value=SimpleNamespace(ok=True, task_id="ai-task-1", status="queued"))
    monkeypatch.setattr(mod, "submit_chat_task", submit_mock)
    dispatch_mock = AsyncMock(return_value=True)
    monkeypatch.setattr("pallas.product.llm.low_engagement.dispatch_low_engagement", dispatch_mock)

    await mod.handle_llm_chat(bot, event)
    assert len(capture_create_task) == 1
    await capture_create_task[0]

    assert gate_kwargs.get("replied_recent_message") is True
    assert len(turn_inputs) == 1
    assert turn_inputs[0].reply_to_message_id == target_message_id
    assert [item.message_id for item in turn_inputs[0].reply_candidates] == [
        target_message_id,
        current_message_id,
    ]
    dispatch_mock.assert_awaited_once()
    submit_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_handle_llm_chat_submits_required_tool_intent_despite_low_social_score(
    monkeypatch: pytest.MonkeyPatch,
    capture_create_task: list[object],
) -> None:
    from packages.llm_chat import chat_message as mod
    from pallas.product.llm.config import LlmConfig
    from pallas.product.llm.current_turn_decision import (
        CurrentTurnAction,
        CurrentTurnDecision,
        CurrentTurnDecisionTrace,
        CurrentTurnSocialAction,
    )

    event = SimpleNamespace(
        to_me=True,
        group_id=20002,
        user_id=30003,
        message_id=40004,
        time=123456,
        reply=None,
        get_plaintext=lambda: "牛牛赞我",
        get_message=lambda: "[CQ:at,qq=10001] 牛牛赞我",
        get_session_id=lambda: "group_20002_30003",
    )
    bot = SimpleNamespace(self_id="10001")

    monkeypatch.setattr(mod, "is_llm_chat_service_enabled", lambda: True)
    monkeypatch.setattr(
        mod,
        "get_llm_chat_config",
        lambda: SimpleNamespace(llm_chat_system_prompt_path="", llm_chat_min_priority=40),
    )
    monkeypatch.setattr(mod, "get_llm_config", lambda: LlmConfig(llm_chat_enabled=True))
    monkeypatch.setattr(
        mod,
        "build_persona_llm_context",
        AsyncMock(return_value=(SimpleNamespace(system="sys", metadata=SimpleNamespace(persona={})), None, None)),
    )
    monkeypatch.setattr(
        mod,
        "evaluate_llm_reply_gate_result",
        lambda *_args, **_kwargs: SimpleNamespace(decision="proceed", reason=""),
    )
    monkeypatch.setattr(mod, "check_llm_chat_gate", AsyncMock(return_value=None))
    monkeypatch.setattr(mod, "refresh_llm_chat_cooldown", AsyncMock())
    monkeypatch.setattr(mod, "list_user_llm_messages", AsyncMock(return_value=[]))
    monkeypatch.setattr(mod, "latest_llm_assistant_reply", AsyncMock(return_value=""))
    monkeypatch.setattr(mod.TaskManager, "add_task", AsyncMock())
    monkeypatch.setattr(mod, "maybe_auto_save_episode", AsyncMock())
    monkeypatch.setattr(mod, "resolve_login_nickname", AsyncMock(return_value=""))
    monkeypatch.setattr(
        mod,
        "load_recent_bot_plain_replies",
        AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(
        mod,
        "assemble_tool_bundle",
        lambda **_kwargs: {
            "tools_enabled": True,
            "tool_schemas": [{"type": "function", "function": {"name": "interact.praise"}}],
            "tool_choice_prefer": "required",
        },
    )
    turn_decision = AsyncMock(
        return_value=CurrentTurnDecision(
            action=CurrentTurnAction.TOOL,
            social_action=CurrentTurnSocialAction.ANSWER,
            trace=CurrentTurnDecisionTrace(
                action=CurrentTurnAction.TOOL,
                social_action=CurrentTurnSocialAction.ANSWER,
                source="rule",
                reason="required_tool_intent",
            ),
        )
    )
    monkeypatch.setattr(mod, "decide_current_turn_with_model", turn_decision)
    monkeypatch.setattr(
        mod,
        "assemble_direct_chat_context",
        AsyncMock(
            return_value=SimpleNamespace(
                system_prompt="sys",
                knowledge_retrieval_trace={},
                hybrid_retrieval_trace={},
                relationship_trace={},
            )
        ),
    )
    monkeypatch.setattr(mod, "resolve_conversation_feature_level", lambda *_args: "full_conversation_kernel")
    monkeypatch.setattr(mod, "can_read_behavioral_learning", lambda *_args: False)
    submit_mock = AsyncMock(return_value=SimpleNamespace(ok=True, task_id="ai-task-1", status="queued"))
    monkeypatch.setattr(mod, "submit_chat_task", submit_mock)

    await mod.handle_llm_chat(bot, event)
    assert len(capture_create_task) == 1
    await capture_create_task[0]

    turn_decision.assert_awaited_once()
    submit_mock.assert_awaited_once()
    assert submit_mock.await_args.args[0].tool_metadata["tools_enabled"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("observation_enabled", [False, True], ids=["shadow-off", "shadow-on"])
@pytest.mark.parametrize(
    ("incoming_reply_id", "explicitly_addressed", "reply_lookup_text", "speak_trigger", "expect_followup_skip"),
    [
        pytest.param(40003, False, "", "ambient", False, id="other-user-reply"),
        pytest.param(40003, False, "引用回查的牛牛原话", "followup", False, id="bot-reply-context-hit"),
        pytest.param(70001, True, "复读的原话", "followup", False, id="explicit-mention-with-distinct-final-quote"),
        pytest.param(40003, False, "", "followup", True, id="other-user-followup-skipped"),
    ],
)
async def test_handle_llm_chat_records_route_and_fallback_meta(
    monkeypatch: pytest.MonkeyPatch,
    capture_create_task: list[object],
    observation_enabled: bool,
    incoming_reply_id: int,
    explicitly_addressed: bool,
    reply_lookup_text: str,
    speak_trigger: str,
    expect_followup_skip: bool,
) -> None:
    from packages.llm_chat import chat_message as mod
    from pallas.product.llm.config import LlmConfig
    from pallas.product.llm.event_observation import current_event_observation
    from pallas.product.llm.reply_target_candidates import (
        clear_reply_target_candidates,
        record_reply_target_candidate,
    )

    turn_events: list[dict[str, object]] = []
    monkeypatch.setattr(mod, "record_turn_event", lambda **fields: turn_events.append(fields))
    send_mock = AsyncMock()
    monkeypatch.setattr(mod.llm_chat_msg, "send", send_mock)
    clear_reply_target_candidates()
    record_reply_target_candidate(group_id=20002, message_id=40003, sender_id=30004, text="配置好像有问题")

    event = SimpleNamespace(
        to_me=explicitly_addressed,
        self_id="10001",
        group_id=20002,
        user_id=30003,
        message_id=40004,
        time=123456,
        raw_message=(
            f"[CQ:reply,id={incoming_reply_id}][CQ:at,qq=10001] 你还在吗"
            if explicitly_addressed
            else f"[CQ:reply,id={incoming_reply_id}] 你还在吗"
        ),
        get_plaintext=lambda: "你还在吗",
        get_message=lambda: "[CQ:at,qq=10001] 你还在吗" if explicitly_addressed else "你还在吗",
        get_session_id=lambda: "group_20002_30003",
    )
    bot = SimpleNamespace(self_id="10001")

    added: dict[str, object] = {}

    async def fake_add_task(task_id: str, payload: dict) -> None:
        added["task_id"] = task_id
        added["payload"] = payload

    monkeypatch.setattr(mod, "is_llm_chat_service_enabled", lambda: True)
    monkeypatch.setattr(
        mod,
        "get_llm_chat_config",
        lambda: SimpleNamespace(
            llm_chat_system_prompt_path="",
            llm_chat_min_priority=40,
        ),
    )
    llm_cfg = LlmConfig(
        llm_memory_rag_enabled=False,
        llm_relationship_notes_enabled=False,
        llm_chat_enabled=True,
        llm_chat_cooldown_sec=3,
        llm_chat_queue_merge=True,
        llm_speak_followup_enabled=True,
        llm_speak_followup_window_sec=30,
        llm_speak_followup_max_total_sec=120,
        llm_speak_perception_enabled=True,
        llm_speak_mention_enabled=True,
    )
    monkeypatch.setattr(mod, "get_llm_config", lambda: llm_cfg)
    monkeypatch.setattr(mod, "in_followup_window", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(mod, "_resolve_speak_aliases", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        "pallas.product.llm.ambient_turn_window.note_ambient_turn_and_should_flush",
        lambda **_kwargs: (True, None),
    )
    monkeypatch.setattr(
        "pallas.product.llm.speak_perception.text_mentions_aliases",
        lambda *_args, **_kwargs: False,
    )
    monkeypatch.setattr(
        mod,
        "evaluate_speak_perception",
        lambda **_kwargs: SimpleNamespace(should_speak=True, reason=speak_trigger, score=80),
    )
    # 措辞提示并入 prepared_messages：至少返回当前用户轮，模拟真实最小消息集。
    monkeypatch.setattr(
        mod,
        "build_llm_chat_messages",
        AsyncMock(return_value=[ChatCompletionMessage(role="user", content="你还在吗")]),
    )
    monkeypatch.setattr(
        mod,
        "build_persona_llm_context",
        AsyncMock(
            return_value=(
                SimpleNamespace(
                    system="sys",
                    sections=SimpleNamespace(
                        base="核心人格",
                        self_identity="【同伴牛牛】\n你不是其他牛牛。",
                    ),
                    metadata=SimpleNamespace(persona={}),
                ),
                None,
                None,
            )
        ),
    )
    decision_called: list[bool] = []
    current_reply_relation = (
        f"【牛牛刚才说】\n{reply_lookup_text}\n【当前引用关系】当前消息引用的是牛牛刚才发出的内容，按接着这段对话理解。"
        if reply_lookup_text
        else (
            "【当前引用关系】当前消息引用的是群内另一位发言者；引用关系本身不表示在对牛牛说话，"
            "只有当前消息另有点名或直问牛牛时才按对牛牛说话理解。"
        )
    )

    async def fake_context(*_args, **kwargs) -> SimpleNamespace:
        assert decision_called, "current turn decision must run before context assembly"
        assert kwargs["allow_persistent_memory"] is True
        assert kwargs["group_timeline"] == f"【刚才的群聊】\n- 兔兔：还是笨蛋欸\n{current_reply_relation}"
        return SimpleNamespace(
            system_prompt="sys",
            knowledge_retrieval_trace={"hit_count": 1},
            hybrid_retrieval_trace={"sources": ["memory"]},
            relationship_trace={},
            auto_person_facts_injected_count=2,
            personal_old_topics_injected_count=1,
        )

    async def fake_current_turn_decision(turn, **_kwargs):
        decision_called.append(True)
        assert [item.message_id for item in turn.reply_candidates] == [40003, 40004]
        assert turn.reply_candidates[-1].is_current is True
        return SimpleNamespace(
            action=mod.CurrentTurnAction.REPLY,
            social_action="ACK",
            delivery_style="QUOTE",
            reply_message_id=40003,
            trace=SimpleNamespace(
                model_dump=lambda **_kwargs: {
                    "action": "REPLY",
                    "social_action": "ACK",
                    "source": "test",
                    "reason": "test",
                }
            ),
        )

    monkeypatch.setattr(mod, "decide_current_turn_with_model", fake_current_turn_decision)
    monkeypatch.setattr(mod, "assemble_direct_chat_context", fake_context)
    monkeypatch.setattr(mod, "load_chat_prompt_overrides", lambda *_args: {})
    timeline = AsyncMock(
        return_value=SimpleNamespace(
            text="【刚才的群聊】\n- 兔兔：还是笨蛋欸",
            images=(
                SimpleNamespace(
                    speaker="兔兔",
                    text="还是笨蛋欸",
                    url="https://example.com/a.png",
                ),
            ),
            snapshot_sources=((30004, 123455, "还是笨蛋欸"),),
        )
    )
    monkeypatch.setattr(mod, "build_recent_group_timeline_context", timeline)
    peer_ids = Mock(return_value=frozenset())
    monkeypatch.setattr(
        "pallas.product.llm.sender_identity.peer_bot_ids",
        peer_ids,
    )
    reply_context_lookup = Mock(return_value=reply_lookup_text)
    monkeypatch.setattr(mod, "lookup_bot_reply_context", reply_context_lookup, raising=False)
    monkeypatch.setattr(mod, "recent_group_bot_speaker", lambda **_kwargs: 10001, raising=False)
    monkeypatch.setattr(
        mod,
        "classify_behavior_scene",
        lambda **_kwargs: BehaviorScene.PROVOCATION,
    )
    monkeypatch.setattr(
        mod,
        "select_behavior_patterns",
        lambda **_kwargs: [
            BehaviorPattern(
                pattern_id="p1",
                scene=BehaviorScene.PROVOCATION,
                action=BehaviorAction.LIGHT_TEASE_AND_CLOSE,
                scope_group_id=20002,
                success_score=3,
            )
        ],
    )
    monkeypatch.setattr(mod, "GroupMessageEvent", SimpleNamespace)
    monkeypatch.setattr(mod, "resolve_conversation_feature_level", lambda *_args, **_kwargs: "full_conversation_kernel")
    monkeypatch.setattr(mod, "can_read_behavioral_learning", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        mod,
        "evaluate_llm_reply_gate_result",
        lambda *_args, **_kwargs: SimpleNamespace(decision="proceed", reason=""),
    )
    monkeypatch.setattr(mod, "check_llm_chat_gate", AsyncMock(return_value=None))
    monkeypatch.setattr(mod, "refresh_llm_chat_cooldown", AsyncMock())
    monkeypatch.setattr(
        mod,
        "merge_queued_chat",
        lambda *_args, **_kwargs: SimpleNamespace(text="你还在吗", merged=False),
    )
    monkeypatch.setattr(
        mod,
        "list_user_llm_messages",
        AsyncMock(
            return_value=[
                SimpleNamespace(role="assistant", content="其实就是这样", user_id=30003, created_at=1),
                SimpleNamespace(role="assistant", content="其实也行", user_id=30003, created_at=2),
                SimpleNamespace(role="assistant", content="其实差不多。", user_id=30003, created_at=3),
            ]
        ),
    )
    monkeypatch.setattr(mod, "latest_llm_assistant_reply", AsyncMock(return_value="上一句"))
    semantic_style_mock = Mock(
        return_value=SimpleNamespace(
            prompt_block="【本群表达校准】\n保持：短句轻怼。",
            matched_examples=[("又炸了", "没救了"), ("又卡了", "等会"), ("又挂了", "寄")],
            matched_example_sources=[
                SimpleNamespace(source_example_id="semantic:one"),
                SimpleNamespace(source_example_id=""),
                SimpleNamespace(source_example_id="semantic:three"),
            ],
            baseline_note="本群真人单条短气泡为主（占比约 100%）。",
            direct_candidate="没救了",
            source_example_id="semantic:source:1",
        )
    )
    monkeypatch.setattr(
        "pallas.product.llm.repeater_semantic_style.resolve_cached_semantic_style",
        semantic_style_mock,
    )
    monkeypatch.setattr(
        mod,
        "load_recent_bot_plain_replies",
        AsyncMock(return_value=["群内上一句", "群内更早一句"]),
    )
    submit_mock = AsyncMock(return_value=SimpleNamespace(ok=True, task_id="ai-task-1", status="queued"))
    monkeypatch.setattr(mod, "submit_chat_task", submit_mock)
    monkeypatch.setattr(mod.TaskManager, "add_task", fake_add_task)

    observation = SimpleNamespace(stages=[], prompt_hits=[])
    observation_token = current_event_observation.set(observation if observation_enabled else None)
    try:
        await mod.handle_llm_chat(bot, event)
        assert len(capture_create_task) == 1
        await capture_create_task[0]
    finally:
        current_event_observation.reset(observation_token)

    reply_context_lookup.assert_called_once_with(
        group_id=20002,
        bot_id=10001,
        message_id=incoming_reply_id,
    )
    if expect_followup_skip:
        assert added == {}
        assert decision_called == []
        timeline.assert_not_awaited()
        submit_mock.assert_not_awaited()
        send_mock.assert_not_awaited()
        skip_event = next(
            event for event in turn_events if event["stage"] == "reply_gate" and event["decision"] == "skip"
        )
        assert skip_event["reason"] == "followup_reply_to_other_sender"
        assert skip_event["speak_trigger"] == "followup"
        assert observation.stages == (
            [
                {
                    "stage": "reply_gate",
                    "status": "skipped",
                    "reason": "followup_reply_to_other_sender",
                }
            ]
            if observation_enabled
            else []
        )
        return

    payload = added["payload"]
    assert isinstance(payload, dict)
    assert payload["task_type"] == "llm_chat"
    assert payload["fallback_text"] == ""
    assert payload["llm_route"] == "plain_llm_chat"
    assert payload["last_reply_text"] == "上一句"
    assert payload["recent_reply_texts"] == ["群内上一句", "群内更早一句"]
    assert semantic_style_mock.call_args.kwargs["query_text"] == "你还在吗"
    assert semantic_style_mock.call_args.kwargs["recent_assistant_replies"] == ["群内上一句", "群内更早一句"]
    assert "variation_hint" not in payload
    assert payload["behavior_scene"] == "provocation"
    assert payload["behavior_pattern_ids"] == ["p1"]
    assert payload["behavior_actions"] == ["light_tease_and_close"]
    assert payload["behavior_hint"]
    assert "persona_affect_block" not in payload
    assert payload["current_turn_trace"]["social_action"] == "ACK"
    assert payload["reply_delivery_style"] == "QUOTE"
    assert payload["message_id"] == 40004
    assert payload["reply_to_message_id"] == 40003
    assert payload["reply_candidate_ids"] == [40003, 40004]
    assert payload["reply_total_length_band"] == "complete"
    submit_event = next(event for event in turn_events if event["stage"] == "submit")
    assert submit_event["auto_person_facts_injected_count"] == 2
    assert submit_event["personal_old_topics_injected_count"] == 1
    submit_request = submit_mock.await_args.args[0]
    assert submit_request.llm_rewrite_metadata["user_text"] == "你还在吗"
    assert submit_request.llm_rewrite_metadata["recent_group_bot_speaker"] == 10001
    assert submit_request.llm_rewrite_metadata["protocol_explicit_target"] is True
    assert submit_request.llm_rewrite_metadata["protocol_nickname_target"] is False
    assert submit_request.group_timeline_images == [
        {"speaker": "兔兔", "text": "还是笨蛋欸", "url": "https://example.com/a.png"},
    ]
    assert "【本轮表达去重】" not in submit_request.system_prompt
    assert "【本轮牛格塑形】" not in submit_request.system_prompt
    assert "【表达习惯参考】" not in submit_request.system_prompt
    assert "【收尾变化参考】" not in submit_request.system_prompt
    assert "【语料收尾参考】" not in submit_request.system_prompt
    assert "【本群表达校准】" not in submit_request.system_prompt
    assert "【群表达指导】" in submit_request.system_prompt
    assert "刚才的群聊" in submit_request.system_prompt
    assert "兔兔：还是笨蛋欸" in submit_request.system_prompt
    if reply_lookup_text:
        assert "引用的是牛牛刚才发出的内容" in submit_request.system_prompt
        assert reply_lookup_text in submit_request.system_prompt
        assert "群内另一位发言者" not in submit_request.system_prompt
    else:
        assert "引用关系本身不表示在对牛牛说话" in submit_request.system_prompt
        assert "本轮已明确点名" not in submit_request.system_prompt
    assert "【同伴牛牛】" in submit_request.system_prompt
    assert "你不是其他牛牛。" in submit_request.system_prompt
    assert "短句轻怼。" not in submit_request.system_prompt
    assert "没救了" in submit_request.system_prompt
    assert "等会" in submit_request.system_prompt
    assert "寄" not in submit_request.system_prompt
    semantic_snapshot = payload["injection_snapshot"]["semantic_examples"]
    assert [(item["trigger"], item["reply"]) for item in semantic_snapshot] == [
        ("又炸了", "没救了"),
        ("又卡了", "等会"),
    ]
    assert semantic_snapshot[0]["example_id"] == "semantic:one"
    assert str(semantic_snapshot[1]["example_id"]).startswith("semantic:")
    assert "【回复形状与输出契约】" in submit_request.system_prompt
    assert '"reply_segments"' not in submit_request.system_prompt
    assert "直接输出一条或多条可见对白" in submit_request.system_prompt
    assert "引用只决定回复哪条消息" in submit_request.system_prompt
    assert "不要因引用把话一次说完" in submit_request.system_prompt
    assert "「行啊」「好呀」" in submit_request.system_prompt
    # 措辞提示并入 prepared_messages 参与预算裁剪，不再经 request.style_user_hints。
    style_hints = "\n".join(str(item.content or "") for item in (submit_request.prepared_messages or []))
    assert "【本轮表达去重】" in style_hints
    assert "其实" in style_hints
    assert "【收尾变化参考】" not in style_hints
    assert submit_request.style_user_hints == []
    assert "persona_shaping_active" not in submit_request.llm_rewrite_metadata
    assert "variation_hint" not in submit_request.llm_rewrite_metadata
    assert "same_utterance_redup" not in submit_request.llm_rewrite_metadata
    assert submit_request.llm_rewrite_metadata["social_action"] == "ACK"
    assert submit_request.llm_rewrite_metadata["reply_target"] == "fact"
    assert submit_request.llm_rewrite_metadata["reply_total_length_band"] == "complete"
    assert submit_request.llm_rewrite_metadata["speak_trigger"] == ("to_me" if explicitly_addressed else speak_trigger)
    assert "semantic_style_prompt_block" not in submit_request.llm_rewrite_metadata
    assert submit_request.llm_rewrite_metadata["semantic_style_direct_candidate"] == "没救了"
    assert submit_request.llm_rewrite_metadata["semantic_style_source_example_id"] == "semantic:source:1"
    assert added["payload"]["semantic_style_source_example_id"] == "semantic:source:1"
    assert submit_request.include_session_history is True
    assert submit_request.session_history_limit is None
    assert submit_request.include_group_ambient_history is False
    # 时间线在场时跳过群环境摘录，注入快照改由时间线消息产出。
    assert all("群环境摘录" not in str(item.content or "") for item in (submit_request.prepared_messages or []))
    timeline_ambient = added["payload"]["injection_snapshot"]["ambient_turns"]
    assert [item["user_id"] for item in timeline_ambient] == [30004]
    assert submit_request.hybrid_retrieval_trace["sources"] == ["memory"]
    assert len(decision_called) == 1
    timeline.assert_awaited_once()
    submit_mock.assert_awaited_once()
    assert peer_ids.call_count == int(observation_enabled)
    if observation_enabled:
        assert observation.stages == [
            {
                "stage": "timeline_visible_senders_shadow",
                "status": "observed",
                "other_sender_bucket": "1",
            }
        ]
        serialized_stages = json.dumps(observation.stages, ensure_ascii=False)
        assert all(
            secret not in serialized_stages
            for secret in (
                "10001",
                "20002",
                "30003",
                "40004",
                "还是笨蛋欸",
                "你还在吗",
                "https://example.com/a.png",
                "sys",
            )
        )
    else:
        assert observation.stages == []


@pytest.mark.asyncio
async def test_handle_llm_chat_submits_explicit_mention_without_wait(
    monkeypatch: pytest.MonkeyPatch,
    capture_create_task: list[object],
) -> None:
    from packages.llm_chat import chat_message as mod

    event = SimpleNamespace(
        to_me=True,
        self_id="10001",
        group_id=20002,
        user_id=30003,
        message_id=40004,
        time=123456,
        raw_message="[CQ:at,qq=10001] 等等我补一句...",
        get_plaintext=lambda: "等等我补一句...",
        get_message=lambda: "[CQ:at,qq=10001] 等等我补一句...",
        get_session_id=lambda: "group_20002_30003",
    )
    bot = SimpleNamespace(self_id="10001")

    monkeypatch.setattr(mod, "is_llm_chat_service_enabled", lambda: True)
    monkeypatch.setattr(
        mod,
        "get_llm_chat_config",
        lambda: SimpleNamespace(
            llm_chat_system_prompt_path="",
            llm_chat_min_priority=40,
        ),
    )
    monkeypatch.setattr(
        mod,
        "get_llm_config",
        lambda: SimpleNamespace(
            llm_memory_rag_enabled=False,
            llm_relationship_notes_enabled=False,
            llm_chat_enabled=True,
            llm_chat_cooldown_sec=3,
            llm_chat_queue_merge=True,
            llm_speak_followup_enabled=False,
            llm_speak_followup_window_sec=30,
            llm_speak_followup_max_total_sec=120,
            llm_speak_perception_enabled=False,
        ),
    )
    monkeypatch.setattr(mod, "build_llm_chat_messages", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        mod,
        "build_persona_llm_context",
        AsyncMock(
            return_value=(
                SimpleNamespace(system="sys", metadata=SimpleNamespace(persona={})),
                None,
                None,
            )
        ),
    )
    monkeypatch.setattr(
        mod,
        "assemble_direct_chat_context",
        AsyncMock(
            return_value=SimpleNamespace(
                system_prompt="sys",
                knowledge_retrieval_trace={},
                hybrid_retrieval_trace={},
                relationship_trace={},
            )
        ),
    )
    monkeypatch.setattr(mod, "resolve_conversation_feature_level", lambda *_args, **_kwargs: "full_conversation_kernel")
    monkeypatch.setattr(mod, "can_read_behavioral_learning", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(
        mod,
        "evaluate_llm_reply_gate_result",
        lambda *_args, **_kwargs: SimpleNamespace(decision="proceed", reason=""),
    )
    monkeypatch.setattr(mod, "check_llm_chat_gate", AsyncMock(return_value=None))
    monkeypatch.setattr(mod, "refresh_llm_chat_cooldown", AsyncMock())
    monkeypatch.setattr(mod, "list_user_llm_messages", AsyncMock(return_value=[]))
    monkeypatch.setattr(mod, "latest_llm_assistant_reply", AsyncMock(return_value=""))
    submit_mock = AsyncMock(return_value=SimpleNamespace(ok=True, task_id="ai-task-1", status="queued"))
    monkeypatch.setattr(mod, "submit_chat_task", submit_mock)

    await mod.handle_llm_chat(bot, event)
    assert len(capture_create_task) == 1
    await capture_create_task[0]

    submit_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_handle_llm_chat_submits_federated_alias_hard_wake(
    monkeypatch: pytest.MonkeyPatch,
    capture_create_task: list[object],
) -> None:
    from packages.llm_chat import chat_message as mod

    event = SimpleNamespace(
        to_me=False,
        _pallas_llm_alias_hard_trigger=True,
        self_id="10001",
        group_id=20002,
        user_id=30003,
        message_id=40004,
        time=123456,
        raw_message="泰坦牛牛出来",
        get_plaintext=lambda: "泰坦牛牛出来",
        get_message=lambda: "泰坦牛牛出来",
        get_session_id=lambda: "group_20002_30003",
    )
    bot = SimpleNamespace(self_id="10001")

    monkeypatch.setattr(mod, "is_llm_chat_service_enabled", lambda: True)
    monkeypatch.setattr(
        mod,
        "get_llm_chat_config",
        lambda: SimpleNamespace(llm_chat_system_prompt_path="", llm_chat_min_priority=40),
    )
    monkeypatch.setattr(
        mod,
        "get_llm_config",
        lambda: SimpleNamespace(
            llm_memory_rag_enabled=False,
            llm_relationship_notes_enabled=False,
            llm_chat_enabled=True,
            llm_chat_cooldown_sec=3,
            llm_chat_queue_merge=True,
            llm_speak_followup_enabled=False,
            llm_speak_followup_window_sec=30,
            llm_speak_followup_max_total_sec=120,
            llm_speak_perception_enabled=False,
        ),
    )
    monkeypatch.setattr(mod, "build_llm_chat_messages", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        mod,
        "build_persona_llm_context",
        AsyncMock(return_value=(SimpleNamespace(system="sys", metadata=SimpleNamespace(persona={})), None, None)),
    )
    monkeypatch.setattr(
        mod,
        "assemble_direct_chat_context",
        AsyncMock(
            return_value=SimpleNamespace(
                system_prompt="sys",
                knowledge_retrieval_trace={},
                hybrid_retrieval_trace={},
                relationship_trace={},
            )
        ),
    )
    monkeypatch.setattr(mod, "resolve_conversation_feature_level", lambda *_args, **_kwargs: "full_conversation_kernel")
    monkeypatch.setattr(mod, "can_read_behavioral_learning", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(
        mod,
        "evaluate_llm_reply_gate_result",
        lambda *_args, **_kwargs: SimpleNamespace(decision="proceed", reason=""),
    )
    monkeypatch.setattr(mod, "check_llm_chat_gate", AsyncMock(return_value=None))
    monkeypatch.setattr(mod, "refresh_llm_chat_cooldown", AsyncMock())
    monkeypatch.setattr(mod, "list_user_llm_messages", AsyncMock(return_value=[]))
    monkeypatch.setattr(mod, "latest_llm_assistant_reply", AsyncMock(return_value=""))
    submit_mock = AsyncMock(return_value=SimpleNamespace(ok=True, task_id="ai-task-1", status="queued"))
    monkeypatch.setattr(mod, "submit_chat_task", submit_mock)

    await mod.handle_llm_chat(bot, event)
    assert len(capture_create_task) == 1
    await capture_create_task[0]

    submit_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_handle_llm_chat_defers_to_single_background_worker(
    monkeypatch: pytest.MonkeyPatch,
    capture_create_task: list[object],
) -> None:
    from packages.llm_chat import chat_message as mod
    from pallas.product.llm.config import LlmConfig

    event = SimpleNamespace(
        to_me=True,
        self_id="10001",
        group_id=20002,
        user_id=30003,
        message_id=40004,
        time=123456,
        reply=None,
        raw_message="[CQ:at,qq=10001] 在吗",
        get_plaintext=lambda: "在吗",
        get_message=lambda: "[CQ:at,qq=10001] 在吗",
        get_session_id=lambda: "group_20002_30003",
    )
    bot = SimpleNamespace(self_id="10001")

    monkeypatch.setattr(mod, "is_llm_chat_service_enabled", lambda: True)
    monkeypatch.setattr(
        mod,
        "get_llm_chat_config",
        lambda: SimpleNamespace(llm_chat_system_prompt_path="", llm_chat_min_priority=40),
    )
    monkeypatch.setattr(mod, "get_llm_config", lambda: LlmConfig(llm_chat_enabled=True))
    submit_mock = AsyncMock()
    monkeypatch.setattr(mod, "submit_chat_task", submit_mock)

    await mod.handle_llm_chat(bot, event)

    assert len(capture_create_task) == 1
    submit_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_handle_llm_chat_background_worker_submits_expected_meta(
    monkeypatch: pytest.MonkeyPatch,
    capture_create_task: list[object],
) -> None:
    from packages.llm_chat import chat_message as mod
    from pallas.product.llm.config import LlmConfig

    event = SimpleNamespace(
        to_me=True,
        self_id="10001",
        group_id=20002,
        user_id=30003,
        message_id=40004,
        time=123456,
        reply=None,
        raw_message="[CQ:at,qq=10001] 牛牛晚上好",
        get_plaintext=lambda: "牛牛晚上好",
        get_message=lambda: "[CQ:at,qq=10001] 牛牛晚上好",
        get_session_id=lambda: "group_20002_30003",
    )
    bot = SimpleNamespace(self_id="10001")

    monkeypatch.setattr(mod, "is_llm_chat_service_enabled", lambda: True)
    monkeypatch.setattr(
        mod,
        "get_llm_chat_config",
        lambda: SimpleNamespace(llm_chat_system_prompt_path="", llm_chat_min_priority=40),
    )
    monkeypatch.setattr(mod, "get_llm_config", lambda: LlmConfig(llm_chat_enabled=True))
    monkeypatch.setattr(
        mod,
        "build_persona_llm_context",
        AsyncMock(return_value=(SimpleNamespace(system="sys", metadata=SimpleNamespace(persona={})), None, None)),
    )
    monkeypatch.setattr(
        mod,
        "evaluate_llm_reply_gate_result",
        lambda *_args, **_kwargs: SimpleNamespace(decision="proceed", reason=""),
    )
    monkeypatch.setattr(mod, "check_llm_chat_gate", AsyncMock(return_value=None))
    monkeypatch.setattr(mod, "refresh_llm_chat_cooldown", AsyncMock())
    monkeypatch.setattr(mod, "list_user_llm_messages", AsyncMock(return_value=[]))
    monkeypatch.setattr(mod, "latest_llm_assistant_reply", AsyncMock(return_value=""))
    monkeypatch.setattr(mod, "load_recent_bot_plain_replies", AsyncMock(return_value=[]))
    monkeypatch.setattr(mod, "resolve_login_nickname", AsyncMock(return_value=""))
    monkeypatch.setattr(
        mod,
        "assemble_direct_chat_context",
        AsyncMock(
            return_value=SimpleNamespace(
                system_prompt="sys",
                knowledge_retrieval_trace={},
                hybrid_retrieval_trace={},
                relationship_trace={},
            )
        ),
    )
    monkeypatch.setattr(mod, "resolve_conversation_feature_level", lambda *_args, **_kwargs: "full_conversation_kernel")
    monkeypatch.setattr(mod, "can_read_behavioral_learning", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(
        "pallas.product.llm.repeater_semantic_style.resolve_cached_semantic_style",
        lambda *_args, **_kwargs: SimpleNamespace(
            style_anchor="",
            matched_examples=[],
            direct_candidate=None,
            source_example_id=None,
            prompt_block="",
        ),
    )
    monkeypatch.setattr(mod.TaskManager, "add_task", AsyncMock())
    monkeypatch.setattr(mod, "maybe_auto_save_episode", AsyncMock())
    submit_mock = AsyncMock(return_value=SimpleNamespace(ok=True, task_id="ai-task-1", status="queued"))
    monkeypatch.setattr(mod, "submit_chat_task", submit_mock)

    await mod.handle_llm_chat(bot, event)
    assert len(capture_create_task) == 1
    await capture_create_task[0]

    submit_mock.assert_awaited_once()
    request = submit_mock.await_args.args[0]
    assert request.task == "llm_chat"
    assert request.session_id == "group_20002_30003"
    assert request.bot_id == 10001
    assert request.group_id == 20002
    assert request.user_id == 30003
    assert request.user_text == "牛牛晚上好"
    assert request.priority == "explicit"


@pytest.mark.asyncio
async def test_handle_llm_chat_coalesces_second_rapid_message(
    monkeypatch: pytest.MonkeyPatch,
    capture_create_task: list[object],
) -> None:
    from packages.llm_chat import chat_message as mod
    from pallas.product.llm.config import LlmConfig

    def make_event() -> SimpleNamespace:
        return SimpleNamespace(
            to_me=True,
            self_id="10001",
            group_id=20002,
            user_id=30003,
            message_id=40004,
            time=123456,
            reply=None,
            raw_message="[CQ:at,qq=10001] 在吗",
            get_plaintext=lambda: "在吗",
            get_message=lambda: "[CQ:at,qq=10001] 在吗",
            get_session_id=lambda: "group_20002_30003",
        )

    bot = SimpleNamespace(self_id="10001")

    monkeypatch.setattr(mod, "is_llm_chat_service_enabled", lambda: True)
    monkeypatch.setattr(
        mod,
        "get_llm_chat_config",
        lambda: SimpleNamespace(llm_chat_system_prompt_path="", llm_chat_min_priority=40),
    )
    monkeypatch.setattr(mod, "get_llm_config", lambda: LlmConfig(llm_chat_enabled=True))
    recorded: list[str] = []
    monkeypatch.setattr(mod, "record_bot_llm_task", lambda _task, event: recorded.append(event))

    await mod.handle_llm_chat(bot, make_event())
    await mod.handle_llm_chat(bot, make_event())

    assert len(capture_create_task) == 1
    assert recorded.count("background_enqueued") == 1
    assert recorded.count("background_coalesced") == 1


@pytest.mark.asyncio
async def test_handle_llm_chat_merged_pending_text_reaches_background_worker(
    monkeypatch: pytest.MonkeyPatch,
    capture_create_task: list[object],
) -> None:
    from packages.llm_chat import chat_message as mod
    from pallas.product.llm.chat_queue import finish_chat_turn
    from pallas.product.llm.config import LlmConfig

    def make_event(plain: str) -> SimpleNamespace:
        return SimpleNamespace(
            to_me=False,
            self_id="10001",
            group_id=20002,
            user_id=30003,
            message_id=40004,
            time=123456,
            reply=None,
            raw_message=plain,
            get_plaintext=lambda p=plain: p,
            get_message=lambda p=plain: p,
            get_session_id=lambda: "group_20002_30003",
        )

    bot = SimpleNamespace(self_id="10001")
    worker_kwargs: list[dict[str, object]] = []

    async def fake_prepare_and_submit(**kwargs: object) -> None:
        worker_kwargs.append(kwargs)

    monkeypatch.setattr(mod, "prepare_and_submit_llm_chat_turn", fake_prepare_and_submit)
    monkeypatch.setattr(mod, "is_llm_chat_service_enabled", lambda: True)
    monkeypatch.setattr(
        mod,
        "get_llm_chat_config",
        lambda: SimpleNamespace(llm_chat_system_prompt_path="", llm_chat_min_priority=40),
    )
    monkeypatch.setattr(
        mod,
        "get_llm_config",
        lambda: LlmConfig(llm_chat_enabled=True, llm_speak_perception_enabled=False),
    )

    await mod.handle_llm_chat(bot, make_event("哈哈"))
    await mod.handle_llm_chat(bot, make_event("嘿嘿"))
    assert len(capture_create_task) == 1
    assert len(worker_kwargs) == 0

    await capture_create_task[0]
    finish_chat_turn(10001, 20002, 30003)
    await mod.handle_llm_chat(bot, make_event("笑死"))
    assert len(capture_create_task) == 2
    await capture_create_task[1]

    assert worker_kwargs[-1]["plain"] == "嘿嘿\n笑死"


@pytest.mark.asyncio
async def test_worker_force_quotes_deferred_message(monkeypatch: pytest.MonkeyPatch) -> None:
    from packages.llm_chat import chat_message as mod
    from pallas.product.llm.reply_target_candidates import clear_reply_target_candidates

    clear_reply_target_candidates()

    event = SimpleNamespace(
        to_me=True,
        self_id="10001",
        group_id=20002,
        user_id=30003,
        message_id=40004,
        time=123456,
        reply=None,
        raw_message="[CQ:at,qq=10001] 被延迟的那句",
        get_plaintext=lambda: "被延迟的那句",
        get_message=lambda: "[CQ:at,qq=10001] 被延迟的那句",
        get_session_id=lambda: "group_20002_30003",
    )
    bot = SimpleNamespace(self_id="10001")
    added: dict[str, object] = {}

    async def fake_add_task(task_id: str, payload: dict) -> None:
        added["task_id"] = task_id
        added["payload"] = payload

    monkeypatch.setattr(mod, "is_llm_chat_service_enabled", lambda: True)
    monkeypatch.setattr(
        mod,
        "get_llm_chat_config",
        lambda: SimpleNamespace(llm_chat_system_prompt_path="", llm_chat_min_priority=40),
    )
    monkeypatch.setattr(
        mod,
        "get_llm_config",
        lambda: SimpleNamespace(
            llm_memory_rag_enabled=False,
            llm_relationship_notes_enabled=False,
            llm_chat_enabled=True,
            llm_chat_cooldown_sec=3,
            llm_chat_queue_merge=False,
            llm_speak_followup_enabled=False,
            llm_speak_followup_window_sec=30,
            llm_speak_followup_max_total_sec=120,
            llm_speak_perception_enabled=False,
        ),
    )
    monkeypatch.setattr(mod, "build_llm_chat_messages", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        mod,
        "build_persona_llm_context",
        AsyncMock(return_value=(SimpleNamespace(system="sys", metadata=SimpleNamespace(persona={})), None, None)),
    )
    monkeypatch.setattr(
        mod,
        "assemble_direct_chat_context",
        AsyncMock(
            return_value=SimpleNamespace(
                system_prompt="sys",
                knowledge_retrieval_trace={},
                hybrid_retrieval_trace={},
                relationship_trace={},
            )
        ),
    )
    monkeypatch.setattr(mod, "resolve_conversation_feature_level", lambda *_args, **_kwargs: "full_conversation_kernel")
    monkeypatch.setattr(mod, "can_read_behavioral_learning", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(
        mod,
        "evaluate_llm_reply_gate_result",
        lambda *_args, **_kwargs: SimpleNamespace(decision="proceed", reason=""),
    )
    monkeypatch.setattr(mod, "check_llm_chat_gate", AsyncMock(return_value=None))
    monkeypatch.setattr(mod, "refresh_llm_chat_cooldown", AsyncMock())
    monkeypatch.setattr(mod, "list_user_llm_messages", AsyncMock(return_value=[]))
    monkeypatch.setattr(mod, "latest_llm_assistant_reply", AsyncMock(return_value=""))
    monkeypatch.setattr(mod.TaskManager, "add_task", fake_add_task)
    monkeypatch.setattr(
        mod,
        "submit_chat_task",
        AsyncMock(return_value=SimpleNamespace(ok=True, task_id="ai-task-1", status="queued")),
    )

    await mod.prepare_and_submit_llm_chat_turn(
        bot=bot,
        event=event,
        msg="[CQ:at,qq=10001] 被延迟的那句",
        plain="被延迟的那句",
        group_id=20002,
        user_id=30003,
        message_id=40004,
        is_to_me=True,
        speak_trigger="to_me",
        llm_cfg=mod.get_llm_config(),
        chat_cfg=mod.get_llm_chat_config(),
        force_quote_message_id=40003,
    )

    payload = added["payload"]
    assert payload["reply_delivery_style"] == "QUOTE"
    assert payload["reply_to_message_id"] == 40003
    assert 40003 in payload["reply_candidate_ids"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "mode",
        "pending_message_id",
        "expected_is_to_me",
        "expected_speak_trigger",
        "expected_protocol_explicit",
        "expected_protocol_nickname",
    ),
    [
        ("pending_ordinary", 41001, False, "ambient", True, False),
        ("pending_alias", 41002, True, "to_me", False, True),
        ("pending_missing", 0, False, "ambient", False, False),
        ("ordinary", 42002, True, "to_me", True, False),
        ("alias", 42002, True, "alias", False, True),
    ],
)
async def test_chat_turn_uses_pending_source_and_preserves_protocol_targets(
    monkeypatch: pytest.MonkeyPatch,
    capture_create_task: list[object],
    mode: str,
    pending_message_id: int,
    expected_is_to_me: bool,
    expected_speak_trigger: str,
    expected_protocol_explicit: bool,
    expected_protocol_nickname: bool,
) -> None:
    from packages.llm_chat import chat_message as mod
    from packages.llm_chat.config import Config
    from pallas.product.llm.config import LlmConfig
    from pallas.product.llm.current_turn_decision import (
        CurrentTurnAction,
        CurrentTurnDecision,
        CurrentTurnDecisionTrace,
        CurrentTurnSocialAction,
    )

    def image_segment(url: str) -> SimpleNamespace:
        return SimpleNamespace(type="image", data={"url": url})

    deferred = mode.startswith("pending_")
    current_alias = mode == "alias"
    current_event = SimpleNamespace(
        to_me=True,
        _pallas_llm_alias_hard_trigger=current_alias,
        self_id="10001",
        group_id=20002,
        user_id=30003,
        message_id=42002,
        reply=SimpleNamespace(message=[{"type": "image", "data": {"url": "https://new-ref.png"}}]),
        raw_message=(
            "[CQ:reply,id=42003][CQ:image,file=https://new-message.png]新消息文字"
            if deferred
            else "[CQ:image,file=https://new-message.png]新消息文字"
        ),
        original_message=[image_segment("https://new-command.png")],
        get_plaintext=lambda: "新消息文字",
        get_message=lambda: "[CQ:image,file=https://new-message.png]新消息文字",
        get_session_id=lambda: "current-session",
    )
    pending_event_exists = mode in {"pending_ordinary", "pending_alias"}
    pending_alias = mode == "pending_alias"
    pending_event = (
        SimpleNamespace(
            to_me=True,
            _pallas_llm_alias_hard_trigger=pending_alias,
            self_id="10001",
            group_id=20002,
            user_id=30003,
            message_id=pending_message_id,
            reply=SimpleNamespace(message=[{"type": "image", "data": {"url": "https://old-ref.png"}}]),
            raw_message="[CQ:image,file=https://old-message.png]旧消息文字",
            original_message=[image_segment("https://old-command.png")],
            get_plaintext=lambda: "旧消息文字",
            get_message=lambda: "[CQ:image,file=https://old-message.png]旧消息文字",
            get_session_id=lambda: "pending-session",
        )
        if pending_event_exists
        else None
    )
    pending = SimpleNamespace(
        text="旧消息文字",
        message_id=pending_message_id,
        is_to_me=expected_is_to_me,
        speak_trigger=expected_speak_trigger,
        event=pending_event,
    )
    bot = SimpleNamespace(self_id="10001")
    llm_cfg = LlmConfig(
        llm_chat_enabled=True,
        llm_chat_queue_merge=False,
        llm_speak_perception_enabled=False,
        llm_speak_followup_enabled=False,
        llm_memory_rag_enabled=False,
        llm_relationship_notes_enabled=False,
    )
    added: dict[str, object] = {}
    prepare_calls: list[dict[str, object]] = []
    turn_ids = iter(("ingress-turn-id", "pending-processing-turn-id"))
    telemetry_events: list[dict[str, object]] = []
    check_gate = AsyncMock(return_value=None)
    refresh_cooldown = AsyncMock()
    submit_mock = AsyncMock(return_value=SimpleNamespace(ok=True, task_id="ai-task-1", status="queued"))
    original_prepare = mod.prepare_and_submit_llm_chat_turn

    async def capture_prepare(**kwargs: object) -> None:
        prepare_calls.append(kwargs)
        await original_prepare(**kwargs)

    async def fake_add_task(_task_id: str, payload: dict) -> None:
        added["payload"] = payload

    monkeypatch.setattr(mod, "prepare_and_submit_llm_chat_turn", capture_prepare)
    monkeypatch.setattr(mod, "is_llm_chat_service_enabled", lambda: True)
    monkeypatch.setattr(mod, "get_llm_chat_config", lambda: Config())
    monkeypatch.setattr(mod, "get_llm_config", lambda: llm_cfg)
    monkeypatch.setattr(mod, "new_turn_id", lambda: next(turn_ids))
    monkeypatch.setattr(mod, "record_turn_event", lambda **fields: telemetry_events.append(fields))
    monkeypatch.setattr(mod, "record_bot_llm_task", lambda *_args: None)
    monkeypatch.setattr(mod, "record_reply_target_candidate", lambda **_kwargs: None)
    monkeypatch.setattr(mod, "begin_chat_turn", lambda *_args: True)
    monkeypatch.setattr(mod, "has_pending_chat", lambda *_args: deferred)
    monkeypatch.setattr(mod, "should_merge_chat", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(mod, "pending_chats_can_merge", lambda *_args: True)
    monkeypatch.setattr(mod, "take_pending_chat_one_entry", lambda *_args: pending if deferred else None)
    monkeypatch.setattr(mod, "stash_pending_chat", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(mod, "finish_chat_turn", lambda *_args: None)
    monkeypatch.setattr(mod, "schedule_pending_chat", lambda **_kwargs: None)
    monkeypatch.setattr(
        mod,
        "build_persona_llm_context",
        AsyncMock(return_value=(SimpleNamespace(system="sys", metadata=SimpleNamespace(persona={})), None, None)),
    )
    monkeypatch.setattr(mod, "get_system_prompt", lambda: "sys")
    monkeypatch.setattr(
        mod,
        "evaluate_llm_reply_gate_result",
        lambda *_args, **_kwargs: SimpleNamespace(decision="proceed", reason=""),
    )
    monkeypatch.setattr(mod, "should_wait_for_more", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(mod, "check_llm_chat_gate", check_gate)
    monkeypatch.setattr(mod, "list_user_llm_messages", AsyncMock(return_value=[]))
    monkeypatch.setattr(mod, "load_recent_bot_plain_replies", AsyncMock(return_value=[]))
    monkeypatch.setattr(mod, "list_reply_target_candidates", lambda **_kwargs: [])
    monkeypatch.setattr(
        mod,
        "assemble_tool_bundle",
        lambda **_kwargs: {"tools_enabled": False, "tool_schemas": []},
    )
    monkeypatch.setattr(
        mod,
        "evaluate_reply_necessity_gate",
        lambda **_kwargs: SimpleNamespace(decision="proceed", score=0, detail=""),
    )
    reply_decision = CurrentTurnDecision(
        action=CurrentTurnAction.REPLY,
        social_action=CurrentTurnSocialAction.ANSWER,
        trace=CurrentTurnDecisionTrace(
            action=CurrentTurnAction.REPLY,
            social_action=CurrentTurnSocialAction.ANSWER,
            source="test",
            reason="test",
        ),
    )
    monkeypatch.setattr(mod, "decide_current_turn_with_model", AsyncMock(return_value=reply_decision))
    monkeypatch.setattr(mod, "assemble_direct_chat_context", AsyncMock(return_value=SimpleNamespace(system_prompt="")))
    monkeypatch.setattr(mod, "resolve_conversation_feature_level", lambda *_args, **_kwargs: "full_conversation_kernel")
    monkeypatch.setattr(mod, "can_read_behavioral_learning", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(mod, "should_include_group_timeline", lambda **_kwargs: False)
    monkeypatch.setattr(mod, "lookup_bot_reply_context", lambda **_kwargs: "")
    monkeypatch.setattr(mod, "latest_llm_assistant_reply", AsyncMock(return_value=""))
    monkeypatch.setattr(mod, "resolve_login_nickname", AsyncMock(return_value=""))
    monkeypatch.setattr(mod, "build_llm_chat_messages", AsyncMock(return_value=[]))
    monkeypatch.setattr(mod, "resolve_cached_login_nickname", lambda *_args: "")
    monkeypatch.setattr(mod, "resolve_managed_display_name", lambda *_args: "")
    monkeypatch.setattr(mod, "refresh_llm_chat_cooldown", refresh_cooldown)
    monkeypatch.setattr(mod, "maybe_auto_save_episode", AsyncMock())
    monkeypatch.setattr(mod.TaskManager, "add_task", fake_add_task)
    monkeypatch.setattr(mod, "submit_chat_task", submit_mock)
    monkeypatch.setattr("packages.repeater.opportunity_trace.append_conversation_decision_trace", lambda _trace: None)

    await mod.handle_llm_chat(bot, current_event)
    assert len(capture_create_task) == 1
    await capture_create_task[0]

    assert len(prepare_calls) == 1
    prepare_kwargs = prepare_calls[0]
    if pending_event_exists:
        expected_msg = "[CQ:image,file=https://old-message.png]旧消息文字"
    elif deferred:
        expected_msg = "旧消息文字"
    else:
        expected_msg = "[CQ:image,file=https://new-message.png]新消息文字"
    expected_event = pending_event if pending_event_exists else current_event
    expected_source_event = pending_event if deferred else current_event
    expected_message_id = pending_message_id if deferred else 42002
    expected_force_quote_id = pending_message_id or None if deferred else None
    assert prepare_kwargs["event"] is expected_event
    assert prepare_kwargs["bot"] is bot
    assert prepare_kwargs["msg"] == expected_msg
    assert prepare_kwargs["plain"] == ("旧消息文字" if deferred else "新消息文字")
    assert prepare_kwargs["group_id"] == 20002
    assert prepare_kwargs["user_id"] == 30003
    assert prepare_kwargs["message_id"] == expected_message_id
    assert prepare_kwargs["is_to_me"] is expected_is_to_me
    assert prepare_kwargs["speak_trigger"] == expected_speak_trigger
    assert "reply_context_event" not in prepare_kwargs
    assert prepare_kwargs["source_event"] is expected_source_event
    assert prepare_kwargs["force_quote_message_id"] == expected_force_quote_id
    assert prepare_kwargs["turn_id"] == (None if deferred else "ingress-turn-id")

    submit_mock.assert_awaited_once()
    check_gate.assert_awaited_once()
    assert check_gate.await_args.args[0] is expected_event
    refresh_cooldown.assert_awaited_once()
    assert refresh_cooldown.await_args.args[0] is expected_event
    request = submit_mock.await_args.args[0]
    assert request.user_text == expected_msg
    assert request.session_id == ("pending-session" if pending_event_exists else "current-session")
    assert request.priority == ("explicit" if expected_is_to_me else "ambient")
    assert request.llm_rewrite_metadata["speak_trigger"] == (expected_speak_trigger or "to_me")
    assert request.reply_to_message_id is None
    expected_reference = None
    expected_command_segments = []
    if pending_event_exists:
        expected_reference = {"image_urls": ["https://old-ref.png"], "plain_text": ""}
        expected_command_segments = [{"type": "image", "url": "https://old-command.png"}]
    elif not deferred:
        expected_reference = {"image_urls": ["https://new-ref.png"], "plain_text": ""}
        expected_command_segments = [{"type": "image", "url": "https://new-command.png"}]
    assert request.referenced_message == expected_reference
    assert request.llm_rewrite_metadata["command_source_segments"] == expected_command_segments
    payload = added["payload"]
    assert isinstance(payload, dict)
    assert payload["group_id"] == 20002
    assert payload["message_id"] == expected_message_id
    assert payload["speak_trigger"] == (expected_speak_trigger or "to_me")
    expected_turn_id = "pending-processing-turn-id" if deferred else "ingress-turn-id"
    assert payload["turn_id"] == expected_turn_id
    assert request.llm_rewrite_metadata["turn_id"] == expected_turn_id
    ingress_events = [item for item in telemetry_events if item["stage"] == "ingress"]
    reply_gate_events = [item for item in telemetry_events if item["stage"] == "reply_gate"]
    assert ingress_events
    assert all(item["turn_id"] == "ingress-turn-id" for item in ingress_events)
    assert reply_gate_events
    assert all(item["turn_id"] == expected_turn_id for item in reply_gate_events)
    assert request.llm_rewrite_metadata["protocol_explicit_target"] is expected_protocol_explicit
    assert request.llm_rewrite_metadata["protocol_nickname_target"] is expected_protocol_nickname

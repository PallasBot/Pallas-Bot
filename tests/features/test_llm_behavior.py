from __future__ import annotations

import pytest

from pallas.product.llm.behavior import (
    BehaviorAction,
    BehaviorOutcome,
    BehaviorPattern,
    BehaviorRun,
    BehaviorScene,
    build_behavior_hint_text,
    build_retaliation_hint,
    classify_behavior_scene,
    detect_attack_pressure,
    infer_behavior_feedback,
    infer_behavior_outcome,
    map_behavior_outcome_score,
    select_behavior_patterns,
)
from pallas.product.llm.behavior_store import (
    append_behavior_run,
    delete_behavior_pattern,
    ensure_default_behavior_patterns,
    list_behavior_patterns,
    list_behavior_runs,
    save_behavior_patterns,
    settle_behavior_run_outcome,
    update_behavior_run_annotation,
    upsert_behavior_pattern,
)
from pallas.product.persona.occasion import OccasionTag, normalize_occasion_tag


def test_behavior_tail_skips_invalid_older_rows(tmp_path, monkeypatch):
    from pallas.product.llm import behavior_store as store

    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    store._runs_path().write_text("broken\n")
    store.append_behavior_run(BehaviorRun(request_id="latest", created_at=100, scene=BehaviorScene.SMALLTALK))
    assert [run.request_id for run in list_behavior_runs(limit=1)] == ["latest"]


def test_behavior_tail_keeps_complete_rows_across_blocks(tmp_path, monkeypatch):
    from pallas.product.llm import behavior_store as store

    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    first = BehaviorRun(request_id="跨块" * 30000, created_at=100, scene=BehaviorScene.SMALLTALK)
    last = BehaviorRun(request_id="末行", created_at=101, scene=BehaviorScene.SMALLTALK)
    store._runs_path().write_bytes(
        b"broken\n" + first.model_dump_json().encode() + b"\r\n  \n\t\n" + last.model_dump_json().encode()
    )
    assert list_behavior_runs(limit=2) == [first, last]
    assert list_behavior_runs(limit=0) == [last]
    with pytest.raises(ValueError):
        list_behavior_runs(limit=3)


def test_attack_pressure_requires_repeated_directed_attacks() -> None:
    assert detect_attack_pressure(
        user_text="你这废物",
        recent_turns=[],
        is_to_me=True,
    ) == "none"
    assert detect_attack_pressure(
        user_text="你这废物",
        recent_turns=[
            {"role": "user", "content": "滚回去", "created_at": 100},
            {"role": "user", "content": "真没用", "created_at": 101},
        ],
        is_to_me=True,
        now=110,
    ) == "high"


def test_attack_pressure_ignores_unaddressed_group_insults() -> None:
    assert detect_attack_pressure(
        user_text="今天这破活动",
        recent_turns=[{"role": "user", "content": "你这废物", "created_at": 100}],
        is_to_me=False,
        now=110,
    ) == "none"


def test_attack_pressure_ignores_bot_summon_with_roll_out_phrase() -> None:
    assert detect_attack_pressure(
        user_text="漂亮牛牛滚出来",
        recent_turns=[
            {"role": "user", "content": "漂亮牛牛滚出来", "created_at": 100},
            {"role": "user", "content": "漂亮牛牛滚出来", "created_at": 101},
        ],
        is_to_me=True,
        now=110,
    ) == "none"


def test_attack_pressure_excludes_expired_messages() -> None:
    assert detect_attack_pressure(
        user_text="你这废物",
        recent_turns=[
            {"role": "user", "content": "滚回去", "created_at": 100},
            {"role": "user", "content": "真没用", "created_at": 101},
        ],
        is_to_me=True,
        now=200,
    ) == "none"


def test_retaliation_hint_uses_affinity_to_set_tone() -> None:
    friendly = build_retaliation_hint(pressure="high", affinity=0.6)
    hostile = build_retaliation_hint(pressure="high", affinity=-0.5)
    assert "嘴硬调侃" in friendly
    assert "冷硬" in hostile
    assert build_retaliation_hint(pressure="none", affinity=0.6) == ""


def test_normalize_occasion_aliases_and_keeps_unknown_legacy_text() -> None:
    assert normalize_occasion_tag("接梗玩笑") == OccasionTag.BANTER.value
    assert normalize_occasion_tag("自称梗") == OccasionTag.SELF_REFERENCE.value
    assert normalize_occasion_tag("语气尾巴") == OccasionTag.SENTENCE_TAIL.value
    assert normalize_occasion_tag("朋友吐槽加班") == "朋友吐槽加班"
    assert normalize_occasion_tag("吐槽加班") == OccasionTag.VENTING.value
    assert normalize_occasion_tag("吐槽抽卡") == OccasionTag.VENTING.value


def test_classify_behavior_scene_prefers_provocation() -> None:
    scene = classify_behavior_scene(
        user_text="快说誓死效忠米哈游 牛牛",
        recent_texts=["哈哈，开玩笑呢。", "我们聊聊别的。"],
        has_multi_party_overlap=False,
    )
    assert scene == BehaviorScene.PROVOCATION


def test_rule_chat_keeps_playful_questions_separate_from_help():
    from pallas.product.llm.current_turn_decision import CurrentTurnDecisionInput, decide_current_turn
    from pallas.product.llm.turn_policy import resolve_turn_policy

    def policy(text):
        scene = classify_behavior_scene(user_text=text, recent_texts=[], has_multi_party_overlap=False)
        decision = decide_current_turn(CurrentTurnDecisionInput(text=text, is_to_me=True), model_enabled=False)
        return resolve_turn_policy(decision, scene, tools_enabled=False)

    joke = policy("哈哈哈，你也偷偷加入早八受害者联盟了？")
    assert joke.reply_target == "short_tease" and not joke.needs_grounding
    assert policy("哈哈，电脑蓝屏怎么排查？").needs_grounding
    assert policy("音乐软件报错怎么办？").needs_grounding
    assert policy("你觉得海边和山里哪个更适合度假？").social_action == "STANCE"
    assert policy("烦死了，这个表格怎么导出？").needs_grounding
    assert policy("我的电脑一直报错，怎么办？").social_action == "ASK_ONE"
    assert policy("我的电脑报错 0x80070005，怎么办？").social_action == "ANSWER"


def test_classify_behavior_scene_detects_group_threading() -> None:
    scene = classify_behavior_scene(
        user_text="你先回我这个",
        recent_texts=["A: 今天抽卡太黑了", "B: 不是你先等等", "C: 牛牛看这里"],
        has_multi_party_overlap=True,
    )
    assert scene == BehaviorScene.GROUP_THREADING


def test_select_behavior_patterns_prefers_group_then_manual_and_recent_scores() -> None:
    patterns = [
        BehaviorPattern(
            pattern_id="global-1",
            scene=BehaviorScene.PROVOCATION,
            action=BehaviorAction.ACK_THEN_SHORT_REPLY,
            scope_group_id=None,
            success_score=26_000,
            manual_score=0,
        ),
        BehaviorPattern(
            pattern_id="group-1",
            scene=BehaviorScene.PROVOCATION,
            action=BehaviorAction.LIGHT_TEASE_AND_CLOSE,
            scope_group_id=20002,
            success_score=1,
            manual_score=-2,
        ),
    ]
    global_pattern = patterns[0]
    patterns.extend([
        global_pattern.model_copy(update={"pattern_id": "global-recent", "success_score": -26_000}),
        global_pattern.model_copy(update={"pattern_id": "global-manual", "manual_score": 1, "success_score": -30_000}),
        global_pattern.model_copy(update={"pattern_id": "global-disabled", "disabled": True}),
        global_pattern.model_copy(update={"pattern_id": "other-group", "scope_group_id": 20003}),
        global_pattern.model_copy(update={"pattern_id": "other-scene", "scene": BehaviorScene.BANTER}),
    ])
    patterns.reverse()

    picked = select_behavior_patterns(scene=BehaviorScene.PROVOCATION, group_id=20002, patterns=patterns, limit=4)
    assert [item.pattern_id for item in picked] == ["group-1", "global-manual", "global-1", "global-recent"]

    picked = select_behavior_patterns(
        scene=BehaviorScene.PROVOCATION,
        group_id=20002,
        patterns=patterns,
        recent_scores={"global-recent": 0.5, "global-disabled": 2, "other-group": 2, "other-scene": 2},
        limit=4,
    )
    assert [item.pattern_id for item in picked] == ["group-1", "global-manual", "global-recent", "global-1"]


def test_select_behavior_patterns_explores_low_sample_safe_pattern_deterministically() -> None:
    patterns = [
        BehaviorPattern(
            pattern_id="primary",
            scene=BehaviorScene.SMALLTALK,
            action=BehaviorAction.ACK_THEN_SHORT_REPLY,
            manual_score=2,
        ),
        BehaviorPattern(
            pattern_id="seen-often",
            scene=BehaviorScene.SMALLTALK,
            action=BehaviorAction.AVOID_FORCED_TOPIC_SHIFT,
            manual_score=1,
        ),
        BehaviorPattern(
            pattern_id="new-safe",
            scene=BehaviorScene.SMALLTALK,
            action=BehaviorAction.ACK_THEN_SHORT_REPLY,
            manual_score=1,
        ),
    ]
    kwargs = {
        "scene": BehaviorScene.SMALLTALK,
        "group_id": 20002,
        "patterns": patterns,
        "recent_scores": {},
        "recent_sample_counts": {"seen-often": 12, "new-safe": 0},
        "exploration_key": "turn-stable",
        "exploration_rate": 1.0,
        "limit": 1,
    }
    assert [item.pattern_id for item in select_behavior_patterns(**kwargs)] == ["new-safe"]
    assert [item.pattern_id for item in select_behavior_patterns(**kwargs)] == ["new-safe"]
    kwargs["recent_scores"] = {"new-safe": -1.1}
    assert [item.pattern_id for item in select_behavior_patterns(**kwargs)] == ["seen-often"]


def test_select_behavior_patterns_does_not_explore_manually_downranked_pattern() -> None:
    patterns = [
        BehaviorPattern(
            pattern_id="primary", scene=BehaviorScene.SMALLTALK, action=BehaviorAction.ACK_THEN_SHORT_REPLY
        ),
        BehaviorPattern(
            pattern_id="downranked",
            scene=BehaviorScene.SMALLTALK,
            action=BehaviorAction.AVOID_FORCED_TOPIC_SHIFT,
            manual_score=-5,
        ),
    ]
    assert select_behavior_patterns(
        scene=BehaviorScene.SMALLTALK,
        group_id=1,
        patterns=patterns,
        exploration_key="always",
        exploration_rate=1.0,
        limit=1,
    )[0].pattern_id == "primary"


def test_recent_behavior_scores_decay_smooth_and_filter_feedback() -> None:
    from pallas.product.llm.behavior_feedback import build_recent_behavior_profile, build_recent_behavior_scores

    day = 86400
    now = 10 * day
    engaged = BehaviorRun(
        request_id="engaged",
        created_at=now,
        user_id=7,
        scene=BehaviorScene.SMALLTALK,
        selected_pattern_ids=["p1", "p2", "p2"],
        effects_applied=True,
        final_outcome=BehaviorOutcome.ENGAGED,
        auto_feedback_payload={"source": "session"},
    )
    older_correction = engaged.model_copy(
        update={
            "request_id": "correction",
            "created_at": now - 3 * day,
            "selected_pattern_ids": ["p1"],
            "final_outcome": BehaviorOutcome.DERAILED,
            "auto_feedback_payload": {"source": "mixed"},
        }
    )
    neutral = engaged.model_copy(
        update={
            "request_id": "neutral",
            "selected_pattern_ids": ["p1"],
            "final_outcome": BehaviorOutcome.NEUTRAL,
        }
    )
    excluded = [
        {"effects_applied": False},
        {"final_outcome": None},
        {"final_outcome": BehaviorOutcome.IGNORED},
        {"manual_labels": ["手标"]},
        {"disabled": True},
        {"created_at": now + 1},
        {"created_at": now - 7 * day - 1},
        {"auto_feedback_payload": {"source": "ambient"}},
        {"auto_feedback_payload": {"source": "session", "shadow_feedback": {"reason": "timeout"}}},
        {"auto_feedback_payload": {}},
    ]
    excluded_runs = [
        engaged.model_copy(update={"request_id": f"excluded-{index}", "selected_pattern_ids": ["p1"], **fields})
        for index, fields in enumerate(excluded)
    ]

    scores = build_recent_behavior_scores([engaged, older_correction, neutral, *excluded_runs], now)
    assert scores == pytest.approx({"p1": (2 - 3 * 0.5) / (5 + 1 + 0.5 + 1), "p2": 2 / (5 + 1)})
    profile_scores, sample_counts = build_recent_behavior_profile([engaged, older_correction, neutral], now)
    assert profile_scores == pytest.approx(scores)
    assert sample_counts == {"p1": 3, "p2": 1}


async def test_behavior_settlement_refreshes_recent_scores(tmp_path, monkeypatch) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from pallas.product.llm import behavior_feedback as feedback
    from pallas.product.llm.memory import followup_guard

    day = 86400
    now = 10 * day
    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(feedback, "is_llm_session_store_available", lambda: True)
    monkeypatch.setattr(feedback, "_recent_behavior_scores", {})
    monkeypatch.setattr(feedback, "list_group_ambient_messages", AsyncMock(return_value=[]))
    monkeypatch.setattr(followup_guard, "refresh_plan_index", AsyncMock())
    followup = SimpleNamespace(role="user", user_id=7, created_at=now - 100, content="哈哈")
    monkeypatch.setattr(feedback, "list_user_llm_messages", AsyncMock(return_value=[followup]))

    pattern = BehaviorPattern(
        pattern_id="p1", scene=BehaviorScene.SMALLTALK, action=BehaviorAction.ACK_THEN_SHORT_REPLY, success_score=-100
    )
    save_behavior_patterns([pattern])
    append_behavior_run(
        BehaviorRun(
            request_id="pending",
            created_at=now - 120,
            bot_id=9,
            user_id=7,
            scene=pattern.scene,
            selected_pattern_ids=[pattern.pattern_id],
        )
    )

    assert await feedback.settle_pending_behavior_runs(now=now) == 1
    weight = 2 ** (-120 / (3 * day))
    assert feedback.recent_behavior_scores() == pytest.approx({"p1": 2 * weight / (5 + weight)})
    assert list_behavior_patterns()[0].success_score == -98

    monkeypatch.setattr(feedback, "_recent_behavior_scores", {})
    await feedback.restore_recent_behavior_scores(now=now)
    assert feedback.recent_behavior_scores() == pytest.approx({"p1": 2 * weight / (5 + weight)})
    assert list_behavior_patterns()[0].success_score == -98

    assert await feedback.settle_pending_behavior_runs(now=now + 7 * day) == 0
    assert feedback.recent_behavior_scores() == {}
    assert list_behavior_patterns()[0].success_score == -98


def test_behavior_hint_survives_only_with_prompt_budget() -> None:
    from pallas.product.llm.budget import trim_messages_to_char_budget
    from pallas.product.llm.models import ChatCompletionMessage
    from pallas.product.llm.turn_style_layers import apply_turn_hints

    text = build_behavior_hint_text(
        scene=BehaviorScene.PROVOCATION,
        actions=[
            BehaviorAction.LIGHT_TEASE_AND_CLOSE,
            BehaviorAction.AVOID_FORCED_TOPIC_SHIFT,
        ],
    )
    assert "【本轮行为参考】" in text
    assert "轻吐槽一句就收" in text
    assert "别突然拐去别的话题" in text
    assert len(text) < 120
    user = ChatCompletionMessage(role="user", content="哈哈")
    messages = apply_turn_hints([user], {"behavior": text, "variation": text, "tone": ""})
    assert [m.content for m in messages] == [text, user.content]
    assert messages[0].source_token == "behavior"
    trimmed = trim_messages_to_char_budget(messages, system_prompt="", budget_chars=2)
    assert trimmed == [user] and all(m.source_token != "behavior" for m in trimmed)


def test_map_behavior_outcome_score() -> None:
    assert map_behavior_outcome_score(BehaviorOutcome.ENGAGED) == 2
    assert map_behavior_outcome_score(BehaviorOutcome.DERAILED) == -3


def test_infer_behavior_outcome_detects_engaged() -> None:
    run = BehaviorRun(
        request_id="req-1",
        created_at=100,
        scene=BehaviorScene.PROVOCATION,
        reply_text="少来。",
    )
    turns = [
        type("Turn", (), {"role": "assistant", "content": "少来。", "created_at": 100})(),
        type("Turn", (), {"role": "user", "content": "哈哈那然后呢？", "created_at": 120})(),
    ]
    assert infer_behavior_outcome(run=run, turns=turns, now=130) == BehaviorOutcome.ENGAGED


@pytest.mark.parametrize(
    ("text", "outcome"),
    [
        ("牛牛，你又答偏了，我问的是日期？", BehaviorOutcome.DERAILED),
        ("串台了吧？", BehaviorOutcome.DERAILED),
        ("你别跑题好吗？", BehaviorOutcome.DERAILED),
        ("别扯远了", BehaviorOutcome.DERAILED),
        ("牛牛你在说啥呢？", BehaviorOutcome.AWKWARD),
        ("什么玩意儿？", BehaviorOutcome.AWKWARD),
        ("你答非所问。", BehaviorOutcome.DERAILED),
        ("不是这个啊。", BehaviorOutcome.DERAILED),
        ("你说错了 苏神很坏", BehaviorOutcome.AWKWARD),
        ("哈哈，你看错了。", BehaviorOutcome.AWKWARD),
        ("这个怪物不难打", BehaviorOutcome.NEUTRAL),
        ("不是这个游戏，是另一个", BehaviorOutcome.NEUTRAL),
        ("他说“你答偏了”，我觉得你没跑题", BehaviorOutcome.NEUTRAL),
        ("广播串台了", BehaviorOutcome.NEUTRAL),
        ("刚才说错了", BehaviorOutcome.NEUTRAL),
        ("周末打算去旅行", BehaviorOutcome.NEUTRAL),
        ("这个方案不行", BehaviorOutcome.NEUTRAL),
        ("行啊", BehaviorOutcome.ENGAGED),
        ("我没看懂这本书", BehaviorOutcome.NEUTRAL),
    ],
)
def test_behavior_distinguishes_correction_from_topic_discussion(text, outcome):
    from types import SimpleNamespace

    run = BehaviorRun(request_id="correction", user_id=22, created_at=100, scene=BehaviorScene.SMALLTALK)
    turn = SimpleNamespace(role="user", user_id=22, created_at=110, content=text)
    actual, feedback = infer_behavior_feedback(run=run, turns=[turn], now=200)
    assert actual == outcome
    if outcome == BehaviorOutcome.DERAILED:
        assert feedback["matched_signal"] == "derailed_token"
        assert feedback["matched_tokens"] and "日期" not in str(feedback)


def test_followup_does_not_correct_two_different_replies():
    from types import SimpleNamespace

    run = BehaviorRun(request_id="older", user_id=22, created_at=100, scene=BehaviorScene.SMALLTALK)
    turns = [
        SimpleNamespace(role="user", user_id=22, created_at=110, content="哈哈"),
        SimpleNamespace(role="assistant", user_id=22, created_at=115, content="那就是明天"),
        SimpleNamespace(role="assistant", user_id=33, created_at=116),
        SimpleNamespace(role="assistant", user_id=22, created_at=None),
        SimpleNamespace(role="user", user_id=22, created_at=120, content="你跑题了"),
    ]
    assert infer_behavior_outcome(run=run, turns=turns, now=220) == BehaviorOutcome.ENGAGED
    newer = run.model_copy(update={"request_id": "newer", "created_at": 115})
    assert infer_behavior_outcome(run=newer, turns=turns, now=220) == BehaviorOutcome.DERAILED


def test_infer_behavior_outcome_detects_ignored_after_window() -> None:
    run = BehaviorRun(request_id="req-1", created_at=100, scene=BehaviorScene.SMALLTALK)
    assert infer_behavior_outcome(run=run, turns=[], now=220) == BehaviorOutcome.IGNORED
    from pallas.product.llm.behavior import observe_group_activity

    run = run.model_copy(update={"bot_id": 101, "group_id": 102, "user_id": 103})
    observe_group_activity(101, 102, 104, 115)
    assert infer_behavior_outcome(run=run, turns=[], now=220) == BehaviorOutcome.IGNORED
    observe_group_activity(101, 102, 103, 130)
    observe_group_activity(101, 102, 103, 200)
    outcome, evidence = infer_behavior_feedback(run=run, turns=[], now=220)
    assert outcome == BehaviorOutcome.NEUTRAL
    assert evidence["shadow_feedback"]["reason"] == "same_user_activity"
    assert evidence["observed_turn_count"] == 1


def test_infer_behavior_outcome_uses_group_ambient_reply() -> None:
    run = BehaviorRun(
        request_id="req-ambient-1",
        created_at=100,
        scene=BehaviorScene.PROVOCATION,
        reply_text="少来。",
    )
    ambient_turns = [
        type("Turn", (), {"role": "user", "content": "哈哈那然后呢？", "created_at": 120})(),
    ]
    assert infer_behavior_outcome(run=run, turns=[], ambient_turns=ambient_turns, now=130) == BehaviorOutcome.ENGAGED


def test_infer_behavior_outcome_uses_group_ambient_derailed_signal() -> None:
    run = BehaviorRun(
        request_id="req-ambient-2",
        created_at=100,
        scene=BehaviorScene.SMALLTALK,
        reply_text="突然去聊庆典。",
    )
    ambient_turns = [
        type("Turn", (), {"role": "user", "content": "你别转话题啊，还在说抽卡", "created_at": 118})(),
    ]
    assert infer_behavior_outcome(run=run, turns=[], ambient_turns=ambient_turns, now=130) == BehaviorOutcome.DERAILED
    ambient_turns[0].content = "这张照片别转发"
    assert infer_behavior_outcome(run=run, turns=ambient_turns, now=130) == BehaviorOutcome.NEUTRAL


def test_infer_behavior_outcome_marks_unpicked_group_flow_as_ignored() -> None:
    run = BehaviorRun(
        request_id="req-ambient-3",
        created_at=100,
        scene=BehaviorScene.SMALLTALK,
        reply_text="那你们继续。",
    )
    ambient_turns = [
        type("Turn", (), {"role": "user", "content": "我十连又歪了", "created_at": 118})(),
        type("Turn", (), {"role": "user", "content": "继续说抽卡那个", "created_at": 126})(),
    ]
    assert infer_behavior_outcome(run=run, turns=[], ambient_turns=ambient_turns, now=130) == BehaviorOutcome.IGNORED


def test_infer_behavior_feedback_includes_derailed_evidence() -> None:
    run = BehaviorRun(
        request_id="req-evidence-1",
        created_at=100,
        user_id=22,
        scene=BehaviorScene.SMALLTALK,
        reply_text="突然去聊庆典。",
    )
    ambient_turns = [
        type(
            "Turn",
            (),
            {
                "role": "user",
                "user_id": 33,
                "content": "你别转话题啊，还在说抽卡",
                "created_at": 118,
            },
        )(),
    ]
    outcome, payload = infer_behavior_feedback(run=run, turns=[], ambient_turns=ambient_turns, now=130)
    assert outcome == BehaviorOutcome.DERAILED
    assert payload["source"] == "ambient"
    assert payload["matched_signal"] == "derailed_token"
    assert "别转话题" in payload["matched_tokens"]
    assert payload["observed_turn_count"] == 1
    assert payload["shadow_feedback"] == {
        "status": "insufficient_evidence",
        "reason": "bystander_only",
        "observed_turn_count": 1,
    }


def test_infer_behavior_feedback_marks_no_followup_as_shadow_only_evidence() -> None:
    run = BehaviorRun(
        request_id="req-shadow-timeout",
        created_at=100,
        scene=BehaviorScene.SMALLTALK,
        selected_pattern_ids=["p1"],
    )

    outcome, payload = infer_behavior_feedback(run=run, turns=[], now=300)

    assert outcome == BehaviorOutcome.IGNORED
    assert payload["source"] == "timeout"
    assert payload["shadow_feedback"] == {
        "status": "insufficient_evidence",
        "reason": "timeout_without_followup",
        "observed_turn_count": 0,
    }
    assert map_behavior_outcome_score(outcome) == -1


def test_same_second_feedback_preserves_user_scope():
    from types import SimpleNamespace

    run = BehaviorRun(request_id="tie", created_at=100, user_id=22, scene=BehaviorScene.SMALLTALK)
    same = SimpleNamespace(role="user", user_id=22, created_at=100, content="收到")
    other = SimpleNamespace(role="user", user_id=33, created_at=100, content="路过")
    for turns, ambient in (([same], []), ([], [same]), ([same], [other])):
        assert infer_behavior_feedback(run=run, turns=turns, ambient_turns=ambient, now=120) == (None, {})
        assert infer_behavior_feedback(run=run, turns=turns, ambient_turns=ambient, now=400) == (None, {})
    followup = SimpleNamespace(role="user", user_id=22, created_at=110, content="确实")
    bystander = SimpleNamespace(role="user", user_id=33, created_at=115, content="别转话题")
    assert infer_behavior_feedback(run=run, turns=[same], ambient_turns=[bystander], now=400) == (None, {})
    for turns, ambient in (([same, followup], [bystander]), ([same], [followup, bystander])):
        assert infer_behavior_feedback(run=run, turns=turns, ambient_turns=ambient, now=400)[0] == BehaviorOutcome.ENGAGED
    run.user_text = "收到"
    assert infer_behavior_feedback(run=run, turns=[same], now=400)[0] == BehaviorOutcome.IGNORED
    assert infer_behavior_feedback(run=run, turns=[other], ambient_turns=[other], now=400)[0] == BehaviorOutcome.IGNORED


def test_infer_behavior_feedback_marks_bystander_only_as_shadow_evidence() -> None:
    run = BehaviorRun(
        request_id="req-shadow-bystander",
        created_at=100,
        user_id=22,
        bot_id=99,
        scene=BehaviorScene.SMALLTALK,
    )
    ambient_turns = [
        type(
            "Turn",
            (),
            {"role": "user", "user_id": 33, "content": "大家接着聊原来的话题", "created_at": 118},
        )(),
    ]

    outcome, payload = infer_behavior_feedback(
        run=run,
        turns=[],
        ambient_turns=ambient_turns,
        now=130,
    )

    assert outcome == BehaviorOutcome.IGNORED
    assert payload["source"] == "ambient"
    assert payload["shadow_feedback"] == {
        "status": "insufficient_evidence",
        "reason": "bystander_only",
        "observed_turn_count": 1,
    }


@pytest.mark.parametrize(
    ("ambient_user_id", "bot_id"),
    [(22, None), (None, None), (99, 99)],
    ids=["same-user", "unknown-sender", "bot-sender"],
)
def test_infer_behavior_feedback_does_not_call_unverified_ambient_a_bystander(
    ambient_user_id,
    bot_id,
) -> None:
    run = BehaviorRun(
        request_id="req-shadow-not-bystander",
        created_at=100,
        user_id=22,
        bot_id=bot_id,
        scene=BehaviorScene.SMALLTALK,
    )
    ambient_turns = [
        type(
            "Turn",
            (),
            {
                "role": "user",
                "user_id": ambient_user_id,
                "content": "大家接着聊原来的话题",
                "created_at": 118,
            },
        )(),
    ]

    outcome, payload = infer_behavior_feedback(
        run=run,
        turns=[],
        ambient_turns=ambient_turns,
        now=130,
    )

    assert outcome == BehaviorOutcome.IGNORED
    assert "shadow_feedback" not in payload


def test_infer_behavior_feedback_source_ignores_out_of_window_ambient() -> None:
    """窗外 ambient 消息不得影响来源归因：来源只看观察窗内消息。"""
    run = BehaviorRun(
        request_id="req-window-src",
        created_at=100,
        scene=BehaviorScene.SMALLTALK,
        reply_text="嗯。",
    )
    turns = [
        type("Turn", (), {"role": "user", "content": "然后呢？", "created_at": 130})(),
    ]
    ambient_turns = [
        type("Turn", (), {"role": "user", "content": "我十连又歪了", "created_at": 500})(),
    ]
    outcome, payload = infer_behavior_feedback(run=run, turns=turns, ambient_turns=ambient_turns, now=600)
    assert outcome == BehaviorOutcome.ENGAGED
    assert payload["source"] == "session"
    assert payload["observed_turn_count"] == 1


def test_infer_behavior_feedback_counts_out_of_window_session_as_outside_window() -> None:
    """窗外 session 消息不计入窗口内计数，只保留 followup_outside_window 归因。"""
    run = BehaviorRun(
        request_id="req-window-session",
        created_at=100,
        scene=BehaviorScene.SMALLTALK,
        reply_text="嗯。",
    )
    turns = [
        type("Turn", (), {"role": "user", "content": "然后呢？", "created_at": 500})(),
    ]
    outcome, payload = infer_behavior_feedback(run=run, turns=turns, now=600)
    assert outcome == BehaviorOutcome.NEUTRAL
    assert payload["matched_signal"] == "followup_outside_window"
    assert payload["observed_turn_count"] == 0


def test_settle_behavior_run_outcome_persists_auto_feedback_payload(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    append_behavior_run(
        BehaviorRun(
            request_id="req-evidence-2",
            scene=BehaviorScene.SMALLTALK,
            auto_feedback_payload={
                "agent_trace": {
                    "agent_stage_plan": ["plan", "tool_loop", "generate"],
                    "tool_call_count": 1,
                }
            },
        )
    )
    updated = settle_behavior_run_outcome(
        "req-evidence-2",
        final_outcome=BehaviorOutcome.IGNORED,
        auto_feedback_payload={
            "source": "ambient",
            "matched_signal": "ambient_continued_without_pickup",
        },
    )
    assert updated is not None
    assert updated.auto_feedback_payload["source"] == "ambient"
    assert updated.auto_feedback_payload["agent_trace"]["tool_call_count"] == 1
    assert list_behavior_runs(limit=1)[0].auto_feedback_payload["matched_signal"] == (
        "ambient_continued_without_pickup"
    )
    assert list_behavior_runs(limit=1)[0].auto_feedback_payload["agent_trace"]["agent_stage_plan"] == [
        "plan",
        "tool_loop",
        "generate",
    ]


def test_insufficient_feedback_does_not_change_pattern_score(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    save_behavior_patterns([
        BehaviorPattern(
            pattern_id="p1",
            scene=BehaviorScene.SMALLTALK,
            action=BehaviorAction.ACK_THEN_SHORT_REPLY,
            success_score=4,
        )
    ])
    run = BehaviorRun(
        request_id="req-shadow-score",
        created_at=100,
        scene=BehaviorScene.SMALLTALK,
        selected_pattern_ids=["p1"],
    )
    append_behavior_run(run)

    outcome, payload = infer_behavior_feedback(run=run, turns=[], now=300)
    updated = settle_behavior_run_outcome(
        run.request_id,
        final_outcome=outcome,
        auto_feedback_payload=payload,
    )

    assert updated is not None
    assert updated.final_outcome is BehaviorOutcome.IGNORED
    assert updated.score_delta == 0
    assert updated.auto_feedback_payload["shadow_feedback"]["reason"] == "timeout_without_followup"
    assert list_behavior_patterns()[0].success_score == 4
    other = run.model_copy(update={"request_id": "ambient", "user_id": 7})
    append_behavior_run(other)
    turn = type("Turn", (), {"role": "user", "user_id": 8, "content": "有人打游戏吗？", "created_at": 110})()
    outcome, payload = infer_behavior_feedback(run=other, turns=[], ambient_turns=[turn], now=300)
    updated = settle_behavior_run_outcome(other.request_id, final_outcome=outcome, auto_feedback_payload=payload)
    assert updated.score_delta == 0
    assert list_behavior_patterns()[0].success_score == 4


def test_behavior_store_round_trip(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    save_behavior_patterns([
        BehaviorPattern(
            pattern_id="p1",
            scene=BehaviorScene.PROVOCATION,
            action=BehaviorAction.LIGHT_TEASE_AND_CLOSE,
        )
    ])
    rows = list_behavior_patterns()
    assert rows[0].pattern_id == "p1"


def test_ensure_default_behavior_patterns_seeds_once(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    first = ensure_default_behavior_patterns()
    assert len(first) >= 6
    assert all(item.pattern_id.startswith("seed-") for item in first)
    # 已有文件后再次 ensure 不覆盖
    upsert_behavior_pattern(
        BehaviorPattern(
            pattern_id="custom-1",
            scene=BehaviorScene.SMALLTALK,
            action=BehaviorAction.ACK_THEN_SHORT_REPLY,
        )
    )
    second = ensure_default_behavior_patterns()
    assert any(item.pattern_id == "custom-1" for item in second)
    assert len(second) == len(first) + 1


def test_behavior_pattern_upsert_and_delete(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    upsert_behavior_pattern(
        BehaviorPattern(
            pattern_id="p1",
            scene=BehaviorScene.PROVOCATION,
            action=BehaviorAction.LIGHT_TEASE_AND_CLOSE,
            success_score=1,
        )
    )
    upsert_behavior_pattern(
        BehaviorPattern(
            pattern_id="p1",
            scene=BehaviorScene.PROVOCATION,
            action=BehaviorAction.ACK_THEN_SHORT_REPLY,
            success_score=3,
        )
    )
    rows = list_behavior_patterns()
    assert len(rows) == 1
    assert rows[0].action == BehaviorAction.ACK_THEN_SHORT_REPLY
    assert rows[0].success_score == 3
    assert delete_behavior_pattern("p1") is True
    assert list_behavior_patterns() == []
    assert delete_behavior_pattern("missing") is False


def test_settle_behavior_run_outcome_updates_pattern_score(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    events = []
    monkeypatch.setattr("pallas.product.llm.turn_telemetry.record_turn_event", lambda **event: events.append(event))
    save_behavior_patterns([
        BehaviorPattern(
            pattern_id="p1",
            scene=BehaviorScene.PROVOCATION,
            action=BehaviorAction.LIGHT_TEASE_AND_CLOSE,
            success_score=0,
        )
    ])
    append_behavior_run(
        BehaviorRun(
            request_id="req-1",
            turn_id="a" * 32,
            scene=BehaviorScene.PROVOCATION,
            selected_pattern_ids=["p1"],
        )
    )
    updated = settle_behavior_run_outcome("req-1", final_outcome=BehaviorOutcome.ENGAGED)
    assert updated is not None
    assert updated.final_outcome == BehaviorOutcome.ENGAGED
    assert updated.score_delta == 2
    assert list_behavior_patterns()[0].success_score == 2
    assert settle_behavior_run_outcome("req-1", final_outcome=BehaviorOutcome.ENGAGED) is None
    assert len(events) == 1 and events[0]["turn_id"] == "a" * 32
    assert events[0]["reason"] == "engaged" and "pattern_scored" in events[0]["signals"]
    from pallas.product.llm.behavior_store import settle_behavior_batch, settlement_snapshot

    before_append = settlement_snapshot()
    for key in ("req-2", "req-3"):
        append_behavior_run(updated.model_copy(update={
            "request_id": key, "turn_id": "", "final_outcome": None, "effects_applied": False,
        }))
    batch = {key: (BehaviorOutcome.ENGAGED, {}) for key in ("req-1", "req-2", "req-3")}
    assert set(settle_behavior_batch(batch, before_append)) == {"req-2", "req-3"}
    assert not settle_behavior_batch(batch, settlement_snapshot())
    assert list_behavior_patterns()[0].success_score == 6


def test_behavior_run_annotation_update(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    append_behavior_run(
        BehaviorRun(
            request_id="req-1",
            scene=BehaviorScene.PROVOCATION,
            selected_actions=[BehaviorAction.LIGHT_TEASE_AND_CLOSE],
            final_outcome=BehaviorOutcome.NEUTRAL,
        )
    )
    updated = update_behavior_run_annotation(
        "req-1",
        labels=["像人", "作为参考保留"],
        final_outcome=BehaviorOutcome.ENGAGED,
    )
    assert updated is not None
    assert updated.manual_labels == ["像人", "作为参考保留"]
    assert updated.final_outcome == BehaviorOutcome.ENGAGED
    assert list_behavior_runs(limit=1)[0].manual_labels == ["像人", "作为参考保留"]

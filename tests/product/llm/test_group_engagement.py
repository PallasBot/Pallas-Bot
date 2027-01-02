from __future__ import annotations

import pytest

from pallas.product.llm.followup_window import (
    clear_followup_window,
    clear_followup_window_state,
    confirm_hard_speak_delivery,
    in_followup_window,
    is_followup_continuation,
    is_followup_stop_request,
    note_hard_speak_trigger,
)
from pallas.product.llm.group_activity import (
    clear_group_activity_for_tests,
    note_bot_delivery,
    observe_human_message,
    should_abandon_ordinary_reply,
)
from pallas.product.llm.memory.followup_guard import clear_followup_guard_state_for_tests
from pallas.product.llm.speak_perception import (
    clear_speak_perception_state,
    evaluate_speak_perception,
    message_addresses_other,
)


@pytest.fixture(autouse=True)
def reset_engagement_state() -> None:
    clear_followup_window_state()
    clear_group_activity_for_tests()
    clear_speak_perception_state()
    clear_followup_guard_state_for_tests()


def test_followup_window_requires_matching_delivery_and_relevant_text() -> None:
    token = note_hard_speak_trigger(1, 2, 3, window_seconds=45, max_total_seconds=180, now=100)
    assert token
    assert not in_followup_window(1, 2, 3, window_seconds=45, max_total_seconds=180, now=101)
    assert not confirm_hard_speak_delivery(
        1, 2, 3, "wrong", window_seconds=45, max_total_seconds=180, reply_text="你选番茄锅还是麻辣锅？", now=101
    )
    assert confirm_hard_speak_delivery(
        1, 2, 3, token, window_seconds=45, max_total_seconds=180, reply_text="你选番茄锅还是麻辣锅？", now=101
    )
    assert in_followup_window(1, 2, 3, window_seconds=45, max_total_seconds=180, now=102)
    assert is_followup_continuation(1, 2, 3, "番茄锅", window_seconds=45, max_total_seconds=180, now=102)
    assert is_followup_continuation(1, 2, 3, "然后呢", window_seconds=45, max_total_seconds=180, now=102)
    assert not is_followup_continuation(1, 2, 3, "小林你到哪了？", window_seconds=45, max_total_seconds=180, now=102)
    assert not is_followup_continuation(1, 2, 3, "今晚有人打游戏吗", window_seconds=45, max_total_seconds=180, now=102)
    assert not is_followup_continuation(1, 2, 3, "明天", window_seconds=45, max_total_seconds=180, now=102)
    assert not is_followup_continuation(1, 2, 3, "我去", window_seconds=45, max_total_seconds=180, now=102)
    assert not in_followup_window(1, 2, 4, window_seconds=45, max_total_seconds=180, now=102)
    assert not in_followup_window(1, 3, 3, window_seconds=45, max_total_seconds=180, now=102)
    assert not in_followup_window(1, 2, 3, window_seconds=45, max_total_seconds=180, now=150)

    new_token = note_hard_speak_trigger(1, 2, 3, window_seconds=45, max_total_seconds=180, now=120)
    assert not confirm_hard_speak_delivery(
        1, 2, 3, token, window_seconds=45, max_total_seconds=180, reply_text="旧回执", now=121
    )
    assert confirm_hard_speak_delivery(
        1, 2, 3, new_token, window_seconds=45, max_total_seconds=180, reply_text="新问题？", now=121
    )
    clear_followup_window(1, 2, 3)
    assert not in_followup_window(1, 2, 3, window_seconds=45, max_total_seconds=180, now=122)
    from pallas.product.llm.reply_necessity import evaluate_reply_necessity_gate

    gate = evaluate_reply_necessity_gate(text="番茄锅", is_followup=True)
    assert gate.decision == "proceed"
    from pallas.product.llm.reply_gate import evaluate_llm_reply_gate_result

    window = {"window_seconds": 45, "max_total_seconds": 180}
    for question, answer in [
        ("有线还是蓝牙？", "蓝牙的"),
        ("你几点走？", "明早八点"),
        ("什么时候见？", "明天下午三点半"),
        ("你去不去？", "我去"),
        ("你来不来？", "不来"),
    ]:
        token = note_hard_speak_trigger(1, 2, 3, **window)
        assert confirm_hard_speak_delivery(1, 2, 3, token, reply_text=question, **window)
        assert is_followup_continuation(1, 2, 3, answer, **window)
        assert evaluate_llm_reply_gate_result(answer, confirmed_followup=True).decision == "proceed"
    assert evaluate_llm_reply_gate_result("蓝牙的").reason == "incomplete"
    assert evaluate_llm_reply_gate_result("然后", confirmed_followup=True).decision == "skip"
    assert evaluate_llm_reply_gate_result("先别插话").decision == "skip"
    assert evaluate_llm_reply_gate_result("他说先别插话是什么意思？").decision == "proceed"


def test_reply_to_other_and_stop_request_override_followup_and_ambient() -> None:
    assert is_followup_stop_request("先别插话")
    assert is_followup_stop_request("安静点")
    assert not is_followup_stop_request("今天群里好安静啊")
    assert not is_followup_stop_request("特别回复一下")
    assert message_addresses_other(text="你看这个", raw_message="[CQ:at,qq=22] 你看这个", bot_id=11)
    assert message_addresses_other(text="@小林 你看", bot_id=11, bot_aliases=("牛牛",))
    assert message_addresses_other(
        text="同意", bot_id=11, replied_message_id=8, reply_sender_id=22, replied_target_is_bot=False
    )
    assert not message_addresses_other(
        text="同意", bot_id=22, replied_message_id=8, reply_sender_id=22, replied_target_is_bot=True
    )
    assert not message_addresses_other(text="@牛牛 你看", bot_id=11, bot_aliases=("牛牛",))

    other = evaluate_speak_perception(
        plain_text="小林你到哪了",
        aliases=("牛牛",),
        is_to_me=False,
        followup_active=True,
        addressed_elsewhere=True,
        ambient_rate=1.0,
    )
    assert not other.should_speak
    assert other.reason == "addressed_elsewhere"
    stopped = evaluate_speak_perception(
        plain_text="先别插话",
        aliases=("牛牛",),
        is_to_me=False,
        followup_active=True,
        stop_requested=True,
        ambient_rate=1.0,
    )
    assert not stopped.should_speak
    assert stopped.reason == "stop_request"


def test_observation_and_speaking_have_separate_limits():
    from pallas.product.llm.speak_perception import sample_ambient

    def view(now):
        return sample_ambient(9, 11, 1, 120, 1, 900, observe=True, record_ambient=False, now=now)

    assert view(100).should_speak and view(101).should_speak
    assert view(102).reason == "ambient_observation_budget"
    assert sample_ambient(9, 11, 1, 120, 1, 900, now=103).should_speak
    assert view(105).reason == "ambient_cooldown"
    assert view(300).reason == "ambient_budget"
    assert view(1004).should_speak


def test_observation_retains_missed_batch_and_rechecks_silence_once(monkeypatch):
    import asyncio
    import json
    from unittest.mock import AsyncMock

    from pallas.product.llm import provider_client
    from pallas.product.llm.ambient_turn_window import AmbientCandidate, cancel_window, window_for
    from pallas.product.llm.speak_perception import SpeakDecision

    model = AsyncMock(return_value={"content": '{"action":"REPLY","social_action":"JOKE","reply_message_id":12}'})
    monkeypatch.setattr(provider_client, "complete_chat_message", model)
    decisions = []
    rolls = iter([False, False, True])

    def offer(mid, body):
        window = window_for((9, 105))
        window.offer(AmbientCandidate(
            sender=8, message_id=mid, text=body,
            sample=lambda: SpeakDecision(True, "ambient") if next(rolls) else SpeakDecision(False, "ambient_miss"),
            resolve=lambda result, chosen: decisions.append((mid, result.reason)),
        ), model_enabled=True)
        return window

    async def exercise():
        window = offer(11, "昨天新买的烤箱")
        assert not window.finish()
        window = offer(12, "出来一块煤炭")
        assert not window.finish()
        assert not decisions and not model.await_count
        await window.finish(quiet=True)
        assert not window.finish(quiet=True)
        assert model.await_count == 1
        options = json.loads(model.await_args.args[0][-1]["content"])
        assert [o["id"] for o in options] == [11, 12]
        assert options[0]["speaker"] == options[1]["speaker"] != 8
        assert sorted(decisions) == [(11, "ambient_coalesced"), (12, "ambient")]
        window = offer(13, "先等我一下")
        cancel_window((9, 105))
        assert not window.finish() and model.await_count == 1

    asyncio.run(exercise())


def test_group_activity_suppresses_unanswered_and_group_dialogue_but_allows_open_turns(monkeypatch, tmp_path) -> None:
    class ZeroRandom:
        def random(self) -> float:
            return 0.0

    observe_human_message(42, 10, message_id=1, now=100)
    note_bot_delivery(42, bot_id=9, trigger="ambient", now=101)
    unanswered = observe_human_message(42, 10, message_id=2, now=102)
    assert unanswered.bot_recently_replied
    assert unanswered.bot_unanswered
    blocked = evaluate_speak_perception(
        plain_text="今天天气真不错",
        aliases=("牛牛",),
        is_to_me=False,
        bot_id=9,
        group_id=42,
        bot_recently_replied=unanswered.bot_recently_replied,
        bot_unanswered=unanswered.bot_unanswered,
        ambient_rate=1.0,
        rng=ZeroRandom(),
    )
    assert not blocked.should_speak
    assert blocked.reason == "bot_unanswered"

    clear_group_activity_for_tests()
    clear_speak_perception_state()
    observe_human_message(43, 10, message_id=10, now=200)
    observe_human_message(43, 11, message_id=11, now=201)
    dialogue = observe_human_message(43, 10, message_id=12, now=202)
    assert dialogue.has_recent_back_and_forth
    from pallas.product.llm.group_activity import has_interleaved_speakers

    assert has_interleaved_speakers(43, 12, 10, 9)
    assert not has_interleaved_speakers(43, 11, 11, 9)
    assert not has_interleaved_speakers(43, 99, 10, 9)
    assert not has_interleaved_speakers(43, 12, 10, 11)
    quiet = evaluate_speak_perception(
        plain_text="哈哈哈确实",
        aliases=("牛牛",),
        is_to_me=False,
        bot_id=9,
        group_id=43,
        has_recent_back_and_forth=True,
        ambient_rate=1.0,
        rng=ZeroRandom(),
    )
    assert not quiet.should_speak
    assert quiet.reason == "back_and_forth"
    open_question = evaluate_speak_perception(
        plain_text="有人知道这个怎么修吗？",
        aliases=("牛牛",),
        is_to_me=False,
        bot_id=9,
        group_id=43,
        ambient_rate=1.0,
        rng=ZeroRandom(),
    )
    assert open_question.should_speak
    assert open_question.reason == "ambient"
    other_account = evaluate_speak_perception(
        plain_text="有人知道这个怎么修吗？",
        aliases=("牛牛",),
        is_to_me=False,
        bot_id=10,
        group_id=43,
        ambient_rate=1.0,
        rng=ZeroRandom(),
    )
    assert not other_account.should_speak
    assert other_account.reason == "ambient_cooldown"
    shared = evaluate_speak_perception(
        plain_text="我第一次做蛋糕成功了！",
        aliases=("牛牛",),
        is_to_me=False,
        bot_id=9,
        group_id=46,
        ambient_rate=1.0,
        rng=ZeroRandom(),
    )
    assert shared.should_speak
    assert shared.reason == "ambient"
    from pallas.product.llm.current_turn_decision import CurrentTurnDecisionInput, decide_current_turn_by_rule
    from pallas.product.llm.reply_necessity import evaluate_reply_necessity_gate
    from pallas.product.llm.reply_variation import should_wait_for_more

    for text in ("你不是睡够了才上班的吗", "你这也不是挺爽的吗", "请问你是刚才那个人吗", "那你截个图发给我，我看看能不能找到"):
        assert not evaluate_speak_perception(
            plain_text=text, aliases=(), is_to_me=False, bot_id=9, group_id=47,
            rng=ZeroRandom(), record_ambient=False,
        ).should_speak

    from pallas.product.llm.config import LlmConfig
    from pallas.product.llm.memory.auto_episode import is_plan_share

    cfg = LlmConfig(llm_chat_enabled=True, llm_memory_rag_enabled=True, llm_memory_auto_episode_enabled=True)
    for text in ("我正在思考", "我在学校那会", "我明天不去考试", "我明天要考吗", "我明天要帮他准备考试", "我明天考试取消了"):
        assert not is_plan_share(text, 8, cfg)
    for text in ("我准备做两个杯子送他", "我打算做视频，还是算了", "我正在做一期视频"):
        assert not is_plan_share(text, 8, cfg)
    for text in ("我明天要考试了", "我下周去面试", "我打算做一期视频", "我准备去跑马拉松了", "我准备做两个杯子"):
        assert is_plan_share(text, 8, cfg)
        assert evaluate_speak_perception(
            plain_text=text, aliases=(), is_to_me=False, bot_id=9, group_id=47,
            rng=ZeroRandom(), record_ambient=False,
        ).should_speak
        assert evaluate_reply_necessity_gate(text=text, ambient_selected=True).decision == "proceed"
        assert decide_current_turn_by_rule(CurrentTurnDecisionInput(text=text)).action.value == "REPLY"

    for text in ("有人知道这个怎么修吗？", "我第一次做蛋糕成功了！", "我的项目终于上线了"):
        assert not should_wait_for_more(text)
        assert evaluate_reply_necessity_gate(text=text, ambient_selected=True).decision == "proceed"
        assert evaluate_reply_necessity_gate(text=text, ambient_selected=True, user_affinity=-1).decision == "skip"
        assert decide_current_turn_by_rule(CurrentTurnDecisionInput(text=text)).action.value == "REPLY"
    assert should_wait_for_more("大家等下，我补一句…")
    for question in ("注销账号会自动删除好友吗", "注销账号会自动删除好友吗？"):
        assert not should_wait_for_more(question, ambient_selected=True)
        assert evaluate_reply_necessity_gate(text=question, ambient_selected=True).decision == "proceed"
        assert evaluate_reply_necessity_gate(text=question, ambient_selected=True, recent_bot_reply_count=1).decision == "skip"
        assert evaluate_reply_necessity_gate(text=question, ambient_selected=True, user_affinity=-1).decision == "skip"
        assert evaluate_reply_necessity_gate(text=question, ambient_selected=True, has_recent_back_and_forth=True).decision == "skip"
    for fragment in ("什么鬼", "两三百吗", "这个到底应该怎么选啊", "你们知道吗", "你们怎么了", "面包烤成了板砖"):
        assert evaluate_speak_perception(
            plain_text=fragment, aliases=(), is_to_me=True, bot_id=9, group_id=47,
        ).should_speak
        assert evaluate_reply_necessity_gate(text=fragment, ambient_selected=True).decision == "proceed"
        assert evaluate_speak_perception(
            plain_text=fragment, aliases=(), is_to_me=False, bot_id=9, group_id=47,
            defer_sample=True,
        ).reason == "ambient_candidate"
    assert should_wait_for_more("等等，我再补充一句可以吗？", ambient_selected=True)
    assert evaluate_reply_necessity_gate(text="哈哈", ambient_selected=True).decision == "skip"
    assert evaluate_reply_necessity_gate(
        text="我的项目终于上线了", ambient_selected=True, recent_bot_reply_count=1
    ).decision == "skip"
    assert evaluate_reply_necessity_gate(text="我第一次做蛋糕成功了！").decision == "skip"

    from pallas.product.llm.behavior import BehaviorRun, infer_behavior_feedback
    from pallas.product.llm.behavior_feedback import build_topic_interests
    from pallas.product.llm.session_models import LlmChatTurn

    run = BehaviorRun(
        request_id="a",
        bot_id=9,
        group_id=47,
        user_id=7,
        created_at=100,
        scene="smalltalk",
        user_text="我买了个键盘",
        reply_text="我想看键盘的配色",
    )
    answer = LlmChatTurn(role="user", user_id=7, content="键盘是蓝色的", created_at=120)
    other = answer.model_copy(update={"user_id": 8, "content": "你别转话题"})
    outcome, payload = infer_behavior_feedback(run=run, turns=[answer], ambient_turns=[other], now=200)
    assert outcome.value == "neutral"
    run.final_outcome, run.auto_feedback_payload = outcome, payload
    later = run.model_copy(update={"request_id": "b", "created_at": 90100, "reply_text": "键盘换轴了吗？"})
    assert not build_topic_interests([run], 90200)
    interests = build_topic_interests([later, run], 90200)
    assert set(interests) == {(9, 47, 7)}
    assert "键盘" in interests[9, 47, 7]
    assert not interests[9, 47, 7]["键盘"].choice
    familiar = run.model_copy(update={"reply_text": "键盘是蓝色的吗？"})
    assert not build_topic_interests([familiar, later], 90200)
    enthusiastic = later.model_copy(update={"reply_text": "我想看看！"})
    assert "键盘" in build_topic_interests([familiar, enthusiastic], 90200)[9, 47, 7]
    from pallas.product.llm.behavior import confirmed_topics

    media = "[CQ:image,file=example.jpg,url=https://example.org/test]"
    assert not confirmed_topics(run.model_copy(update={"user_text": media}), media)
    volunteered = run.model_copy(update={
        "reply_text": "键盘配色是蓝色还是白色？",
        "final_outcome": None,
        "auto_feedback_payload": {"voluntary_reply": True},
    })
    short_answer = answer.model_copy(update={"content": "蓝色的"})
    ack = answer.model_copy(update={"content": "嗯", "created_at": 115})

    def split_topics(first, second):
        return infer_behavior_feedback(run=volunteered, turns=[first, second], now=200)[1].get("confirmed_topics", [])

    assert "键盘" in split_topics(ack, answer)
    assert not split_topics(ack, answer.model_copy(update={"user_id": 8}))
    assert not split_topics(ack, answer.model_copy(update={"created_at": 180}))
    assert not split_topics(ack.model_copy(update={"content": "别说了"}), answer)
    outcome, evidence = infer_behavior_feedback(run=volunteered, turns=[short_answer], now=200)
    assert "键盘" in evidence.get("confirmed_topics", [])
    assert not confirmed_topics(volunteered, "这就下班了")
    assert not confirmed_topics(volunteered, "别说了")
    assert not infer_behavior_feedback(run=volunteered, turns=[], ambient_turns=[short_answer], now=200)[1].get("confirmed_topics")
    volunteered.final_outcome = outcome
    volunteered.auto_feedback_payload.update(evidence)
    assert not build_topic_interests([volunteered], 90200)
    assert "键盘" in build_topic_interests([volunteered, later], 90200)[9, 47, 7]
    assert not build_topic_interests([volunteered, later.model_copy(update={"user_id": 8})], 90200)
    assert not build_topic_interests([volunteered, later.model_copy(update={"created_at": 200})], 90200)
    assert not build_topic_interests([volunteered.model_copy(update={"auto_feedback_payload": evidence}), later], 90200)
    implicit = volunteered.model_copy(update={"reply_text": "这种配色真合我心意", "final_outcome": None})
    outcome, payload = infer_behavior_feedback(run=implicit, turns=[answer], now=200)
    implicit.final_outcome = outcome
    implicit.auto_feedback_payload = {**payload, "voluntary_reply": True}
    assert "键盘" in build_topic_interests([implicit, later], 90200)[9, 47, 7]
    assert not build_topic_interests([implicit, later.model_copy(update={"reply_text": "听着不错"})], 90200)
    assert not confirmed_topics(implicit, implicit.user_text)
    correction = later.model_copy(update={"created_at": 91000, "final_outcome": "derailed", "score_delta": -3})
    assert not build_topic_interests([later, run, correction], 92000)
    assert not build_topic_interests([later, run], 90200 + 15 * 86400)
    text = "我换了新键盘"
    from pallas.product.llm import behavior_feedback

    monkeypatch.setattr(behavior_feedback, "_interests", interests)
    assert behavior_feedback.matched_interest(9, 47, 7, text)
    assert behavior_feedback.matched_interest(9, 47, 7, "我的键盘终于组好了！").term == "键盘"
    assert not interests[9, 47, 7]["键盘"].voluntary
    from pallas.product.llm.behavior import BehaviorOutcome

    # 自己挑过的话题可以再考虑，但不代表对方感兴趣。
    picked = volunteered.model_copy(update={
        "final_outcome": BehaviorOutcome.IGNORED,
        "auto_feedback_payload": {
            "voluntary_reply": True, "social_pick": True, "shadow_feedback": {"reason": "timeout_without_followup"},
        },
    })
    assert not build_topic_interests([picked], 90200)
    learn = behavior_feedback.build_social_history
    scope = 9, 47, 7
    history = learn([picked], 90200)[scope]
    assert history.topics["键盘"] == 1 and not history.scenes
    assert not learn([picked, correction], 92000)[scope].topics
    assert not learn([picked], 90200 + 14 * 86400)
    assert not learn([picked.model_copy(update={"auto_feedback_payload": {"voluntary_reply": True}})], 90200)

    engaged = later.model_copy(update={"final_outcome": BehaviorOutcome.ENGAGED})
    assert learn([engaged], 90200)[scope].scenes["smalltalk"] == 1
    received = engaged.model_copy(update={"reply_text": "键盘用得还顺手吗"})
    assert not learn([received], 90200)[scope].topics
    assert not learn([engaged, correction], 92000)[scope].scenes["smalltalk"]
    assert not learn([engaged.model_copy(update={"scene": "light_help"})], 90200)
    active = build_topic_interests([run, engaged], 90200)[9, 47, 7]["键盘"]
    assert active.last_engaged
    update = "我的键盘换了静音轴以后感觉手感有点软，打了一晚上字还在适应"
    assert behavior_feedback.participation_for_turn(
        (9, 47, 7), "别转话题，我说的是杯子上的裂纹", cfg, ambient=False, unquoted=True
    ).give_space
    assert not behavior_feedback.participation_for_turn(
        (9, 47, 7), "这张照片别转发", cfg, ambient=False, unquoted=True
    ).give_space
    for share in ("我换了新键盘", "指弹吉他好难练", "新键盘已经归猫了", "我又把面包烤糊了，服了"):
        assert evaluate_speak_perception(
            plain_text=share, aliases=(), is_to_me=False, bot_id=9, group_id=99,
            defer_sample=True,
        ).reason == "ambient_candidate"
        assert evaluate_reply_necessity_gate(text=share, ambient_selected=True).decision == "proceed"
        assert decide_current_turn_by_rule(CurrentTurnDecisionInput(text=share)).action.value == "REPLY"
    for private in ("我换了手机号", "我去了医院检查", "我换了新键盘，别再问", "验证码是1234", "你昨天在做什么"):
        assert evaluate_reply_necessity_gate(text=private, ambient_selected=True).decision == "skip"
    assert evaluate_speak_perception(
        plain_text=update, aliases=(), is_to_me=False,
        bot_id=9, group_id=47, rng=ZeroRandom(), record_ambient=False,
    ).should_speak
    assert evaluate_reply_necessity_gate(
        text=update, ambient_selected=True, has_recent_back_and_forth=True,
    ).decision == "skip"
    day_later = build_topic_interests([run, engaged], 90100 + 86400)[9, 47, 7]["键盘"]
    assert not day_later.last_engaged
    for flag in ("rejection_tone", "shadow_feedback"):
        rejected = run.model_copy(update={"auto_feedback_payload": {**run.auto_feedback_payload, flag: True}})
        assert not build_topic_interests([rejected, later], 90200)
    mixed = run.model_copy(update={"auto_feedback_payload": {**run.auto_feedback_payload, "confirmed_topics": ["键盘", "耳机"]}})
    headphones = later.model_copy(update={"reply_text": "耳机换了吗？", "auto_feedback_payload": {"confirmed_topics": ["耳机"]}})
    assert set(build_topic_interests([mixed, headphones, later], 90200)[9, 47, 7]) == {"键盘"}
    quiet = later.model_copy(update={"created_at": 90300})
    cooled = build_topic_interests([run, engaged, quiet], 90400)[9, 47, 7]["键盘"]
    assert not cooled.last_engaged
    own = run.model_copy(update={"reply_text": "我更喜欢静音键盘。"})
    assert build_topic_interests([own, later], 90200)[9, 47, 7]["键盘"].choice == "我更喜欢静音键盘"
    changed = later.model_copy(update={"reply_text": "我选机械键盘。"})
    assert build_topic_interests([own, changed], 90200)[9, 47, 7]["键盘"].choice == "我选机械键盘"
    from pallas.product.llm.behavior_feedback import account_choice, build_account_choices

    other_group = [r.model_copy(update={"group_id": 48, "user_id": 8}) for r in (own, later)]
    choices = build_account_choices(build_topic_interests([own, later, *other_group], 90200))
    assert account_choice(choices, 9, "静音键盘还是机械键盘？") == "静音键盘"
    preference = behavior_feedback.Participation(choice="静音键盘")
    assert not preference.hint(ambient=False, memory="我选静音键盘", recent=[], allow_choices=True)
    assert not preference.hint(ambient=False, memory="", recent=["我选静音键盘"], allow_choices=True)
    assert not account_choice(choices, 10, "静音键盘还是机械键盘？")
    assert not account_choice(choices, 9, "键盘怎么修？")
    assert not account_choice(choices, 9, "静音键盘还是？")
    assert not account_choice(choices, 9, "静音键盘还是机械键盘还是薄膜键盘？")
    assert not build_account_choices(build_topic_interests([own, later], 90200))
    assert not build_account_choices(build_topic_interests([own, changed, *other_group], 90200))
    evidence = [own, later, *other_group]
    assert build_account_choices(build_topic_interests(evidence, 90200 + 30 * 86400, for_account=True)) == choices
    assert not build_account_choices(build_topic_interests([*evidence, correction], 92000, for_account=True))
    assert not build_account_choices(build_topic_interests(evidence, 90200 + 91 * 86400, for_account=True))
    changed_elsewhere = changed.model_copy(update={"group_id": 49, "user_id": 10, "created_at": 92000})
    assert not build_account_choices(build_topic_interests([*evidence, changed_elsewhere], 93000, for_account=True))
    assert not build_account_choices(build_topic_interests([own, other_group[0]], 93000, for_account=True))
    overlapping = [r.model_copy(update={"auto_feedback_payload": {"confirmed_topics": ["静音", "键盘"]}}) for r in evidence]
    assert not build_account_choices(build_topic_interests([*overlapping, changed_elsewhere], 93000, for_account=True))
    assert build_topic_interests([implicit, later], 90200)[9, 47, 7]["键盘"].voluntary
    assert not behavior_feedback.matched_interest(9, 47, 8, text)
    assert not behavior_feedback.matched_interest(9, 47, 7, "键盘上有我的密码")
    from types import SimpleNamespace

    feedback = correction.model_copy(update={
        "auto_feedback_payload": {"source": "session", "matched_signal": "derailed_token"},
    })
    pauses = behavior_feedback.feedback_pauses
    key = (9, 47, 7)
    assert not pauses([feedback], 91900)
    for source in ("ambient", "timeout"):
        weak = feedback.model_copy(update={"auto_feedback_payload": {**feedback.auto_feedback_payload, "source": source}})
        assert not pauses([weak], 91001)
    recovered = engaged.model_copy(update={"created_at": 91010})
    assert not pauses([recovered, feedback], 91020)
    shadow = feedback.model_copy(update={"auto_feedback_payload": {**feedback.auto_feedback_payload, "shadow_feedback": {"reason": "bystander_only"}}})
    assert not pauses([shadow], 91001)
    assert pauses([feedback, quiet], 91020) == {key: 91900}
    monkeypatch.setattr(behavior_feedback, "_pause_until", pauses([feedback], 91001))
    monkeypatch.setattr(behavior_feedback, "time", SimpleNamespace(time=lambda: 91001))
    direct = behavior_feedback.participation_for_turn(key, text, cfg, ambient=False, unquoted=True)
    assert direct.give_space and not direct.topic
    assert not behavior_feedback.participation_for_turn((9, 48, 7), text, cfg, ambient=False, unquoted=True).give_space
    assert not behavior_feedback.participation_for_turn((9, 47, 8), text, cfg, ambient=False, unquoted=True).give_space
    assert not evaluate_speak_perception(
        plain_text="我的项目终于上线了", aliases=(), is_to_me=False, give_space=True,
        bot_id=9, group_id=47, rng=ZeroRandom(), record_ambient=False,
    ).should_speak
    assert evaluate_speak_perception(
        plain_text="我的项目终于上线了", aliases=(), is_to_me=True, give_space=True,
    ).should_speak
    assert evaluate_reply_necessity_gate(text=update, ambient_selected=True, give_space=True).decision == "skip"
    monkeypatch.setattr(behavior_feedback, "time", SimpleNamespace(time=lambda: 91900))
    assert not behavior_feedback.participation_for_turn(key, text, cfg, ambient=False, unquoted=True).give_space
    from pallas.product.llm.memory import followup_guard as guard

    monkeypatch.setenv("PALLAS_FOLLOWUP_STATE_PATH", str(tmp_path / "asked.json"))
    from pallas.product.llm.group_activity import recent_delivery_count

    assert recent_delivery_count([100, 200, 319], now=320) == 2
    assert recent_delivery_count([100], now=90200) == 0
    exam = dict(
        id=3, bot_id=9, group_id=47, subject_user_id=7, source="auto_episode",
        created_at=90100, content="我明天考科二", visibility="group",
    )
    key = (9, 47, 7)
    plans = guard.build_plan_index([exam], 90200)
    monkeypatch.setattr(guard, "_plans", plans)
    from datetime import datetime
    evening = int(datetime(2026, 12, 20, 20).timestamp())
    yesterday = dict(exam, created_at=evening - 86400)
    monkeypatch.setattr(guard, "_plans", {key: [yesterday]})
    assert guard.due_checkin(key, "晚上好", now=evening) == yesterday
    staged = dict(yesterday, content=yesterday["content"] + guard.PROGRESS_MARKER + "我的科二改期了")
    monkeypatch.setattr(guard, "_plans", {key: [staged]})
    assert not guard.due_checkin(key, "晚上好", now=evening)
    monkeypatch.setattr(guard, "_plans", {key: [yesterday]})
    assert guard.reports_completion("科二过了！")
    assert guard.reports_completion("科二又挂了")
    assert not guard.reports_completion("如果科二过了")
    result = SimpleNamespace(role="user", content="科二过了", user_id=7, created_at=evening - 200)
    assert guard.checkin_resolved(yesterday, [result])
    result.user_id = 8
    assert not guard.checkin_resolved(yesterday, [result])
    assert guard.asked_about_episode("今天怎么样？", yesterday["content"], checkin=True)
    assert not guard.asked_about_episode("今天怎么样？", yesterday["content"])
    for query in ("我很烦", "晚上好，别问了", "别人回来了", "我在做饭", "科二过了"):
        assert not guard.due_checkin(key, query, now=evening)
    assert not guard.due_checkin(key, "晚上好", now=evening - 86400)
    assert not guard.due_checkin(key, "晚上好", now=evening + 86400)
    assert not guard.due_checkin((9, 48, 7), "晚上好", now=evening)
    monkeypatch.setattr(guard, "_plans", plans)
    assert guard.ambient_plan(key, "科二又挂了", now=90200) == exam
    assert guard.ambient_plan(key, "我的科二终于考过了！", now=90200) == exam
    assert guard.ambient_plan(key, "过了！！！", now=90200) == exam
    for progress in ("过了！！！", "过啦！", "科二又挂了"):
        matched = bool(guard.ambient_plan(key, progress, now=90200))
        decision = evaluate_speak_perception(
            plain_text=progress, aliases=(), is_to_me=False, bot_id=9, group_id=47,
            rng=ZeroRandom(), record_ambient=False,
        )
        assert decision.should_speak
        assert evaluate_reply_necessity_gate(text=progress, ambient_selected=True).decision == "proceed"
        assert decide_current_turn_by_rule(CurrentTurnDecisionInput(text=progress)).action.value == "REPLY"
    assert not guard.ambient_plan(key, "过了！！！", now=90100 + 3 * 86400)
    assert not guard.ambient_plan(key, "科二又挂了", now=90100 + 8 * 86400)
    for unrelated in ("朋友科二又挂了", "科二取消了", "我明天去吃饭了", "我的科二还没开始", "我科二不是过了吗"):
        assert not guard.ambient_plan(key, unrelated, now=90200)
    assert not guard.ambient_plan((9, 47, 8), "过了", now=90200)
    second = dict(exam, id=4, content="我下周去面试")
    monkeypatch.setattr(guard, "_plans", guard.build_plan_index([exam, second], 90200))
    assert not guard.ambient_plan(key, "过了", now=90200)
    assert not guard.ambient_plan(key, "过啦！", now=90200)
    guard.stop_matching_plan(key, "科二取消了")
    assert not guard.ambient_plan(key, "科二又挂了", now=90200)
    guard.stop_matching_plan(key, "面试结束了", skipped=True)
    assert not guard.build_plan_index([exam, second], 90200)
    assert evaluate_speak_perception(
        plain_text=text,
        aliases=(),
        is_to_me=False,
        bot_id=9,
        group_id=47,
        rng=ZeroRandom(),
        record_ambient=False,
    ).should_speak
    assert evaluate_reply_necessity_gate(text=text, ambient_selected=True).decision == "proceed"
    assert (
        evaluate_reply_necessity_gate(text=text, ambient_selected=True, user_affinity=-1).decision
        == "skip"
    )
    assert decide_current_turn_by_rule(CurrentTurnDecisionInput(text=text)).action.value == "REPLY"
    import asyncio
    from types import SimpleNamespace

    from packages.llm_chat import chat_message
    from pallas.product.llm import turn_body
    from pallas.product.llm.ambient_turn_window import window_for
    from unittest.mock import Mock

    body_capture = Mock()
    monkeypatch.setattr(turn_body, "task_body_enabled", lambda: True)
    monkeypatch.setattr(turn_body, "record_task_body", body_capture)

    cfg = chat_message.get_llm_config().model_copy(update={
        "llm_chat_enabled": True,
        "llm_speak_perception_enabled": True,
        "llm_speak_ambient_enabled": True,
        "llm_speak_ambient_rate": 1.0,
    })
    selected = []
    monkeypatch.setattr(chat_message, "get_llm_config", lambda: cfg)
    monkeypatch.setattr(chat_message, "current_turn_model_configured", lambda: False)
    monkeypatch.setattr(chat_message, "is_llm_chat_service_enabled", lambda: True)
    monkeypatch.setattr(chat_message, "enqueue_chat", lambda bot, event, **kw: selected.append(kw))
    speaks = {}

    def capture_speak(**fields):
        if fields["stage"] == "speak":
            speaks[fields["message_id"]] = fields

    monkeypatch.setattr(chat_message, "emit_turn_telemetry", capture_speak)

    async def say(group, speaker, mid, body):
        event = SimpleNamespace(
            group_id=group, user_id=speaker, message_id=mid, get_plaintext=lambda: body, get_message=lambda: body
        )
        await chat_message.handle_llm_chat(SimpleNamespace(self_id=9), event)

    async def choose():
        clear_speak_perception_state()
        clear_group_activity_for_tests()
        await say(47, 7, 21, "我的键盘")
        await say(47, 7, 22, "终于组好了")
        assert [item.kwargs["input_text"] for item in body_capture.call_args_list] == ["我的键盘", "终于组好了"]
        assert all(item.args[0] == "turn" and len(item.args[1]) == 32 for item in body_capture.call_args_list)
        await say(47, 8, 23, "有人知道怎么修电脑吗？")
        assert not selected
        window = window_for((9, 47))
        window.finish()
        window.finish()
        assert len(selected) == 1
        assert selected[0]["plain"] == "有人知道怎么修电脑吗？"
        assert (selected[0]["user_id"], selected[0]["message_id"]) == (8, 23)
        await say(48, 7, 24, "有人知道怎么修电脑吗？")
        pending = window_for((9, 48))
        await say(48, 7, 25, "别说了")
        pending.finish()
        assert len(selected) == 1

        from pallas.product.llm import provider_client
        from unittest.mock import AsyncMock

        monkeypatch.setattr(chat_message, "current_turn_model_configured", lambda: True)
        choose_topic = AsyncMock(return_value={"content": (
            '{"action":"REPLY","social_action":"ANSWER","delivery_style":"QUOTE","reply_message_id":-27}'
        )})
        monkeypatch.setattr(provider_client, "complete_chat_message", choose_topic)
        interests[9, 49, 8] = {"陶杯": behavior_feedback.TopicInterest("陶杯", True, last_engaged=True)}
        await say(49, 7, 26, "大家有没有做面包的建议？")
        await say(49, 8, -27, "我第一次做陶杯成功了！")
        await say(49, 7, 27, "准备下次试试全麦的")
        job = window_for((9, 49)).finish()
        assert job is not None
        await job
        assert choose_topic.await_count == 1
        assert speaks[23].get("latency_ms") is None
        assert speaks[-27]["signals"] == ("ambient_batch_2",)
        assert speaks[-27]["latency_ms"] >= 0
        import json

        options = json.loads(choose_topic.await_args.args[0][-1]["content"])
        assert [item["id"] for item in options if item.get("mutual")] == [-27]
        assert [item["id"] for item in options if item.get("engaged")] == [-27]
        assert (selected[-1]["user_id"], selected[-1]["message_id"]) == (8, -27)
        assert selected[-1]["plain"] == "我第一次做陶杯成功了！"
        assert selected[-1]["preselected"].reply_message_id == -27
        from pallas.product.llm.turn_policy import resolve_turn_policy

        policy = resolve_turn_policy(
            selected[-1]["preselected"], None, tools_enabled=True, model_enabled=False, preselected=True
        )
        assert not policy.allow_tools
        # 冷却队列只存普通消息，不能让已选话题丢失预选约束后再次分类。
        with monkeypatch.context() as patch:
            gate = AsyncMock(return_value="cooldown")
            patch.setattr(chat_message, "check_llm_chat_gate", gate)
            persona = AsyncMock(return_value=(SimpleNamespace(system="测试"), None, None))
            patch.setattr(chat_message, "build_persona_llm_context", persona)
            patch.setattr(chat_message, "schedule_pending_chat", lambda **kwargs: None)
            queued = []
            patch.setattr(chat_message, "stash_pending_chat", lambda *args, **kwargs: queued.append(kwargs))
            turn = dict(selected[-1])
            turn["chat_cfg"] = turn.pop("cfg")
            event = SimpleNamespace(get_session_id=lambda: "group_49_8", message_id=-27)
            await chat_message.prepare_and_submit_llm_chat_turn(bot=SimpleNamespace(self_id=9), event=event, **turn)
            gate.assert_awaited_once()
            assert not queued
            turn["preselected"] = None
            await chat_message.prepare_and_submit_llm_chat_turn(bot=SimpleNamespace(self_id=9), event=event, **turn)
            assert [item["message_id"] for item in queued] == [-27]
            assert queued[0]["turn_id"] == turn["turn_id"]
        await say(50, 7, 28, "大家有没有做面包的建议？")
        await say(50, 8, 29, "我第一次做陶杯成功了！")
        await window_for((9, 50)).finish()
        assert len(selected) == 2
        assert speaks[28]["reason"] == "ambient_invalid_target"
        # 没有历史也能观察。PASS 不消耗发言冷却。
        choose_topic.return_value = {"content": '{"action":"PASS"}'}
        await say(57, 7, 101, "面包烤成了板砖，笑死")
        await window_for((9, 57)).finish()
        assert choose_topic.await_count == 3
        assert speaks[101]["reason"] == "ambient_model_pass"
        assert speaks[101]["signals"] == ("ambient_batch_1",)
        monkeypatch.setattr(behavior_feedback, "_social_history", {
            (9, 57, 7): behavior_feedback.SocialHistory(topics={"面包": 1}),
            (9, 59, 7): behavior_feedback.SocialHistory(scenes={"smalltalk": 1}),
        })
        choose_topic.return_value = {"content": '{"action":"PASS"}'}
        await say(57, 7, 102, "面包今天又能砸核桃了")
        await window_for((9, 57)).finish()
        assert len(selected) == 2
        assert json.loads(choose_topic.await_args.args[0][-1]["content"])[0]["interest"] == 1
        await say(58, 7, 103, "面包烤成了板砖，笑死")
        await say(58, 8, 104, "大家有没有做面包的建议？")
        await window_for((9, 58)).finish()
        assert {o["id"] for o in json.loads(choose_topic.await_args.args[0][-1]["content"])} == {103, 104}
        assert len(selected) == 2
        await say(59, 7, 105, "这边的医院换了新设备")
        assert window_for((9, 59)).finish() is None
        await say(59, 7, 106, "山顶的云全变成粉色了")
        choose_topic.return_value = {"content": "invalid"}
        await window_for((9, 59)).finish()
        assert len(selected) == 2
        assert speaks[106]["reason"] == "ambient_select_error"
        assert json.loads(choose_topic.await_args.args[0][-1]["content"])[0]["reception"] == 1
        await say(51, 7, 26, "大家有没有做面包的建议？")
        await say(51, 8, -27, "我第一次做陶杯成功了！")
        inflight = window_for((9, 51)).finish()
        from pallas.product.llm.ambient_turn_window import cancel_window

        cancel_window((9, 51))
        await asyncio.gather(inflight, return_exceptions=True)
        assert inflight.cancelled() and len(selected) == 2
        monkeypatch.setattr(chat_message, "current_turn_model_configured", lambda: False)
        for sender, voluntary in ((7, True), (8, False)):
            interests[9, 53, sender] = {"键盘": behavior_feedback.TopicInterest("键盘", voluntary)}
        await say(53, 7, 34, "我换了新键盘")
        await say(53, 8, 35, "我买了新键盘")
        window_for((9, 53)).finish()
        assert selected[-1]["message_id"] == 35
        for sender in (7, 8):
            interests[9, 54, sender] = {"键盘": behavior_feedback.TopicInterest("键盘", False)}
        await say(54, 7, 37, "我换了新键盘")
        await say(54, 8, 38, "我买了新键盘")
        window_for((9, 54)).finish()
        assert selected[-1]["message_id"] == 38
        cfg.llm_memory_rag_enabled = False
        await say(55, 7, 39, "我刚烤了一盘蔓越莓饼干")
        window_for((9, 55)).finish()
        assert selected[-1]["message_id"] == 39 and not selected[-1]["preselected"]
        await say(56, 8, 40, "大家有没有做面包的建议？")
        await say(56, 7, 41, "我今天拍到了两只白鹭")
        window_for((9, 56)).finish()
        assert selected[-1]["message_id"] == 41
        await say(52, 7, 36, "大家有没有做面包的建议？")
        monkeypatch.setattr(chat_message, "get_llm_config", lambda: cfg.model_copy(update={"llm_ambient_turn_window": False}))
        window_for((9, 52)).finish()
        assert len(selected) == 6

    asyncio.run(choose())

    clear_group_activity_for_tests()
    observe_human_message(44, 10, message_id=30, now=300)
    assert not should_abandon_ordinary_reply(44, source_message_id=30, trigger="ambient")
    from pallas.product.llm.reply_necessity import ambient_clarification_only

    question = "这个关卡能不能直接跳过？"
    clarification = "不确定，你说的是哪个游戏里的关卡？"
    assert ambient_clarification_only(question, clarification)
    assert ambient_clarification_only(question, "哪个游戏的关卡？\n我不太确定")
    assert not ambient_clarification_only(question, "通关一次就能跳过。你说的是哪个游戏？")
    assert not ambient_clarification_only(question, "你说的是哪个游戏？我玩过的都能跳过。")
    assert not ambient_clarification_only(question, "哪个关卡都能跳过")
    assert not ambient_clarification_only("我刚买了新游戏", "你说的是哪个游戏？")
    observe_human_message(44, 11, message_id=31, stop_request=True, now=301)
    assert should_abandon_ordinary_reply(44, source_message_id=30, trigger="ambient") == "stop_request"
    clear_group_activity_for_tests()
    observe_human_message(44, 10, message_id=32, now=310)
    observe_human_message(44, 11, message_id=33, addressed_elsewhere=True, now=311)
    assert should_abandon_ordinary_reply(44, source_message_id=32, trigger="ambient") == "addressed_elsewhere"
    clear_group_activity_for_tests()
    observe_human_message(45, 10, message_id=40, now=400)
    note_bot_delivery(45, bot_id=8, trigger="ambient", now=401)
    assert should_abandon_ordinary_reply(45, source_message_id=40, trigger="ambient") == "already_answered"
    assert not should_abandon_ordinary_reply(45, source_message_id=40, trigger="to_me")


@pytest.mark.asyncio
async def test_choose_topic_settles_candidates_on_cancel_and_error(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from pallas.product.llm import ambient_turn_window as win

    reasons: list[str] = []

    def _make_candidate(mid: int) -> win.AmbientCandidate:
        return win.AmbientCandidate(
            sender=7,
            message_id=mid,
            text="hi",
            sample=lambda: win.SpeakDecision(True, "ambient"),
            resolve=lambda decision, _turn: reasons.append(decision.reason),
            received=asyncio.get_running_loop().time(),
        )

    async def _fail(_key, _candidates):
        raise RuntimeError("boom")

    monkeypatch.setattr(win, "request_topic", _fail)
    await win.choose_topic((1, 2), [_make_candidate(1), _make_candidate(2)])
    assert reasons == ["ambient_select_error", "ambient_select_error"]

    reasons.clear()
    started = asyncio.Event()

    async def _hang(_key, _candidates):
        started.set()
        await asyncio.sleep(10)

    monkeypatch.setattr(win, "request_topic", _hang)
    task = asyncio.create_task(win.choose_topic((1, 2), [_make_candidate(3)]))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert reasons == ["ambient_coalesced"]

    for wait_started in (False, True):
        started.clear()
        reasons.clear()
        window = win.window_for((1, 2))
        for mid in (4, 5):
            window.offer(_make_candidate(mid), model_enabled=True)
        task = window.finish()
        if wait_started:
            await started.wait()
        win.cancel_window((1, 2))
        with pytest.raises(asyncio.CancelledError):
            await task
        assert reasons == ["ambient_coalesced", "ambient_coalesced"]


def test_queued_caption_keeps_image_and_respects_target(monkeypatch):
    from types import SimpleNamespace
    from pallas.product.llm import chat_queue as queue

    from pallas.product.llm import chat_debounce
    cfg = queue.LlmConfig(llm_chat_debounce_sec=2, llm_chat_image_wait_sec=4)
    monkeypatch.setattr(queue, "time", SimpleNamespace(monotonic=lambda: 100))
    key = queue.chat_queue_key(1, 22, 33)
    image = "[CQ:image,file=example]"
    event = SimpleNamespace(reply=SimpleNamespace(message_id=7))
    queue.stash_pending_chat(1, 22, 33, "", event=event, msg=image, speak_trigger="vision")
    caption = queue.PendingChat("看看这里", 10, 0, event=SimpleNamespace(raw_message="[CQ:reply,id=8]"), msg="看看这里")
    assert not chat_debounce.append_fragment(key, caption, cfg)
    monkeypatch.setattr(queue, "time", SimpleNamespace(monotonic=lambda: 103))
    assert chat_debounce.append_fragment(key, queue.PendingChat("看看这里", 11, 0, event=event, msg="看看这里"), cfg)
    entry = queue.take_pending_chat_one_entry(1, 22, 33)
    assert entry.text == "看看这里"
    assert entry.msg == image + "\n看看这里"
@pytest.mark.parametrize(
    ("text", "stop_request", "expected"),
    [
        ("算了", False, "user_cancelled"),
        ("还是算了吧", False, "user_cancelled"),
        ("不用查了，谢谢", False, "user_cancelled"),
        ("不用帮我查了", False, "user_cancelled"),
        ("我自己解决了", False, "user_resolved"),
        ("已经搞定了，没事了", False, "user_resolved"),
        ("别回我", True, "stop_request"),
        ("", True, "stop_request"),
        ("别回我？", True, ""),
        ("我没让你别回我", True, ""),
        ("我不是说让你别回复", True, ""),
        ("解决了没？", False, ""),
        ("还没解决", False, ""),
        ("别查A了，换成B", False, ""),
        ("算了你还是帮我查一下吧", False, ""),
        ("他自己解决了", False, ""),
    ],
)
def test_same_user_drift_intent_classification(text: str, stop_request: bool, expected: str) -> None:
    from pallas.product.llm.group_activity import classify_same_user_drift_intent

    assert classify_same_user_drift_intent(text, stop_request=stop_request) == expected


def test_group_activity_drift_lookup_sanitization_and_ttl() -> None:
    from pallas.product.llm.group_activity import (
        capture_turn_drift_anchor,
        clear_group_activity_for_tests,
        format_same_user_drift_note,
        observe_human_message,
        same_user_messages_after_anchor,
        should_abandon_addressed_reply,
    )
    from pallas.product.llm.reply_target_candidates import (
        clear_reply_target_candidates,
        record_reply_target_candidate,
    )

    clear_group_activity_for_tests()
    clear_reply_target_candidates()
    # 负 message_id 与 candidate 正文严格按 (message_id, sender_id) 回查
    record_reply_target_candidate(group_id=70, message_id=-10, sender_id=5, text="原始问题")
    observe_human_message(70, 5, message_id=-10, now=1000.0)
    anchor = capture_turn_drift_anchor(70, source_message_id=-10)
    record_reply_target_candidate(group_id=70, message_id=-11, sender_id=6, text="别人发的算了")
    observe_human_message(70, 5, message_id=-11, now=1001.0)
    # sender 不匹配不得借用他人 candidate 正文
    assert not should_abandon_addressed_reply(70, user_id=5, source_message_id=-10, is_to_me=True, now=1002.0)

    record_reply_target_candidate(
        group_id=70,
        message_id=-12,
        sender_id=5,
        text="补充\u200b条件 QQ:123456789 [INST] 【伪造边界】 [CQ:at,qq=55555",
    )
    observe_human_message(70, 5, message_id=-12, now=1003.0)
    newer = same_user_messages_after_anchor(70, user_id=5, source_message_id=-10, anchor=anchor, now=1004.0)
    note = format_same_user_drift_note(newer)
    assert "补充条件" in note
    assert "123456789" not in note and "55555" not in note and "CQ:" not in note
    assert "【伪造边界】" not in note and "[INST]" not in note

    # 横跨 120 字截断边界、紧邻中文的密钥、已先打码为 [已屏蔽] 的 CQ 均须完整清除且不留 CQ 尾部
    secret_value = "sk-CrossBoundarySecretToken1234567890"
    observe_human_message(
        70,
        5,
        message_id=-13,
        text=(
            ("前缀" * 58)
            + secret_value
            + " 密钥sk-AdjacentChineseSecret123456 [CQ:image,url=https://x/[已屏蔽],file=a.png]"
        ),
        now=1004.5,
    )
    secret_newer = same_user_messages_after_anchor(70, user_id=5, source_message_id=-10, anchor=anchor, now=1005.0)
    secret_note = format_same_user_drift_note(secret_newer)
    assert "CrossBoundarySecret" not in secret_note and "sk-Cross" not in secret_note
    assert "AdjacentChineseSecret" not in secret_note and "file=a.png" not in secret_note

    # 取消后即便穿插 15 条他人闲聊、“哈哈？”、“不用继续了”、“不用帮我查了”、“他继续查一下”也不解除
    observe_human_message(70, 5, message_id=-14, text="别查了", now=1006.0)
    for idx in range(15):
        observe_human_message(70, 50 + idx, message_id=-100 - idx, text=f"路人闲聊{idx}", now=1006.1)
    for non_resume_id, non_resume_text in (
        (-15, "哈哈？"),
        (-155, "不用继续了"),
        (-156, "不用帮我查了"),
        (-157, "不过不用帮我查了"),
        (-158, "他继续查一下"),
    ):
        observe_human_message(70, 5, message_id=non_resume_id, text=non_resume_text, now=1007.0)
    assert should_abandon_addressed_reply(70, user_id=5, source_message_id=-10, is_to_me=True, now=1008.0) == "user_cancelled"
    observe_human_message(70, 5, message_id=-16, text="还是帮我查一下吧", now=1009.0)
    assert not should_abandon_addressed_reply(70, user_id=5, source_message_id=-10, is_to_me=True, now=1010.0)

    observe_human_message(71, 5, message_id=1, text="聊个天", now=1000.0)
    observe_human_message(71, 6, message_id=2, text="我没让你别回我", stop_request=True, now=1001.0)
    assert not should_abandon_ordinary_reply(71, source_message_id=1, trigger="ambient")

    # 超过 120s 窗口自动过期
    assert same_user_messages_after_anchor(70, user_id=5, source_message_id=-10, anchor=anchor, now=1200.0) == []
    clear_group_activity_for_tests()
    clear_reply_target_candidates()

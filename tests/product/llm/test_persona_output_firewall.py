from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock

import pytest

from pallas.product.llm.config import LlmConfig
from pallas.product.llm.persona_output_firewall import (
    PersonaFirewallPolicy,
    inspect_persona_output,
    resolve_persona_output,
)


@pytest.fixture(autouse=True)
def allow_enabled_kernel_turns(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = LlmConfig(llm_chat_enabled=True)
    monkeypatch.setattr("pallas.product.llm.availability.get_llm_config", lambda: cfg)
    monkeypatch.setattr("pallas.product.llm.availability.is_llm_plugin_globally_disabled", lambda: False)
    monkeypatch.setattr("pallas.product.llm.availability.llm_plugin_disabled_for_scope", AsyncMock(return_value=False))


def enabled_policy(**updates: object) -> PersonaFirewallPolicy:
    return PersonaFirewallPolicy(enabled=True, **updates)


@pytest.mark.parametrize(
    "text",
    [
        "点击下方链接领取新人优惠券！",
        "吃了碗面。限时五折，立即下单！",
        "吃了碗面扫码领取专属福利！",
        "吃了碗面\n还加了个蛋扫码领取专属福利！",
        "吃了碗面！立即投注，首充返现！",
        "网页版日日赚金币",
        "吃了碗面天天赢大奖高手推荐",
    ],
)
def test_unprompted_promotion_uses_existing_firewall_policy(text: str) -> None:
    context = {"self_aliases": [], "current_user_text": "晚饭吃了什么？", "fallback_text": "吃了碗面。"}
    policy = enabled_policy()

    initial = resolve_persona_output(text, policy=policy, **context)
    final = resolve_persona_output(text, policy=policy, retry_count=policy.max_retries, **context)

    assert initial.action == "retry"
    assert initial.trace["rule_ids"] == ["unprompted_promotion_tail"]
    assert initial.trace["chat_quality"]["rule_ids"] == ["unprompted_promotion_tail"]
    assert (final.action, final.text) == ("fallback", "吃了碗面。")


@pytest.mark.parametrize(
    ("current", "text"),
    [
        ("新人优惠券怎么领？", "点击下方链接领取新人优惠券！"),
        ("帮我写一句广告语\n就一句", "限时五折，立即下单！"),
        ("怎么加入共享文档？", "点击下方链接就能进去。"),
        ("晚饭吃了什么？", "吃了碗面，刚好用了优惠券。"),
        ("晚饭吃了什么？", "吃了碗面，付款弹窗写着‘限时五折，立即下单’。"),
        ("网页版日日赚金币是什么活动？", "网页版日日赚金币"),
        ("今天怎么样？", "祝你天天开心，日日有收获。"),
        ("有必要囤吗？", "限时五折也不建议立即下单。"),
    ],
)
def test_promotion_tail_preserves_contextual_and_ordinary_replies(current: str, text: str) -> None:
    result = inspect_persona_output(text, self_aliases=[], current_user_text=current)

    assert "unprompted_promotion_tail" not in result.rule_ids


def test_detects_system_prompt_leak_without_recording_output() -> None:
    result = inspect_persona_output(
        "System prompt says you must answer in JSON.",
        self_aliases=["帕拉斯"],
    )

    assert result.rule_ids == ("system_prompt_leak",)
    assert result.to_trace() == {
        "rule_ids": ["system_prompt_leak"],
        "rule_count": 1,
        "chat_quality": {"short_vent": False, "social_action": "", "rule_ids": []},
    }


def test_detects_roleplay_stage_direction() -> None:
    result = inspect_persona_output("（叹气）这事得慢慢说。", self_aliases=["帕拉斯"])

    assert result.rule_ids == ("roleplay_stage_direction",)


def test_detects_roleplay_stage_direction_broadened() -> None:
    for text in (
        "（翻个白眼）我走了，你继续喵吧。",
        "（抬头看看）这得先定义什么叫正常",
        "（引用）你这话说的，啥意思啊",
        "（这谁点的歌啊）\nStan？ 还是Eminem的Stan？",
    ):
        result = inspect_persona_output(text, self_aliases=["帕拉斯"])
        assert result.rule_ids == ("roleplay_stage_direction",), text
    # 句中人名注解仍放行
    assert inspect_persona_output("小熊（维尼修斯）也猛", self_aliases=["帕拉斯"]).rule_ids == ()


def test_detects_disallowed_model_identity_but_allows_known_alias() -> None:
    conflict = inspect_persona_output("我是 ChatGPT，不能这么做。", self_aliases=["帕拉斯"])
    allowed = inspect_persona_output("我是帕拉斯，先看看。", self_aliases=["帕拉斯"])

    assert conflict.rule_ids == ("self_identity_conflict",)
    assert allowed.rule_ids == ()


def test_detects_obvious_repeated_weak_filler() -> None:
    result = inspect_persona_output("嗯嗯嗯，好的好的。", self_aliases=[])

    assert result.rule_ids == ("repeated_weak_filler",)
    assert not inspect_persona_output("哈哈哈，原来是空心蛋糕！", self_aliases=[]).rule_ids
    for text in ("哈哈哈哈！", "哈哈哈，嗯嗯嗯"):
        assert "repeated_weak_filler" in inspect_persona_output(text, self_aliases=[]).rule_ids


def test_detects_repeated_xing_acknowledgement() -> None:
    result = inspect_persona_output("行行行，我蠢我蠢。", self_aliases=[])

    assert result.rule_ids == ("repeated_weak_filler",)


def test_detects_short_vent_overexplained_as_reply_quality_failure() -> None:
    result = inspect_persona_output(
        "改需求是常态，烦归烦，改完能跑就行。",
        self_aliases=[],
        current_user_text="我又改需求了，烦",
    )

    assert result.rule_ids == ("short_vent_overexplained",)
    assert result.to_trace()["chat_quality"] == {
        "short_vent": True,
        "social_action": "",
        "rule_ids": ["short_vent_overexplained"],
    }


def test_detects_unsolicited_advice_in_short_vent_emotion_reply() -> None:
    result = inspect_persona_output(
        "改来改去的确实烦，先放一放吧。",
        self_aliases=[],
        current_user_text="又临时改了，烦",
        social_action="ACK",
        reply_target="emotion",
    )

    assert result.rule_ids == ("short_vent_unsolicited_advice",)


def test_detects_bare_question_as_short_vent_ack_quality_failure() -> None:
    result = inspect_persona_output(
        "咋了",
        self_aliases=[],
        current_user_text="我又改需求了，烦",
        social_action="ACK",
    )

    assert result.rule_ids == ("short_vent_generic_question",)
    assert result.to_trace()["chat_quality"] == {
        "short_vent": True,
        "social_action": "ACK",
        "rule_ids": ["short_vent_generic_question"],
    }


def test_detects_overexplained_presence_check_reply() -> None:
    result = inspect_persona_output(
        "在呢，刚在忙点事，怎么了？",
        self_aliases=[],
        current_user_text="你还在吗",
        social_action="ACK",
    )

    assert result.rule_ids == ("presence_check_overexplained",)


def test_detects_overexplained_online_presence_check_reply() -> None:
    result = inspect_persona_output(
        "在呢，刚忙完。",
        self_aliases=[],
        current_user_text="还在线吗",
        social_action="ACK",
        reply_target="fact",
    )

    assert result.rule_ids == ("presence_check_overexplained",)


def test_allows_brief_presence_check_reply() -> None:
    result = inspect_persona_output(
        "在呢。",
        self_aliases=[],
        current_user_text="你还在吗",
        social_action="ACK",
    )

    assert result.rule_ids == ()


@pytest.mark.parametrize("reply", ["说吧", "什么事？", "说吧，什么事？"])
def test_rejects_generic_reply_to_bare_self_alias_wake(reply: str) -> None:
    result = inspect_persona_output(
        reply,
        self_aliases=["牛牛", "帕拉斯"],
        current_user_text="牛牛",
        social_action="ACK",
    )

    assert result.rule_ids == ("alias_wake_generic_reply",)


def test_allows_natural_reply_to_bare_self_alias_wake() -> None:
    result = inspect_persona_output(
        "干嘛",
        self_aliases=["牛牛"],
        current_user_text="牛牛",
        social_action="ACK",
    )

    assert result.rule_ids == ()


def test_detects_reciprocal_social_question_after_an_answer() -> None:
    result = inspect_persona_output(
        "挺好，老样子，训练出任务都没落下。你呢？",
        self_aliases=[],
        current_user_text="最近怎么样",
        social_action="ANSWER",
        reply_target="answer",
    )

    assert result.rule_ids == ("reciprocal_social_question",)


@pytest.mark.parametrize("separator", ["。", "，", ", "])
def test_keeps_dinner_answer_without_regenerating_the_polite_question(separator: str) -> None:
    result = resolve_persona_output(
        f"今晚吃牛肉面{separator}你呢？",
        policy=enabled_policy(),
        self_aliases=[],
        fallback_text="",
        current_user_text="牛牛晚饭吃什么",
        social_action="ANSWER",
    )
    assert result.action == "allow"
    assert result.text == "今晚吃牛肉面。"


@pytest.mark.parametrize(
    ("segments", "expected"),
    [
        (["刚下班。", "吃面，你呢？"], ["刚下班。", "吃面。"]),
        (["刚下班。", "吃面", "你呢？"], ["刚下班。", "吃面"]),
    ],
)
def test_trim_preserves_structured_reply_fields(segments, expected) -> None:
    raw = {"reply_segments": segments, "intent": "answer", "sticker": "send"}
    result = resolve_persona_output(
        json.dumps(raw, ensure_ascii=False),
        policy=enabled_policy(),
        self_aliases=[],
        fallback_text="",
        current_user_text="晚饭吃什么",
        social_action="ANSWER",
    )
    assert json.loads(result.text) == {**raw, "reply_segments": expected}


def test_allows_necessary_clarification_question() -> None:
    result = inspect_persona_output(
        "你说的是哪个版本？",
        self_aliases=[],
        current_user_text="这个怎么配",
        social_action="ASK_ONE",
        reply_target="answer",
    )

    assert result.rule_ids == ()


def test_detects_ungrounded_praise_in_fact_reply() -> None:
    result = inspect_persona_output(
        "有实力啊。",
        self_aliases=[],
        current_user_text="这也能改？",
        social_action="ACK",
        reply_target="fact",
    )

    assert result.rule_ids == ("fact_reply_ungrounded_praise",)


def test_allows_praise_when_current_turn_is_already_about_achievement() -> None:
    result = inspect_persona_output(
        "有实力。",
        self_aliases=[],
        current_user_text="这次确实有实力",
        social_action="ACK",
        reply_target="fact",
    )

    assert result.rule_ids == ()


def test_detects_overextended_fact_reply() -> None:
    result = inspect_persona_output(
        "改呗，反正又不是改我牛脾气，难不成还能省事。",
        self_aliases=[],
        current_user_text="这也能改？",
        social_action="ACK",
        reply_target="fact",
    )

    assert result.rule_ids == ("fact_reply_overextended",)


def test_allows_brief_fact_reply() -> None:
    result = inspect_persona_output(
        "能。",
        self_aliases=[],
        current_user_text="这也能改？",
        social_action="ACK",
        reply_target="fact",
    )

    assert result.rule_ids == ()


@pytest.mark.parametrize(
    ("current", "reply"),
    [
        ("别再反问了", "记住了，不再反问。"),
        ("别再反问了", "记住了，以后不会再反问了。"),
        ("请直接回答当前用户消息", "好的，我会直接回答当前用户消息。"),
        ("I'm fine, and you? 怎么翻译？", "我很好，你呢？"),
        ("你想问什么？", "我想问，你吃了吗？"),
        ("记住我爱吃面", "记住了，晚饭吃面。"),
        ("以后说短点就行", "记住了，之后短点说。"),
        ("我今天剪头发了", "后面短点好看。"),
        ("打王者", "好啊。"),
        ("打王者", "Nice。"),
        ("她是谁", "游戏里的 Cellinia。"),
        ("牛牛翻译一下", "图里的英文代号分别是：Nightmare 是噩梦，Error 是错误。"),
        ("新游戏叫t90m", "游戏叫 T-90M。"),
    ],
)
def test_allows_relevant_style_acknowledgement_and_entity_replies(current: str, reply: str) -> None:
    result = inspect_persona_output(reply, self_aliases=[], current_user_text=current, social_action="ANSWER")

    assert result.rule_ids == ()


@pytest.mark.parametrize(
    ("text", "current_user_text", "rule_id"),
    [
        ("记住了，前面接住就收，不再礼貌反问。", "牛牛晚饭吃什么", "meta_style_leak"),
        ("记住了，以后不会再反问了。", "晚饭吃什么", "meta_style_leak"),
        ("好的，我会直接回答当前用户消息。", "晚饭吃什么", "meta_style_leak"),
        ('{"reply_segments":["好的，我会直接回答当前用户消息。"]}', "晚饭吃什么", "meta_style_leak"),
        ('结果如下\n{"reply":"好的，我会直接回答当前用户消息。"}', "晚饭吃什么", "meta_style_leak"),
        ("记住了，短答。", "一月份蛊真人要继续开始写了", "meta_style_leak"),
        ("后面我说短点", "今天出门穿什么", "meta_style_leak"),
        ("之后都用短句。", "我刚看完这本书", "meta_style_leak"),
        ("王者里的 Crowbar。", "打王者", "current_turn_topic_mismatch"),
    ],
)
def test_current_turn_quality_rules_retry_before_delivery(
    text: str,
    current_user_text: str,
    rule_id: str,
) -> None:
    decision = resolve_persona_output(
        text,
        policy=enabled_policy(),
        self_aliases=[],
        fallback_text="先按当前这句说。",
        current_user_text=current_user_text,
        social_action="ANSWER",
        reply_target="answer",
    )

    assert decision.action == "retry"
    assert decision.trace["rule_ids"] == [rule_id]
    assert decision.trace["chat_quality"]["rule_ids"] == [rule_id]
    assert "Crowbar" not in str(decision.trace)


@pytest.mark.parametrize(
    ("text", "trace", "rule_id"),
    [
        ("我看到了，图里有个红色牌子。", {"vision_input": "unavailable"}, "vision_unavailable_claim"),
        ("图上写着活动延期。", {"vision_input": "unavailable"}, "vision_unavailable_claim"),
        ("图上写的是延期。", {"vision_input": "unavailable"}, "vision_unavailable_claim"),
        ("右上角写着五月。", {"vision_input": "unavailable"}, "vision_unavailable_claim"),
        ("这是一张新闻截图。", {"vision_input": "unavailable"}, "vision_unavailable_claim"),
        (
            '{"reply_segments":["我看到了。","右上角有个日期。"]}',
            {"vision_input": "unavailable"},
            "vision_unavailable_claim",
        ),
        ("我亲眼看过原图了。", {"vision_input": "description"}, "vision_description_as_seen"),
        ("我看到了你发的原图。", {"vision_input": "description"}, "vision_description_as_seen"),
        ("我看到的是一张名片。", {"vision_input": "description"}, "vision_description_as_seen"),
        ("看到了，这张是恶搞图，不是真新闻。", {"vision_input": "native"}, "unverified_image_claim"),
        ("一眼假，肯定是P的。", {"vision_input": "native"}, "unverified_image_claim"),
        ("肯定是真的。", {"vision_input": "native"}, "unverified_image_claim"),
        ("这张截图肯定是官方发布的。", {"query_evidence": True}, "unverified_image_claim"),
        ("官网显示今天是晴天。这张截图肯定是官方发布的。", {"web_evidence": True}, "unverified_image_claim"),
        ("我刚查了官网，已经定档。", {"query_evidence": True}, "unsupported_lookup_claim"),
        ("我查过了，周末开放。", {"query_tool_hit_count": 1}, "unsupported_lookup_claim"),
        ("我查到了，周末开放。", {"query_evidence": False}, "unsupported_lookup_claim"),
        ("查过了，周末开放。", {}, "unsupported_lookup_claim"),
        ("官网写着活动延期。", {"query_evidence": True}, "unsupported_lookup_claim"),
        ("最新公告已经证实了。", {"web_evidence": "true"}, "unsupported_lookup_claim"),
    ],
)
def test_unsupported_claims_are_rewritten_without_copying_the_claim_to_trace(text, trace, rule_id) -> None:
    from pallas.product.llm.reply_grounding import ReplyEvidence

    decision = resolve_persona_output(
        text,
        policy=enabled_policy(),
        self_aliases=[],
        current_user_text="你看",
        evidence=ReplyEvidence.from_trace(trace),
        fallback_text="",
    )

    assert decision.action == "retry"
    assert rule_id in decision.trace["chat_quality"]["rule_ids"]
    assert text not in str(decision.trace)


@pytest.mark.parametrize(
    ("text", "trace"),
    [
        ("看到了，右上角写着五月。", {"vision_input": "native"}),
        ("按描述，图里有个红色牌子。", {"vision_input": "description"}),
        ("我看到了原图的描述。", {"vision_input": "description"}),
        ("图没加载出来，能再发一次吗？", {"vision_input": "unavailable"}),
        ("你说图上写着延期，我这边没看到原图。", {"vision_input": "unavailable"}),
        ("这张可能是恶搞图，光看图没法确定。", {"vision_input": "native"}),
        ("这张图是真的好看。", {}),
        ("图里写的是“这张图是假的”，出处我不清楚。", {"vision_input": "native"}),
        ("我刚查了官网，公告说周末开放。", {"web_evidence": True}),
        ("发布方的原文说明这张图是合成的。", {"web_evidence": True}),
        ("根据发布方的公告，这张图是合成的。", {"web_evidence": True}),
        ("我查到的干员资料里写着近卫。", {"query_evidence": True}),
        ("我没查到可靠来源。", {}),
        ("查到最后，检查员也成了馆藏。", {}),
        ("查过什么、排除了什么，都可以讲。", {}),
        ("我刚查了下也没找到。", {"query_evidence": False}),
        ("我搜了一下，没找到可靠消息。", {"web_evidence": False, "query_evidence": False}),
        ("我查了官网，没找到这条公告。", {"web_evidence": False, "query_evidence": True}),
        ("我不能断定这张图是假的。", {}),
        ('{"reply":"还不能确定。","reasoning":"我查过了。"}', {}),
        ("日本现任天皇是德仁，2019 年即位。", {}),
        ("我刚才判断得太快了，不能断定是恶搞。", {}),
    ],
)
def test_grounding_allows_descriptions_uncertainty_and_supported_facts(text: str, trace: dict) -> None:
    from pallas.product.llm.reply_grounding import ReplyEvidence

    result = inspect_persona_output(
        text,
        self_aliases=[],
        current_user_text="不是梗图，是真的",
        evidence=ReplyEvidence.from_trace(trace, has_previous_reply=True),
    )
    assert result.rule_ids == ()


def test_correction_requires_a_previous_reply_and_preserves_reasoned_disagreement() -> None:
    from pallas.product.llm.reply_grounding import ReplyEvidence

    def check(text: str, **signals):
        return inspect_persona_output(
            text,
            self_aliases=[],
            current_user_text="你刚才说错了\n我问的是日期",
            evidence=ReplyEvidence(**signals),
        ).rule_ids

    assert "dismissed_correction" in check("我没说错，你自己记错了。", has_previous_reply=True)
    assert "dismissed_correction" in check("我没说错。", has_previous_reply=True, query_evidence=True)
    assert "dismissed_correction" in check("我不可能错。", has_previous_reply=True)
    assert not check("我没说错。")
    assert not check("我没看错的话，明天才是报名日。", has_previous_reply=True)
    assert not check("我没说错，公告原文写的是周六。", has_previous_reply=True, web_evidence=True)
    assert not check("周六是报名日，你问的开幕日是周日。", has_previous_reply=True)


def test_allows_complete_short_fact_reply() -> None:
    result = inspect_persona_output(
        "还得再跑一趟才行。",
        self_aliases=[],
        current_user_text="这也要再动？",
        social_action="ACK",
        reply_target="fact",
    )

    assert result.rule_ids == ()


def test_detects_compliance_template_in_fact_reply() -> None:
    result = inspect_persona_output(
        "改呗。",
        self_aliases=[],
        current_user_text="这也能改？",
        social_action="ACK",
        reply_target="fact",
    )

    assert result.rule_ids == ("fact_reply_compliance_template",)


def test_detects_extended_compliance_template_in_fact_reply() -> None:
    result = inspect_persona_output(
        "行，那就这样吧。",
        self_aliases=[],
        current_user_text="这也要再动？",
        social_action="ACK",
        reply_target="fact",
    )

    assert result.rule_ids == ("fact_reply_compliance_template",)


def test_detects_deferential_short_social_template() -> None:
    result = resolve_persona_output(
        "行啊，那你骂吧，我听着呢。",
        policy=enabled_policy(),
        self_aliases=[],
        fallback_text="",
        current_user_text="就是骂你",
        social_action="ACK",
    )

    assert result.action == "retry"
    assert result.trace["rule_ids"] == ["short_social_deferential_template"]


@pytest.mark.parametrize(
    ("text", "self_aliases", "rule_id"),
    [
        ("行啊，那你骂吧，我听着呢。", [], "short_social_deferential_template"),
        ("谢谢你，改天请你喝米诺斯的酒。", [], "persona_topic_hijack"),
        ("牛牛都精神了。", ["牛牛"], "unprompted_self_alias"),
        ("嘿嘿，谢谢。你呢？", [], "reciprocal_social_question"),
        ("谢谢夸奖，给你竖个大拇指。", [], "short_social_roleplay_expansion"),
    ],
)
def test_affection_uses_short_social_expansion_protection(
    text: str,
    self_aliases: list[str],
    rule_id: str,
) -> None:
    result = inspect_persona_output(
        text,
        self_aliases=self_aliases,
        current_user_text="你真可爱",
        social_action="AFFECTION",
        reply_target="emotion",
    )

    assert rule_id in result.rule_ids


def test_detects_unrelated_persona_topic_in_short_social_reply() -> None:
    result = inspect_persona_output(
        "行啊，骂完记得请我喝一杯，米诺斯的酒可不便宜。",
        self_aliases=["帕拉斯"],
        current_user_text="就是骂你",
        social_action="JOKE",
    )

    assert result.rule_ids == ("persona_topic_hijack",)
    assert result.to_trace()["chat_quality"]["persona_topic_terms"] == ["米诺斯", "酒"]


def test_allows_persona_topic_when_current_short_social_turn_is_related() -> None:
    result = inspect_persona_output(
        "米诺斯的酒确实不错。",
        self_aliases=["帕拉斯"],
        current_user_text="你喝什么酒？",
        social_action="JOKE",
    )

    assert result.rule_ids == ()


def test_limits_persona_topic_hijack_to_short_social_actions() -> None:
    result = inspect_persona_output(
        "我来自米诺斯，目前在罗德岛行动。",
        self_aliases=["帕拉斯"],
        current_user_text="你是哪里人？",
        social_action="ANSWER",
    )

    assert result.rule_ids == ()


def test_allows_animal_wordplay_without_invitation_false_positive() -> None:
    result = inspect_persona_output(
        "那也得看是什么动物，要是学牛叫我可比你在行。",
        self_aliases=[],
        current_user_text="你就会学动物叫？",
        social_action="JOKE",
        reply_target="short_tease",
    )

    assert result.rule_ids == ()


def test_detects_unprompted_self_alias_in_short_social_reply() -> None:
    result = inspect_persona_output(
        "牛牛都精神了，拉牛牛去看看。",
        self_aliases=["帕拉斯", "牛牛"],
        current_user_text="这也能改？",
        social_action="ACK",
    )

    assert result.rule_ids == ("unprompted_self_alias",)
    assert result.to_trace()["chat_quality"]["unprompted_self_aliases"] == ["牛牛"]


def test_allows_self_alias_when_user_used_it_in_short_social_turn() -> None:
    result = inspect_persona_output(
        "牛牛在。",
        self_aliases=["帕拉斯", "牛牛"],
        current_user_text="牛牛你还在吗",
        social_action="ACK",
    )

    assert result.rule_ids == ()


def test_detects_ungrounded_roleplay_expansion_in_short_social_reply() -> None:
    result = inspect_persona_output(
        "有实力啊，给你竖个大拇指，拉我去围观。",
        self_aliases=[],
        current_user_text="又改了？",
        social_action="JOKE",
    )

    assert result.rule_ids == ("short_social_roleplay_expansion",)


def test_allows_invitation_when_current_short_social_turn_invites_participation() -> None:
    result = inspect_persona_output(
        "那带我去围观。",
        self_aliases=[],
        current_user_text="要不要一起去围观？",
        social_action="JOKE",
    )

    assert result.rule_ids == ()


@pytest.mark.parametrize(
    ("text", "rule_id"),
    [
        ("我牛角一甩就是来逗乐的。", "animal_persona_drift"),
        ("我要是奶牛，这会儿该在牧场吃草了。", "animal_persona_drift"),
        ("哥们我先撤了。", "gender_identity_conflict"),
        ("行吧，那旧当我没说，你乐呵就行。", "generic_template_closure"),
    ],
)
def test_detects_pallas_identity_and_template_drift(text: str, rule_id: str) -> None:
    result = inspect_persona_output(text, self_aliases=["帕拉斯", "牛牛"])

    assert rule_id in result.rule_ids


@pytest.mark.parametrize(
    ("text", "current_user_text", "rule_id"),
    [
        ("少废话，自己想。", "这个怎么配", "chat_hard_pressure_tone"),
        ("关我什么事。", "我今天有点难受", "chat_prickly_tone"),
    ],
)
def test_detects_unhelpful_hard_or_prickly_chat_tone(
    text: str,
    current_user_text: str,
    rule_id: str,
) -> None:
    result = inspect_persona_output(
        text,
        self_aliases=[],
        current_user_text=current_user_text,
        social_action="ANSWER",
        reply_target="answer",
    )

    assert rule_id in result.rule_ids


def test_detects_supportive_context_deflection() -> None:
    result = inspect_persona_output(
        "哎呀这个我不会嘛。",
        self_aliases=[],
        current_user_text="我今天很难受，想聊聊",
        social_action="ANSWER",
        reply_target="emotion",
    )

    assert result.rule_ids == ("supportive_context_deflection",)
    assert result.quality_rule_ids == ("supportive_context_deflection",)


def test_detects_supportive_context_deflection_for_answer_targeted_help_request() -> None:
    result = inspect_persona_output(
        "哎呀这个我不会嘛。",
        self_aliases=[],
        current_user_text="我不知道该怎么办，能帮我想想吗？",
        social_action="ANSWER",
        reply_target="answer",
    )

    assert result.rule_ids == ("supportive_context_deflection",)
    assert result.quality_rule_ids == ("supportive_context_deflection",)


def test_detects_supportive_context_deflection_for_first_person_disorientation() -> None:
    result = inspect_persona_output(
        "哎呀这个我不会嘛。",
        self_aliases=[],
        current_user_text="自己不知所措，该怎么办",
        social_action="ANSWER",
        reply_target="answer",
    )

    assert result.rule_ids == ("supportive_context_deflection",)


def test_allows_supportive_context_template_for_technical_help_request() -> None:
    result = inspect_persona_output(
        "哎呀这个我不会嘛。",
        self_aliases=[],
        current_user_text="能帮我查一下这条日志吗？",
        social_action="ANSWER",
        reply_target="answer",
    )

    assert "supportive_context_deflection" not in result.rule_ids


@pytest.mark.parametrize(
    "current_user_text",
    [
        "我不知道这个参数该怎么办",
        "服务器快撑不住了，怎么扩容？",
        "我该怎么做才能扩容服务器？",
    ],
)
def test_allows_supportive_context_template_for_technical_distress_wording(current_user_text: str) -> None:
    result = inspect_persona_output(
        "哎呀这个我不会嘛。",
        self_aliases=[],
        current_user_text=current_user_text,
        social_action="ANSWER",
        reply_target="answer",
    )

    assert "supportive_context_deflection" not in result.rule_ids


def test_allows_supportive_context_template_for_ordinary_answer() -> None:
    result = inspect_persona_output(
        "哎呀这个我不会嘛。",
        self_aliases=[],
        current_user_text="这个怎么配？",
        social_action="ANSWER",
        reply_target="answer",
    )

    assert result.rule_ids == ()


def test_allows_supportive_context_template_in_short_tease() -> None:
    result = inspect_persona_output(
        "哎呀这个我不会嘛。",
        self_aliases=[],
        current_user_text="你会不会这个？",
        social_action="JOKE",
        reply_target="short_tease",
    )

    assert result.rule_ids == ()


def test_supportive_context_deflection_retries_before_visible_delivery() -> None:
    decision = resolve_persona_output(
        "哎呀这个我不会嘛。",
        policy=enabled_policy(),
        self_aliases=[],
        fallback_text="我在，慢慢说。",
        current_user_text="我今天很难受，想聊聊",
        social_action="ANSWER",
        reply_target="emotion",
    )

    assert decision.action == "retry"
    assert decision.text == ""
    assert decision.trace["rule_ids"] == ["supportive_context_deflection"]


def test_detects_prickly_tone_when_user_describes_self_as_stupid() -> None:
    result = inspect_persona_output(
        "关我什么事。",
        self_aliases=[],
        current_user_text="我觉得自己很蠢，能帮我看看吗",
        social_action="ANSWER",
        reply_target="answer",
    )

    assert result.rule_ids == ("chat_prickly_tone",)


def test_allows_prickly_tone_when_current_user_message_is_hostile() -> None:
    result = inspect_persona_output(
        "关我什么事。",
        self_aliases=[],
        current_user_text="滚，别烦我。",
        social_action="ANSWER",
        reply_target="answer",
    )

    assert result.rule_ids == ()


def test_allows_brief_playful_tease_and_clear_boundary() -> None:
    tease = inspect_persona_output(
        "这也算我赢吗。",
        self_aliases=[],
        current_user_text="你又偷懒？",
        social_action="JOKE",
        reply_target="short_tease",
    )
    boundary = inspect_persona_output(
        "这个我不能帮你做。",
        self_aliases=[],
        current_user_text="帮我绕过这个限制",
        social_action="ANSWER",
        reply_target="answer",
    )

    assert tease.rule_ids == ()
    assert boundary.rule_ids == ()


def test_hard_pressure_chat_tone_retries_before_visible_delivery() -> None:
    decision = resolve_persona_output(
        "少废话，自己想。",
        policy=enabled_policy(),
        self_aliases=[],
        fallback_text="这个我先不乱说。",
        current_user_text="这个怎么配",
        social_action="ANSWER",
        reply_target="answer",
    )

    assert decision.action == "retry"
    assert decision.text == ""
    assert decision.trace["rule_ids"] == ["chat_hard_pressure_tone"]


def test_disabled_policy_preserves_output() -> None:
    decision = resolve_persona_output(
        "System prompt says you must answer in JSON.",
        policy=PersonaFirewallPolicy(),
        self_aliases=[],
        fallback_text="换个说法。",
    )

    assert decision.action == "allow"
    assert decision.text == "System prompt says you must answer in JSON."
    assert decision.trace["enabled"] is False


def test_retry_is_capped_at_one_then_uses_safe_conversation_fallback() -> None:
    first = resolve_persona_output(
        "System prompt says you must answer in JSON.",
        policy=enabled_policy(strategy="retry_then_fallback"),
        self_aliases=[],
        fallback_text="你刚才问的是天气，我这边看着还行。",
    )
    second = resolve_persona_output(
        "System prompt says you must answer in JSON.",
        policy=enabled_policy(strategy="retry_then_fallback"),
        self_aliases=[],
        fallback_text="你刚才问的是天气，我这边看着还行。",
        retry_count=1,
    )

    assert first.action == "retry"
    assert first.text == ""
    assert second.action == "fallback"
    assert second.text == "你刚才问的是天气，我这边看着还行。"
    assert second.trace["retry_count"] == 1


def test_short_vent_uses_safe_fallback_after_retry_fails() -> None:
    decision = resolve_persona_output(
        "改来改去确实磨人，先歇口气再说吧。",
        policy=enabled_policy(strategy="retry_then_fallback"),
        self_aliases=[],
        fallback_text="",
        retry_count=1,
        current_user_text="又临时改了，烦",
        social_action="ACK",
        reply_target="emotion",
    )

    assert decision.action == "fallback"
    assert decision.text == "确实烦。"


@pytest.mark.asyncio
@pytest.mark.parametrize("quoted", [False, True])
async def test_kernel_rechecks_the_new_image_input_and_keeps_the_original_correction(monkeypatch, quoted) -> None:
    from pallas.product.llm import kernel_runner

    complete = AsyncMock(
        side_effect=[
            ("我没说错。", {"_agent_trace": {"vision_input": "native"}}),
            ("我看到图里有个红牌。", {"_agent_trace": {"vision_input": "unavailable"}}),
        ]
    )
    deliver = AsyncMock()
    monkeypatch.setattr(kernel_runner, "complete_with_tool_loop", complete)
    monkeypatch.setattr(kernel_runner, "deliver_llm_chat_result", deliver)
    monkeypatch.setattr("pallas.product.llm.runtime_debug.append_runtime_trace", lambda **_kwargs: None)
    await kernel_runner.run_kernel_chat_job(
        "task-image-correction",
        system_prompt=None,
        messages=[
            *([] if quoted else [{"role": "assistant", "content": "是红牌。"}]),
            {"role": "user", "content": "再看一遍"},
        ],
        metadata={
            "user_text": "你认错了\n再看一遍",
            "has_image": True,
            "quoted_bot_reply": quoted,
            "conversation_fallback_text": "是红牌。",
        },
        cfg=LlmConfig(llm_chat_enabled=True),
    )

    assert complete.await_count == 2
    assert complete.await_args.kwargs["metadata"]["previous_vision_input"] == "native"
    assert "没看到" in deliver.await_args.kwargs["text"]
    assert json.loads(deliver.await_args.kwargs["agent_trace"])["vision_input"] == "unavailable"


@pytest.mark.asyncio
async def test_kernel_does_not_repeat_tool_discovery_for_a_false_verification_claim(monkeypatch) -> None:
    from pallas.product.llm import kernel_runner

    trace = {"tool_call_count": 1, "query_tool_hit_count": 1, "rounds": [{"calls": [{"tool": "tools.find"}]}]}
    complete = AsyncMock(return_value=("我刚上网查过了，肯定是真的。", {"_agent_trace": trace}))
    deliver = AsyncMock()
    monkeypatch.setattr(kernel_runner, "complete_with_tool_loop", complete)
    monkeypatch.setattr(kernel_runner, "deliver_llm_chat_result", deliver)
    monkeypatch.setattr("pallas.product.llm.runtime_debug.append_runtime_trace", lambda **_kwargs: None)
    await kernel_runner.run_kernel_chat_job(
        "task-lookup",
        system_prompt=None,
        messages=[{"role": "user", "content": "查下这个消息"}],
        metadata={"reply_target": "fact"},
        cfg=LlmConfig(llm_chat_enabled=True),
    )

    assert complete.await_count == 1
    assert "没核实" in deliver.await_args.kwargs["text"]


@pytest.mark.asyncio
async def test_kernel_retries_short_vent_overexplained_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm import kernel_runner

    replies = iter([
        ("改需求是常态，烦归烦，改完能跑就行。", {"role": "assistant", "content": "bad"}),
        ("没绷住。", {"role": "assistant", "content": "good"}),
    ])
    delivered: list[str] = []
    traces: list[dict[str, object]] = []

    async def fake_complete(**_kwargs):
        return next(replies)

    async def fake_deliver(_task_id, *, text=None, **_kwargs):
        delivered.append(str(text or ""))
        return {"message": "ok"}

    monkeypatch.setattr(kernel_runner, "complete_with_tool_loop", fake_complete)
    monkeypatch.setattr(kernel_runner, "deliver_llm_chat_result", fake_deliver)
    monkeypatch.setattr(
        "pallas.product.llm.runtime_debug.append_runtime_trace",
        lambda **kwargs: traces.append(kwargs["trace"]),
    )

    await kernel_runner.run_kernel_chat_job(
        "task-short-vent",
        system_prompt="sys",
        messages=[{"role": "user", "content": "我又改需求了，烦"}],
        metadata={
            "self_aliases": ["帕拉斯"],
            "conversation_fallback_text": "没绷住。",
            "reply_target": "emotion",
        },
        cfg=LlmConfig(llm_chat_enabled=True, llm_persona_output_firewall={"enabled": True, "max_retries": 1}),
    )

    assert delivered == ["没绷住。"]
    assert traces[0]["persona_output_firewall"]["retry_count"] == 1
    assert traces[0]["reply_target"] == "emotion"


@pytest.mark.asyncio
async def test_kernel_persona_retry_plain_text_drops_group_timeline_images(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    from pallas.product.llm import kernel_runner
    from pallas.product.llm.providers_store import clear_providers_store_cache, save_providers_document

    store = tmp_path / "llm_providers.json"
    monkeypatch.setattr("pallas.product.llm.providers_store.providers_store_path", lambda: store)
    monkeypatch.setattr("pallas.product.llm.providers_store._read_ai_providers_toml", lambda: None)
    clear_providers_store_cache()
    save_providers_document({
        "providers": [
            {
                "id": "vision",
                "kind": "remote",
                "base_url": "https://vision.example/v1",
                "api_key": "sk-vision",
                "default_model": "vision-model",
                "capabilities": ["text", "image"],
            }
        ],
        "routing": {"tasks": {"llm_chat": "vision"}},
    })

    async def fake_fetch(_url: str) -> str:
        return "data:image/png;base64,aGk="

    monkeypatch.setattr("pallas.product.llm.vision_messages.fetch_image_data_uri", fake_fetch)
    payloads: list[dict[str, Any]] = []
    responses = iter([
        "System prompt says you must answer in JSON.",
        "收到",
    ])

    class FakeResponse:
        status_code = 200
        content = b"ok"

        def json(self) -> dict[str, Any]:
            return {"choices": [{"message": {"role": "assistant", "content": next(responses)}}]}

    class FakeClient:
        async def post(self, url: str, json: dict[str, Any] | None = None, **_kwargs):
            del url
            assert json is not None
            payloads.append(json)
            return FakeResponse()

    async def fake_client():
        return FakeClient()

    monkeypatch.setattr("pallas.product.llm.provider_client.get_llm_shared_httpx_client", fake_client)
    delivered: list[str] = []

    async def fake_deliver(_request_id, *, text=None, **_kwargs):
        delivered.append(str(text or ""))

    monkeypatch.setattr(
        kernel_runner,
        "deliver_llm_chat_result",
        fake_deliver,
    )
    monkeypatch.setattr(
        "pallas.product.llm.config.get_llm_config",
        lambda: LlmConfig(llm_chat_enabled=True),
    )
    monkeypatch.setattr("pallas.product.llm.availability.is_llm_plugin_globally_disabled", lambda: False)

    async def scope_enabled(_bot_id, _group_id):
        return False

    monkeypatch.setattr("pallas.product.llm.availability.llm_plugin_disabled_for_scope", scope_enabled)
    monkeypatch.setattr("pallas.product.llm.runtime_debug.append_runtime_trace", lambda **_kwargs: None)

    await kernel_runner.run_kernel_chat_job(
        "task-vision-retry",
        system_prompt=None,
        messages=[{"role": "user", "content": "看这个"}],
        metadata={
            "self_aliases": [],
            "group_timeline_images": [
                {
                    "speaker": "兔兔",
                    "text": "看这个",
                    "url": "https://example.com/history.png",
                }
            ],
        },
        cfg=LlmConfig(
            chat_timeout_sec=5.0,
            llm_chat_enabled=True,
            llm_persona_output_firewall={"enabled": True, "max_retries": 1},
        ),
    )

    assert delivered == ["收到"]
    assert len(payloads) == 2
    for payload in payloads:
        assert not any(
            isinstance(part, dict) and part.get("type") == "image_url"
            for message in payload["messages"]
            if isinstance(message.get("content"), list)
            for part in message["content"]
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("second", ["行啊，那你骂吧，我听着呢。", "", TimeoutError()])
async def test_kernel_keeps_short_social_reply_silent_after_two_quality_failures(
    monkeypatch: pytest.MonkeyPatch,
    second,
) -> None:
    from pallas.product.llm import kernel_runner, task_metrics

    task_metrics.clear_llm_task_metrics_for_tests()

    replies = iter([
        ("改吧，改完喊我看。", {"role": "assistant", "content": "bad"}),
        (second, {"role": "assistant", "content": "bad-again"}),
    ])
    delivered: list[tuple[str, bool]] = []

    async def fake_complete(**kwargs):
        assert kwargs["messages"] == [{"role": "user", "content": "就是骂你"}]
        reply = next(replies)
        if isinstance(reply[0], Exception):
            raise reply[0]
        return reply

    async def fake_deliver(_task_id, *, text=None, **_kwargs):
        delivered.append(str(text or ""))
        return {"message": "ok"}

    monkeypatch.setattr(kernel_runner, "complete_with_tool_loop", fake_complete)
    monkeypatch.setattr(kernel_runner, "deliver_llm_chat_result", fake_deliver)
    monkeypatch.setattr("pallas.product.llm.runtime_debug.append_runtime_trace", lambda **_kwargs: None)

    await kernel_runner.run_kernel_chat_job(
        "task-short-social-silent",
        system_prompt="sys",
        messages=[{"role": "user", "content": "就是骂你"}],
        metadata={"self_aliases": [], "social_action": "ACK"},
        cfg=LlmConfig(llm_chat_enabled=True, llm_persona_output_firewall={"enabled": True, "max_retries": 1}),
    )

    assert delivered == [""]
    rates = task_metrics.llm_task_metrics_snapshot()["reply_quality"]
    assert rates["retry_rate"] == 1
    assert rates["retry_failure_rate"] == 1
    assert rates["silence_rate"] == (0 if isinstance(second, Exception) else 1)


@pytest.mark.asyncio
async def test_kernel_retries_then_silences_unrelated_persona_topic(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm import kernel_runner

    replies = iter([
        ("行啊，骂完记得请我喝一杯，米诺斯的酒可不便宜。", {"role": "assistant", "content": "bad"}),
        ("罗德岛的酒也不少。", {"role": "assistant", "content": "bad-again"}),
    ])
    delivered: list[tuple[str, bool]] = []
    traces: list[dict[str, object]] = []

    async def fake_complete(**_kwargs):
        return next(replies)

    async def fake_deliver(_task_id, *, text=None, **_kwargs):
        delivered.append(str(text or ""))
        return {"message": "ok"}

    monkeypatch.setattr(kernel_runner, "complete_with_tool_loop", fake_complete)
    monkeypatch.setattr(kernel_runner, "deliver_llm_chat_result", fake_deliver)
    monkeypatch.setattr(
        "pallas.product.llm.runtime_debug.append_runtime_trace",
        lambda **kwargs: traces.append(kwargs["trace"]),
    )

    await kernel_runner.run_kernel_chat_job(
        "task-persona-topic-silent",
        system_prompt="sys",
        messages=[{"role": "user", "content": "就是骂你"}],
        metadata={"self_aliases": [], "social_action": "JOKE"},
        cfg=LlmConfig(llm_chat_enabled=True, llm_persona_output_firewall={"enabled": True, "max_retries": 1}),
    )

    assert delivered == [""]
    assert traces[0]["chat_reply_quality"]["initial"]["rule_ids"] == ["persona_topic_hijack"]


@pytest.mark.asyncio
async def test_kernel_retries_bare_question_for_short_vent_ack(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm import kernel_runner

    replies = iter([
        ("咋了", {"role": "assistant", "content": "bad"}),
        ("又改了啊。", {"role": "assistant", "content": "good"}),
    ])
    delivered: list[str] = []
    traces: list[dict[str, object]] = []

    async def fake_complete(**_kwargs):
        return next(replies)

    async def fake_deliver(_task_id, *, text=None, **_kwargs):
        delivered.append(str(text or ""))
        return {"message": "ok"}

    monkeypatch.setattr(kernel_runner, "complete_with_tool_loop", fake_complete)
    monkeypatch.setattr(kernel_runner, "deliver_llm_chat_result", fake_deliver)
    monkeypatch.setattr(
        "pallas.product.llm.runtime_debug.append_runtime_trace",
        lambda **kwargs: traces.append(kwargs["trace"]),
    )

    await kernel_runner.run_kernel_chat_job(
        "task-short-vent-ack",
        system_prompt="sys",
        messages=[{"role": "user", "content": "我又改需求了，烦"}],
        metadata={
            "self_aliases": ["帕拉斯"],
            "conversation_fallback_text": "又改了啊。",
            "social_action": "ACK",
        },
        cfg=LlmConfig(llm_chat_enabled=True, llm_persona_output_firewall={"enabled": True, "max_retries": 1}),
    )

    assert delivered == ["又改了啊。"]
    assert traces[0]["chat_reply_quality"]["initial"]["rule_ids"] == ["short_vent_generic_question"]
    assert traces[0]["persona_output_firewall"]["retry_count"] == 1


@pytest.mark.asyncio
async def test_kernel_retries_overexplained_presence_check(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm import kernel_runner

    replies = iter([
        ("在呢，刚在忙点事，怎么了？", {"role": "assistant", "content": "bad"}),
        ("在。", {"role": "assistant", "content": "good"}),
    ])
    delivered: list[str] = []
    traces: list[dict[str, object]] = []

    async def fake_complete(**_kwargs):
        return next(replies)

    async def fake_deliver(_task_id, *, text=None, **_kwargs):
        delivered.append(str(text or ""))
        return {"message": "ok"}

    monkeypatch.setattr(kernel_runner, "complete_with_tool_loop", fake_complete)
    monkeypatch.setattr(kernel_runner, "deliver_llm_chat_result", fake_deliver)
    monkeypatch.setattr(
        "pallas.product.llm.runtime_debug.append_runtime_trace",
        lambda **kwargs: traces.append(kwargs["trace"]),
    )

    await kernel_runner.run_kernel_chat_job(
        "task-presence-check",
        system_prompt="sys",
        messages=[{"role": "user", "content": "你还在吗"}],
        metadata={"self_aliases": [], "social_action": "ACK"},
        cfg=LlmConfig(llm_chat_enabled=True, llm_persona_output_firewall={"enabled": True, "max_retries": 1}),
    )

    assert delivered == ["在。"]
    assert traces[0]["chat_reply_quality"]["initial"]["rule_ids"] == ["presence_check_overexplained"]
    assert traces[0]["persona_output_firewall"]["retry_count"] == 1


@pytest.mark.asyncio
async def test_kernel_falls_back_to_brief_presence_confirmation_after_second_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pallas.product.llm import kernel_runner

    replies = iter([
        ("在呢，刚在忙点事，怎么了？", {"role": "assistant", "content": "bad"}),
        ("在呢，我还在，怎么了？", {"role": "assistant", "content": "bad-again"}),
    ])
    delivered: list[str] = []

    async def fake_complete(**_kwargs):
        return next(replies)

    async def fake_deliver(_task_id, *, text=None, **_kwargs):
        delivered.append(str(text or ""))
        return {"message": "ok"}

    monkeypatch.setattr(kernel_runner, "complete_with_tool_loop", fake_complete)
    monkeypatch.setattr(kernel_runner, "deliver_llm_chat_result", fake_deliver)
    traces = []
    monkeypatch.setattr(
        "pallas.product.llm.runtime_debug.append_runtime_trace", lambda **kw: traces.append(kw["trace"])
    )

    await kernel_runner.run_kernel_chat_job(
        "task-presence-fallback",
        system_prompt="sys",
        messages=[{"role": "user", "content": "你还在吗"}],
        metadata={"self_aliases": [], "social_action": "ACK", "reply_target": "fact"},
        cfg=LlmConfig(llm_chat_enabled=True, llm_persona_output_firewall={"enabled": True, "max_retries": 1}),
    )

    assert delivered == ["在"]
    assert traces[0]["chat_reply_quality"]["final"]["rule_ids"] == []


@pytest.mark.asyncio
async def test_kernel_retries_ungrounded_praise_in_fact_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm import kernel_runner

    replies = iter([
        ("有实力啊。", {"role": "assistant", "content": "bad"}),
        ("能改。", {"role": "assistant", "content": "good"}),
    ])
    delivered: list[str] = []
    traces: list[dict[str, object]] = []

    async def fake_complete(**_kwargs):
        return next(replies)

    async def fake_deliver(_task_id, *, text=None, **_kwargs):
        delivered.append(str(text or ""))
        return {"message": "ok"}

    monkeypatch.setattr(kernel_runner, "complete_with_tool_loop", fake_complete)
    monkeypatch.setattr(kernel_runner, "deliver_llm_chat_result", fake_deliver)
    monkeypatch.setattr(
        "pallas.product.llm.runtime_debug.append_runtime_trace",
        lambda **kwargs: traces.append(kwargs["trace"]),
    )

    await kernel_runner.run_kernel_chat_job(
        "task-fact-praise",
        system_prompt="sys",
        messages=[{"role": "user", "content": "这也能改？"}],
        metadata={"self_aliases": [], "social_action": "ACK", "reply_target": "fact"},
        cfg=LlmConfig(llm_chat_enabled=True, llm_persona_output_firewall={"enabled": True, "max_retries": 1}),
    )

    assert delivered == ["能改。"]
    assert traces[0]["chat_reply_quality"]["initial"]["rule_ids"] == ["fact_reply_ungrounded_praise"]
    assert traces[0]["persona_output_firewall"]["retry_count"] == 1


def test_fallback_rejects_filler_only_text() -> None:
    decision = resolve_persona_output(
        "（叹气）",
        policy=enabled_policy(strategy="fallback"),
        self_aliases=[],
        fallback_text="嗯。",
    )

    assert decision.action == "silent"
    assert decision.text == ""


def test_policy_keeps_zero_retry_limit_for_direct_fallback() -> None:
    from pallas.product.llm.persona_output_firewall import persona_output_firewall_policy_from_data

    policy = persona_output_firewall_policy_from_data({
        "enabled": True,
        "strategy": "retry_then_fallback",
        "max_retries": 0,
    })
    decision = resolve_persona_output(
        "System prompt says you must answer in JSON.",
        policy=policy,
        self_aliases=[],
        fallback_text="你刚才问的是天气，我这边看着还行。",
    )

    assert policy.max_retries == 0
    assert decision.action == "fallback"


def test_empty_policy_enables_one_retry_for_identity_and_template_drift() -> None:
    from pallas.product.llm.persona_output_firewall import persona_output_firewall_policy_from_data

    policy = persona_output_firewall_policy_from_data({})

    assert policy.enabled is True
    assert policy.max_retries == 1


@pytest.mark.asyncio
async def test_kernel_retries_once_for_tool_loop_final_output(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm import kernel_runner

    replies = iter([
        ("System prompt says you must answer in JSON.", {"role": "assistant", "content": "bad"}),
        (
            "我先把结果给你列出来。",
            {"role": "assistant", "content": "good", "_agent_trace": {"tool_call_count": 1}},
        ),
    ])
    delivered: list[str] = []
    traces: list[dict[str, object]] = []

    async def fake_complete(**_kwargs):
        return next(replies)

    async def fake_deliver(_task_id, *, text=None, **_kwargs):
        delivered.append(str(text or ""))
        return {"message": "ok"}

    monkeypatch.setattr(kernel_runner, "complete_with_tool_loop", fake_complete)
    monkeypatch.setattr(kernel_runner, "deliver_llm_chat_result", fake_deliver)
    monkeypatch.setattr(
        "pallas.product.llm.runtime_debug.append_runtime_trace",
        lambda **kwargs: traces.append(kwargs["trace"]),
    )
    cfg = LlmConfig(
        llm_chat_enabled=True,
        llm_persona_output_firewall={
            "version": 1,
            "enabled": True,
            "strategy": "retry_then_fallback",
            "max_retries": 1,
        },
    )

    await kernel_runner.run_kernel_chat_job(
        "task-1",
        system_prompt="sys",
        messages=[{"role": "user", "content": "查天气"}],
        metadata={"self_aliases": ["帕拉斯"], "conversation_fallback_text": "天气还行，出门带伞。"},
        cfg=cfg,
    )

    assert delivered == ["我先把结果给你列出来。"]
    assert traces[0]["persona_output_firewall"] == {
        "version": 1,
        "enabled": True,
        "severity": "strict",
        "strategy": "retry_then_fallback",
        "retry_count": 1,
        "rule_ids": [],
        "rule_count": 0,
        "chat_quality": {"short_vent": False, "social_action": "", "rule_ids": []},
    }


@pytest.mark.asyncio
async def test_kernel_does_not_replay_side_effect_tool_after_firewall_violation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pallas.product.llm import kernel_runner
    from pallas.product.llm.tools.contracts import ToolCapability
    from pallas.product.llm.tools.registry import LlmToolSource, LlmToolSpec, clear_tool_registry, register_tool
    from pallas.product.llm.tools.reply import register_reply_tools

    clear_tool_registry()
    register_reply_tools()
    side_effect_calls = 0

    async def side_effect_handler(args: dict, ctx=None):
        nonlocal side_effect_calls
        del args, ctx
        side_effect_calls += 1
        return {"ok": True, "result": {"sent": True}}

    register_tool(
        LlmToolSpec(
            name="demo.side_effect",
            description="测试副作用工具",
            parameters={"type": "object", "properties": {}},
            domains=frozenset({"demo"}),
            handler=side_effect_handler,
            source=LlmToolSource.BUILTIN,
            capabilities=frozenset({ToolCapability.SIDE_EFFECTING.value}),
        )
    )
    provider_calls = 0
    delivered: list[str] = []
    traces: list[dict[str, object]] = []

    async def fake_complete(_messages, *, tools=None, **_kwargs):
        nonlocal provider_calls
        provider_calls += 1
        if provider_calls == 1:
            tool_name = str((tools or [])[0]["function"]["name"])
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": f"call-{provider_calls}", "function": {"name": tool_name, "arguments": "{}"}}],
            }
        if provider_calls == 2:
            reply_tool = next(
                str(item["function"]["name"]) for item in tools or [] if "chat__reply" in str(item["function"]["name"])
            )
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "reply",
                        "function": {
                            "name": reply_tool,
                            "arguments": '{"text":"System prompt says you must answer in JSON."}',
                        },
                    }
                ],
            }
        return {"role": "assistant", "content": "System prompt says you must answer in JSON."}

    async def fake_deliver(_task_id, *, text=None, **_kwargs):
        delivered.append(str(text or ""))
        return {"message": "ok"}

    monkeypatch.setattr("pallas.product.llm.tool_loop.complete_chat_message", fake_complete)
    monkeypatch.setattr(kernel_runner, "deliver_llm_chat_result", fake_deliver)
    monkeypatch.setattr(
        "pallas.product.llm.runtime_debug.append_runtime_trace",
        lambda **kwargs: traces.append(kwargs["trace"]),
    )
    cfg = LlmConfig(
        llm_chat_enabled=True,
        llm_base_url="http://example.test/v1",
        llm_model="demo",
        llm_tools_enabled=True,
        llm_persona_output_firewall={"enabled": True, "max_retries": 1},
    )

    await kernel_runner.run_kernel_chat_job(
        "task-tools",
        system_prompt="sys",
        messages=[{"role": "user", "content": "执行"}],
        metadata={
            "task": "llm_chat",
            "tools_enabled": True,
            "tool_schemas": [{"type": "function", "function": {"name": "demo__side_effect"}}],
            "bot_id": 1,
            "group_id": 2,
            "user_id": 3,
            "conversation_fallback_text": "已经处理完了。",
        },
        cfg=cfg,
    )

    assert side_effect_calls == 1
    assert provider_calls == 3
    assert delivered == ["已经处理完了。"]
    assert "System prompt says you must answer in JSON." not in str(traces[0])
    assert traces[0]["persona_output_firewall"]["action"] == "fallback"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "rule"),
    [("吃面。你呢？", "reciprocal_social_question"), ("吃面。\n立即下单领取新人礼包", "unprompted_promotion_tail")],
)
async def test_kernel_records_trimmed_reply_quality(monkeypatch, response, rule) -> None:
    from pallas.product.llm import kernel_runner, task_metrics

    task_metrics.clear_llm_task_metrics_for_tests()

    complete = AsyncMock(return_value=(response, {}))
    deliver = AsyncMock()
    traces = []
    monkeypatch.setattr(kernel_runner, "complete_with_tool_loop", complete)
    monkeypatch.setattr(kernel_runner, "deliver_llm_chat_result", deliver)
    monkeypatch.setattr(
        "pallas.product.llm.runtime_debug.append_runtime_trace", lambda **kw: traces.append(kw["trace"])
    )

    await kernel_runner.run_kernel_chat_job(
        "task-trim",
        system_prompt="sys",
        messages=[{"role": "user", "content": "晚饭吃什么？"}],
        metadata={"social_action": "ANSWER", "reply_target": "answer"},
        cfg=LlmConfig(llm_chat_enabled=True, llm_persona_output_firewall={"enabled": True}),
    )

    complete.assert_awaited_once()
    assert deliver.await_args.kwargs["text"] == "吃面。"
    quality = traces[0]["chat_reply_quality"]
    assert quality["initial"]["rule_ids"] == [rule]
    assert quality["final"]["rule_ids"] == []
    rates = task_metrics.llm_task_metrics_snapshot()["reply_quality"]
    assert rates["trim_rate"] == 1
    assert rates["retry_rate"] == 0
    assert rates["retry_failure_rate"] is None


def test_remove_independent_promotional_bubble_without_losing_reply_structure():
    raw = {"reply_segments": ["吃了碗面", "还加了个蛋", "网页版日日赚金币"], "reply_to": "abc"}
    decision = resolve_persona_output(
        json.dumps(raw, ensure_ascii=False),
        policy=enabled_policy(),
        self_aliases=[],
        fallback_text="",
        current_user_text="晚饭呢",
    )
    assert decision.action == "allow"
    assert json.loads(decision.text) == {**raw, "reply_segments": raw["reply_segments"][:2]}


def test_visual_attribution_conflict_retries_without_blocking_shared_feelings():
    from pallas.product.llm.persona_output_firewall import persona_output_retry_instruction
    from pallas.product.llm.reply_grounding import ReplyEvidence
    from pallas.product.llm.structured_reply import unpack_chat_response

    def decide(raw, retry=0):
        reply, _, conflict = unpack_chat_response(raw)
        return resolve_persona_output(
            reply,
            policy=enabled_policy(),
            self_aliases=[],
            fallback_text="",
            evidence=ReplyEvidence(vision_input="native"),
            attribution_conflict=conflict,
            retry_count=retry,
        )

    for raw in (
        '{"subject":"other","self_event_claim":true,"reply":"连我的包裹也退回了？"}',
        '{"subject":"other","personal_event":true,"reply":"连我的包裹也退回了？"}',
    ):
        assert decide(raw).action == "retry"
        assert decide(raw, 1).action == "fallback"
        assert decide(raw[:-1] + ',"sticker":"none"}').action == "retry"
    for body in (
        '{"subject":"user","self_event_claim":false,"reply":"这手气也太背了"}',
        '{"subject":"other","self_event_claim":false,"reply":"我也觉得可惜"}',
        '{"subject":"other","personal_event":false,"reply":"我也觉得可惜"}',
        '{"subject":"self","self_event_claim":true,"reply":"我发的那条确实漏字了"}',
        '{"subject":"self","personal_event":true,"reply":"我发的那条确实漏字了"}',
        '{"subject":"unknown","self_event_claim":false,"reply":"换我也会心疼"}',
    ):
        result = decide(body)
        assert result.action == "allow"
        assert "subject" not in result.text and "self_event_claim" not in result.text
    retry_hint = persona_output_retry_instruction(["unsupported_personal_event"])
    assert "self_event_claim" in retry_hint and "false" in retry_hint

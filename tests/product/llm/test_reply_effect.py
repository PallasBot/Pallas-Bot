from __future__ import annotations

import json

import pytest

from pallas.product.llm.offline_quality_eval import OfflineQualityCase, evaluate_offline_case
from pallas.product.llm.reply_effect import (
    evaluate_and_record_reply_effect,
    heuristic_reply_effect_scores,
    score_reply_effect,
)


def test_heuristic_effect_scores_include_relevance_and_style_dimensions() -> None:
    scores = heuristic_reply_effect_scores(
        "记住了，之后短点说。",
        current_user_text="一月份蛊真人要继续开始写了",
        social_action="ACK",
    )

    assert scores["relevance"] == 2
    assert scores["context_continuity"] == 2
    assert scores["style_meta_leak"] == 5


def test_heuristic_effect_scores_detect_unprompted_topic_term() -> None:
    scores = heuristic_reply_effect_scores(
        "王者里的 Crowbar 还挺离谱的。",
        current_user_text="打王者",
        social_action="ANSWER",
        reply_target="answer",
    )

    assert scores["relevance"] == 1
    assert scores["factual_grounding"] == 2
    assert scores["context_continuity"] == 1
    assert scores["competence"] == 2


def test_silent_reply_has_no_style_meta_leak() -> None:
    scores = heuristic_reply_effect_scores(" \n", current_user_text="今晚下雨了")

    assert scores["style_meta_leak"] == 1


def test_reply_effect_record_keeps_quality_rule_ids_without_user_text(tmp_path) -> None:
    path = tmp_path / "reply_effect.jsonl"
    current = "一月份蛊真人要继续开始写了"
    evaluate_and_record_reply_effect(
        "记住了，之后短点说。",
        task_type="llm_chat",
        current_user_text=current,
        social_action="ACK",
        path=path,
    )

    record = json.loads(path.read_text(encoding="utf-8"))
    assert current not in str(record)
    assert record["heuristic_version"] == 4
    assert record["quality_rule_ids"] == ["meta_style_leak"]
    assert record["scores"]["style_meta_leak"] == 5


def test_reply_effect_separates_an_unsupported_rebuttal_from_a_sourced_answer(tmp_path) -> None:
    from pallas.product.llm.reply_grounding import ReplyEvidence

    record = evaluate_and_record_reply_effect(
        "图可以是真的，但这张图只能算恶搞。",
        current_user_text="不是梗图是真的",
        evidence=ReplyEvidence(has_previous_reply=True),
        path=tmp_path / "reply_effect.jsonl",
    )
    assert "dismissed_correction" in record["quality_rule_ids"]
    assert record["scores"]["factual_grounding"] == record["scores"]["context_continuity"] == 1
    assert record["scores"]["competence"] < 3
    grounded = heuristic_reply_effect_scores(
        "我刚查了官网，尚未发布。",
        current_user_text="帮我确认下",
        evidence=ReplyEvidence(web_evidence=True),
    )
    assert grounded["factual_grounding"] == 3
    assert grounded["competence"] == 3


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ("别哭了，抱抱你。", 4),
        ("你还好吗？", 4),
        ("晚安，睡个好觉。", 4),
        ("你也早点睡。", 4),
        ("我在，先听你说。", 4),
        ("他说你也早点睡。", 3),
        ("别烦我，活该。", 2),
        ("我又没说你活该。", 3),
        ("我才不担心你。", 3),
        ("他说，别烦我。", 3),
        ("他回了句「辛苦了」。", 3),
        ("“活该”这话也太伤人了。辛苦了。", 4),
        ("辛苦了才怪。", 3),
    ],
)
def test_warmth_distinguishes_direct_tone_from_mentions(reply: str, expected: int) -> None:
    assert score_reply_effect(reply, ())["warmth"] == expected


@pytest.mark.parametrize(
    ("rule_ids", "expected"),
    [
        ((), 3),
        (("fact_reply_ungrounded_praise",), 2),
        (("unsupported_lookup_claim",), 1),
    ],
)
def test_competence_follows_quality_rules_even_with_confident_wording(rule_ids: tuple[str, ...], expected: int) -> None:
    assert score_reply_effect("我肯定查到了，你还不信？", rule_ids)["competence"] == expected


def test_short_service_reply_keeps_low_social_presence() -> None:
    scores = heuristic_reply_effect_scores("您好，请问？")

    assert scores["social_presence"] == 2
    assert scores["uncanny_risk"] == 5


@pytest.mark.asyncio
async def test_offline_case_and_delivered_reply_use_the_same_scores(tmp_path) -> None:
    reply = "早点休息，照顾好自己。"
    case = OfflineQualityCase("care", "今晚加班到十点。", "ACK", "emotion")

    async def complete(messages: list[dict[str, str]]) -> str:
        return reply

    result = await evaluate_offline_case(case, base_system_prompt="base", complete=complete)
    delivered = evaluate_and_record_reply_effect(
        reply,
        current_user_text=case.user_text,
        social_action=case.social_action,
        reply_target=case.reply_target,
        path=tmp_path / "reply_effect.jsonl",
    )

    assert result.reply_text == reply
    assert result.heuristic_scores == delivered["scores"]
    assert result.heuristic_scores["warmth"] == 4

from __future__ import annotations

import json

from pallas.product.llm.reply_effect import (
    evaluate_and_record_reply_effect,
    heuristic_reply_effect_scores,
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
    assert record["heuristic_version"] == 3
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
    grounded = heuristic_reply_effect_scores(
        "我刚查了官网，尚未发布。",
        current_user_text="帮我确认下",
        evidence=ReplyEvidence(web_evidence=True),
    )
    assert grounded["factual_grounding"] == 3

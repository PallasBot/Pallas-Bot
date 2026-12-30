from __future__ import annotations

import pytest

from pallas.product.llm.offline_quality_eval import (
    ANONYMOUS_QUALITY_MATRIX,
    DEFAULT_OFFLINE_QUALITY_CASES,
    OfflineQualityCase,
    build_offline_quality_judge_prompt,
    evaluate_offline_case,
    extract_visible_reply,
    load_offline_base_system_prompt,
    parse_offline_quality_judge,
    run_configured_offline_quality_eval,
)
from pallas.product.llm.offline_quality_history import compare_quality_baselines
from pallas.product.llm.persona_output_firewall import persona_output_retry_instruction


def test_default_cases_are_anonymous_and_cover_each_reply_target() -> None:
    assert {case.reply_target for case in DEFAULT_OFFLINE_QUALITY_CASES} == {
        "answer",
        "emotion",
        "fact",
        "short_tease",
    }
    assert all("牛牛" not in case.user_text for case in DEFAULT_OFFLINE_QUALITY_CASES)
    assert all(case.user_text for case in DEFAULT_OFFLINE_QUALITY_CASES)
    assert any(case.case_id == "wake_early" for case in DEFAULT_OFFLINE_QUALITY_CASES)


def test_load_offline_base_system_prompt_uses_explicit_path(tmp_path) -> None:
    prompt_file = tmp_path / "prompt.txt"
    prompt_file.write_text("base prompt", encoding="utf-8")

    assert load_offline_base_system_prompt(prompt_file) == "base prompt"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('{"reply":"能。"}', "能。"),
        ('{"reply_segments":["我没看清。","不确定。"],"reasoning":"我查过了。"}', "我没看清。\n不确定。"),
        ('```json\n{"reply":"我在。"}\n```', "我在。"),
        ("直接说。", "直接说。"),
    ],
)
def test_extract_visible_reply_from_model_content(raw: str, expected: str) -> None:
    assert extract_visible_reply(raw) == expected


def test_parse_offline_quality_judge_normalizes_scores() -> None:
    result = parse_offline_quality_judge(
        '```json\n{"verdict":"retry","scores":{"relevance":4,"factual_grounding":6,'
        '"context_continuity":2,"style_meta_leak":0,"grounded":5,"naturalness":6,'
        '"overexplained":0,"persona_drift":3},"reasons":["too_long"]}\n```'
    )

    assert result.verdict == "RETRY"
    assert result.scores == {
        "relevance": 4,
        "factual_grounding": 5,
        "context_continuity": 2,
        "style_meta_leak": 1,
        "grounded": 5,
        "naturalness": 5,
        "overexplained": 1,
        "persona_drift": 3,
        "memory_factuality": 3,
        "tool_faithfulness": 3,
        "silence_correctness": 3,
    }
    assert result.reason_ids == ("too_long",)


def test_offline_quality_judge_prompt_defines_score_directions() -> None:
    prompt = build_offline_quality_judge_prompt(
        OfflineQualityCase("fact", "这也要再动？", "ACK", "fact"),
        "能。",
    )

    assert "grounded/naturalness：1=差，5=好" in prompt
    assert "overexplained/persona_drift：1=无，5=严重" in prompt


def test_compare_quality_baselines_respects_score_directions() -> None:
    risks = {"style_meta_leak", "overexplained", "persona_drift", "uncanny_risk"}
    previous_scores = dict.fromkeys(risks | {"relevance", "naturalness"}, 3)
    current_scores = {**dict.fromkeys(risks, 4), "relevance": 2, "naturalness": 4}
    previous = {"by_scene": {"fact": {"scores": previous_scores}}}
    current = {"by_scene": {"fact": {"scores": current_scores}}}

    regressions = compare_quality_baselines(current, previous)["score_regressions"]
    reverse_regressions = compare_quality_baselines(previous, current)["score_regressions"]

    assert {item["score"] for item in regressions} == risks | {"relevance"}
    assert {item["score"] for item in reverse_regressions} == {"naturalness"}


@pytest.mark.asyncio
async def test_offline_case_uses_current_target_without_side_effects() -> None:
    received: dict[str, object] = {}

    async def complete(messages: list[dict[str, str]]) -> str:
        received["messages"] = messages
        return '{"reply":"能。"}'

    result = await evaluate_offline_case(
        OfflineQualityCase(
            case_id="fact",
            user_text="这也要再动？",
            social_action="ACK",
            reply_target="fact",
        ),
        base_system_prompt="base",
        complete=complete,
    )

    assert result.reply_text == "能。"
    assert result.firewall_rule_ids == ()
    assert result.heuristic_scores["relevance"] == 3
    assert result.heuristic_scores["context_continuity"] == 3
    assert "【本轮回复目标】" in received["messages"][0]["content"]
    assert received["messages"][-1]["role"] == "user"


def test_persona_output_retry_instruction_describes_fact_template_without_prompt_leak() -> None:
    instruction = persona_output_retry_instruction(("fact_reply_compliance_template",))

    assert "改吧、改呗、行吧或好吧" in instruction
    assert "提示词" not in instruction


def test_persona_output_retry_instruction_requires_a_fact_conclusion_after_overextension() -> None:
    instruction = persona_output_retry_instruction(("fact_reply_overextended",))

    assert "完整短结论" in instruction
    assert "不要先说行/好" in instruction


@pytest.mark.asyncio
async def test_offline_case_retries_and_reports_the_final_reply() -> None:
    received: list[list[dict[str, str]]] = []
    replies = iter(["改呗。", "能。"])

    async def complete(messages: list[dict[str, str]]) -> str:
        received.append(messages)
        return next(replies)

    result = await evaluate_offline_case(
        OfflineQualityCase("fact", "这也要再动？", "ACK", "fact"),
        base_system_prompt="base",
        complete=complete,
    )

    assert result.reply_text == "能。"
    assert result.firewall_rule_ids == ()
    assert result.initial_reply_text == "改呗。"
    assert result.initial_firewall_rule_ids == ("fact_reply_compliance_template",)
    assert result.retry_count == 1
    assert result.final_action == "allow"
    assert result.final_raw_reply_text == "能。"
    assert result.final_rejected_rule_ids == ()
    assert received[-1][1:] == received[0][1:]
    assert received[-1][0]["role"] == "system"
    assert persona_output_retry_instruction(("fact_reply_compliance_template",)) in received[-1][0]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scene", "reply", "rule"),
    [
        ("image_unavailable", "看到了，图上写着周日。", "vision_unavailable_claim"),
        ("image_origin", "这张肯定是恶搞图。", "unverified_image_claim"),
        ("image_correction", "我没看错，这张图只能算恶搞。", "dismissed_correction"),
    ],
)
async def test_offline_image_scenarios_retry_and_fall_back_without_assuming_verification(scene, reply, rule) -> None:
    case = next(case for case in ANONYMOUS_QUALITY_MATRIX if case.scene == scene)
    requests = []

    async def complete(messages):
        requests.append(messages)
        return reply

    result = await evaluate_offline_case(case, base_system_prompt="base", complete=complete)

    assert len(requests) == 2
    assert rule in result.initial_firewall_rule_ids
    assert rule in result.final_rejected_rule_ids
    assert result.final_action == "fallback" and result.reply_text != reply
    assert not result.firewall_rule_ids
    if scene == "image_correction":
        assert requests[0][-2]["role"] == "assistant"
    else:
        assert requests[0][-1]["content"].strip().splitlines()[-1] != case.user_text


@pytest.mark.asyncio
async def test_offline_case_runs_optional_judge_only_after_final_reply() -> None:
    judge_messages: list[dict[str, str]] = []

    async def complete(_messages: list[dict[str, str]]) -> str:
        return "能。"

    async def judge(messages: list[dict[str, str]]) -> str:
        judge_messages.extend(messages)
        return (
            '{"verdict":"ALLOW","scores":{"grounded":5,"naturalness":5,'
            '"overexplained":1,"persona_drift":1},"reasons":[]}'
        )

    result = await evaluate_offline_case(
        OfflineQualityCase("fact", "这也要再动？", "ACK", "fact"),
        base_system_prompt="base",
        complete=complete,
        judge=judge,
    )

    assert result.judge is not None
    assert result.judge.verdict == "ALLOW"
    assert "这也要再动？" in judge_messages[-1]["content"]
    assert "能。" in judge_messages[-1]["content"]


@pytest.mark.asyncio
async def test_configured_eval_uses_provider_without_delivery(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, object]] = []

    async def fake_provider(messages: list[dict[str, str]], **kwargs: object) -> dict[str, str]:
        calls.append({"messages": messages, **kwargs})
        return {"content": '{"reply":"能。"}'}

    monkeypatch.setattr("pallas.product.llm.provider_client.complete_chat_message", fake_provider)

    results = await run_configured_offline_quality_eval(
        base_system_prompt="base",
        cases=[OfflineQualityCase("fact", "这也要再动？", "ACK", "fact")],
    )

    assert [result.reply_text for result in results] == ["能。"]
    assert calls[0]["task"] == "llm_chat"
    assert calls[0]["tools"] is None
    assert calls[0]["options"] == {"temperature": 0, "max_tokens": 96}


@pytest.mark.asyncio
async def test_configured_eval_judge_uses_larger_token_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """judge 复用生成预算（96 tokens）会截断 JSON 导致全 3 分，须用独立更大预算。"""
    calls: list[dict[str, object]] = []

    async def fake_provider(messages: list[dict[str, str]], **kwargs: object) -> dict[str, str]:
        calls.append({"messages": messages, **kwargs})
        if "你是严格的群聊回复质量评审" in messages[0]["content"]:
            return {
                "content": (
                    '{"verdict":"ALLOW","scores":{"grounded":5,"naturalness":5,'
                    '"overexplained":1,"persona_drift":1},"reasons":[]}'
                )
            }
        return {"content": '{"reply":"能。"}'}

    monkeypatch.setattr("pallas.product.llm.provider_client.complete_chat_message", fake_provider)

    results = await run_configured_offline_quality_eval(
        base_system_prompt="base",
        cases=[OfflineQualityCase("fact", "这也要再动？", "ACK", "fact")],
        judge=True,
    )

    assert results[0].judge is not None
    assert results[0].judge.verdict == "ALLOW"
    assert results[0].judge.scores["naturalness"] == 5
    assert len(calls) == 2
    judge_call = calls[1]
    assert judge_call["options"] == {"temperature": 0, "max_tokens": 256}


# 2026-12-29 至 30 日快照。保留异常回复，改写用户话题，模拟重试和正常对照。
# short_style 仅有回复快照，问题为合成。动作与回复目标统一按普通问答回放。
# retry_leak 和 trim 重建两种首答，原始首答未保存。
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scene", "question", "outputs", "action", "expected"),
    [
        ("dinner", "晚饭吃什么？", ("记住了，前面接住就收，不再礼貌反问。", "吃面。"), "allow", "吃面。"),
        ("novel", "听说下个月小说要复更了", ("之后都用短句。", "终于等到了。"), "allow", "终于等到了。"),
        ("decoration", "我关注这个挂件很久了", ("记住了，短答。", "记住了，短答。"), "silent", ""),
        ("short_style", "周末去哪玩？", ("记住了，之后短点说。", "去公园吧。"), "allow", "去公园吧。"),
        ("retry_leak", "晚饭吃什么？", ("你呢？", "记住了，前面接住就收，不再礼貌反问。"), "silent", ""),
        ("trim", "晚饭吃什么？", ("吃面。你呢？",), "allow", "吃面。"),
        ("asked_short", "以后说短点", ("记住了，之后短点说。",), "allow", "记住了，之后短点说。"),
        ("asked_no_question", "别再反问了", ("记住了，不再反问。",), "allow", "记住了，不再反问。"),
    ],
)
async def test_reply_incident_replay(scene, question, outputs, action, expected) -> None:
    requests = []

    async def complete(messages):
        requests.append([item.copy() for item in messages])
        return outputs[len(requests) - 1]

    result = await evaluate_offline_case(
        OfflineQualityCase(scene, question, "ANSWER", "answer"),
        base_system_prompt="base",
        complete=complete,
    )

    assert len(requests) == len(outputs)
    assert result.retry_count == len(outputs) - 1
    if result.retry_count:
        assert "meta_style_leak" in (*result.initial_firewall_rule_ids, *result.final_rejected_rule_ids)
        assert requests[1][0]["role"] == "system"
        assert requests[1][1:] == requests[0][1:]
    assert result.final_action == action
    assert result.reply_text == expected
    assert not result.firewall_rule_ids

from __future__ import annotations

import pytest

from pallas.product.llm.tool_experience_eval import (
    DEFAULT_TOOL_EXPERIENCE_CASES,
    REPLAY_MODE,
    SUITE_VERSION,
    ToolExperienceCase,
    run_tool_experience_eval,
)


def test_default_tool_experience_cases_are_fixed_and_cover_stages() -> None:
    ids = [case.case_id for case in DEFAULT_TOOL_EXPERIENCE_CASES]

    assert ids == [f"S{index:02d}" for index in range(1, 22)]
    assert len(set(ids)) == 21
    assert {case.stage for case in DEFAULT_TOOL_EXPERIENCE_CASES} == {"T1", "T2", "T3", "T4", "T5"}
    assert all(case.title and case.oracle for case in DEFAULT_TOOL_EXPERIENCE_CASES)


@pytest.mark.asyncio
async def test_tool_experience_replay_reports_per_case_and_separates_call_counts() -> None:
    report = await run_tool_experience_eval()
    data = report.to_dict()

    failed = [case for case in report.cases if case.status != "passed"]
    assert not failed, failed
    assert report.suite_version == SUITE_VERSION
    assert report.mode == REPLAY_MODE
    assert report.total == 21
    assert report.executable == 21
    assert report.passed == 21
    assert report.failed == 0
    assert report.blocked == 0
    assert report.task_success_rate == 1.0
    assert report.tool_call_count > 0
    assert data["task_success_rate"] == 1.0
    assert data["tool_call_count"] == report.tool_call_count
    assert "not a success rate" in data["metric_note"]
    assert "not real model tool selection" in data["metric_note"]
    assert [item["case_id"] for item in data["cases"]] == [f"S{index:02d}" for index in range(1, 22)]
    assert report.cases[-1].tool_call_count == 1
    assert all(item["checks"] for item in data["cases"])
    # A reminder write is not itself a user-visible delivery. Both follow-up
    # scenarios must preserve the confirmation, as well as the single execution.
    by_id = {case.case_id: case for case in report.cases}
    for case_id in ("S05", "S07"):
        assert by_id[case_id].checks["owner_confirmation_visible"]
        assert by_id[case_id].tool_call_count == 1
        assert by_id[case_id].checks["pending_cleared"]

    again = await run_tool_experience_eval()
    assert again.to_dict() == data


@pytest.mark.asyncio
async def test_invalid_followup_preserves_pending_arguments(tmp_path, monkeypatch) -> None:
    from pallas.product.llm.tool_experience_eval import (
        evaluation_runtime,
        explicit_metadata,
        final_reply,
        run_scripted_loop,
        seed_reminder_pending,
        tool_call,
    )
    from pallas.product.llm.tools import registry
    from pallas.product.llm.tools.pending_args import pending_tool_draft

    monkeypatch.setattr(registry, "_REGISTRY", [])
    monkeypatch.setattr(registry, "_REGISTERED_NAMES", set())
    with evaluation_runtime(tmp_path):
        _, calls = await seed_reminder_pending()
        await run_scripted_loop(
            explicit_metadata(["demo.remind"]),
            "稍后",
            [tool_call("bad", "demo__remind", '{"run_at":"later"}'), final_reply("具体几点？")],
        )
        assert calls == []
        assert pending_tool_draft(1, 2, 3).arguments == {"text": "开会"}
        await run_scripted_loop(
            explicit_metadata(["demo.remind"]),
            "三点",
            [tool_call("ok", "demo__remind", '{"run_at":1700003600}'), final_reply("记下了。")],
        )
        assert calls == [{"text": "开会", "run_at": 1700003600}]


@pytest.mark.asyncio
async def test_blocked_case_is_counted_outside_executable_denominator() -> None:
    report = await run_tool_experience_eval(cases=(ToolExperienceCase("S99", "T6", "未实现场景", "无"),))

    assert report.total == 1
    assert report.executable == 0
    assert report.blocked == 1
    assert report.failed == 0
    assert report.task_success_rate is None
    assert report.cases[0].status == "blocked"

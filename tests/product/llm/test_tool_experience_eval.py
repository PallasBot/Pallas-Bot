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

    assert ids == [f"S{index:02d}" for index in range(1, 21)]
    assert len(set(ids)) == 20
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
    assert report.total == 20
    assert report.executable == 20
    assert report.passed == 20
    assert report.failed == 0
    assert report.blocked == 0
    assert report.task_success_rate == 1.0
    assert report.tool_call_count > 0
    assert data["task_success_rate"] == 1.0
    assert data["tool_call_count"] == report.tool_call_count
    assert "not a success rate" in data["metric_note"]
    assert "not real model tool selection" in data["metric_note"]
    assert [item["case_id"] for item in data["cases"]] == [f"S{index:02d}" for index in range(1, 21)]
    assert all(item["checks"] for item in data["cases"])

    again = await run_tool_experience_eval()
    assert again.to_dict() == data


@pytest.mark.asyncio
async def test_blocked_case_is_counted_outside_executable_denominator() -> None:
    report = await run_tool_experience_eval(cases=(ToolExperienceCase("S99", "T6", "未实现场景", "无"),))

    assert report.total == 1
    assert report.executable == 0
    assert report.blocked == 1
    assert report.failed == 0
    assert report.task_success_rate is None
    assert report.cases[0].status == "blocked"

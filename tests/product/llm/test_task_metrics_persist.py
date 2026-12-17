"""任务计数 / gates 日汇总禁止回退；worker 自愈回灌。"""

from __future__ import annotations

import json

from pallas.product.llm.llm_daily_stats_store import merge_side_snapshot
from pallas.product.llm.task_metrics import (
    clear_llm_task_metrics_for_tests,
    llm_task_metrics_snapshot,
    record_bot_llm_task,
)


def test_tool_outcomes_survive_restart_and_daily_merge(tmp_path, monkeypatch):
    from pallas.product.llm import task_metrics as tm

    monkeypatch.setattr(tm, "stats_file_path", lambda: tmp_path / "stats.json")
    monkeypatch.setattr("pallas.product.llm.llm_daily_stats_store.write_day_side", lambda *_: None)
    clear_llm_task_metrics_for_tests()
    try:
        for ok, retried in [(True, False), (False, True), (True, True), (True, False)]:
            tm.record_tool_outcome("plugin:search", ok=ok, retried=retried)
        tm.flush_stats_sync()
        clear_llm_task_metrics_for_tests()
        monkeypatch.setattr(tm, "_hydrated", False)
        restored = tm.llm_task_metrics_snapshot()
        counts = {"first_ok": 2, "retry_failed": 1, "retry_ok": 1}
        assert restored["by_tool"] == {"plugin:search": counts}
        merged = merge_side_snapshot(restored, {"by_tool": {"plugin:search": {"first_ok": 1}, "other": {"failed": 2}}})
        assert merged["by_tool"] == {"plugin:search": counts, "other": {"failed": 2}}
    finally:
        clear_llm_task_metrics_for_tests()


def test_merge_side_snapshot_does_not_shrink_by_task_or_gates() -> None:
    existing = {
        "by_task": {"llm_chat": {"submit_ok": 50, "callback_ok": 40}},
        "totals": {"submit_ok": 50, "reply_gate_proceed": 30},
        "gates": {"skip": 5, "defer": 2, "proceed": 30},
    }
    incoming = {
        "by_task": {"llm_chat": {"submit_ok": 3, "callback_ok": 2}},
        "totals": {"submit_ok": 3, "reply_gate_proceed": 1},
        "gates": {"skip": 0, "defer": 0, "proceed": 1},
    }
    merged = merge_side_snapshot(existing, incoming)
    assert merged["by_task"]["llm_chat"]["submit_ok"] == 50
    assert merged["totals"]["submit_ok"] == 50
    assert merged["gates"]["proceed"] == 30


def test_task_metrics_use_local_snapshot(tmp_path, monkeypatch) -> None:
    clear_llm_task_metrics_for_tests()
    import pallas.product.llm.task_metrics as tm

    monkeypatch.setattr(tm, "today_key", lambda: "2026-07-27")
    monkeypatch.setattr(tm, "stats_file_path", lambda: tmp_path / "missing_task_stats.json")
    with tm._lock:
        tm._day_key = "2026-07-27"
        tm._hydrated = False
        tm._counters.clear()

    snap = llm_task_metrics_snapshot()
    assert snap["by_task"] == {}

    record_bot_llm_task("llm_chat", "submit_ok")
    snap2 = llm_task_metrics_snapshot()
    assert snap2["by_task"]["llm_chat"]["submit_ok"] == 1


def test_task_metrics_stale_file_salvaged(tmp_path, monkeypatch) -> None:
    clear_llm_task_metrics_for_tests()
    import pallas.product.llm.task_metrics as tm

    path = tmp_path / "llm_task_stats.json"
    monkeypatch.setattr(tm, "stats_file_path", lambda: path)
    monkeypatch.setattr(tm, "today_key", lambda: "2026-07-27")
    written: list[tuple] = []

    def fake_write(day: str, side: str, snapshot: dict) -> None:
        written.append((day, side, snapshot))

    monkeypatch.setattr("pallas.product.llm.llm_daily_stats_store.write_day_side", fake_write)
    path.write_text(
        json.dumps({
            "v": 1,
            "day_key": "2026-07-25",
            "by_task": {"llm_chat": {"submit_ok": 11}},
            "totals": {"submit_ok": 11},
        }),
        encoding="utf-8",
    )
    with tm._lock:
        tm._day_key = "2026-07-27"
        tm._hydrated = False
        tm._counters.clear()

    snap = llm_task_metrics_snapshot()
    assert snap["totals"].get("submit_ok", 0) == 0
    assert written
    assert written[0][0] == "2026-07-25"
    assert written[0][1] == "bot"
    assert written[0][2]["totals"]["submit_ok"] == 11

"""请求级 LLM usage 账本。"""

from __future__ import annotations

import json

from pallas.product.llm.usage_ledger import (
    aggregate_day_from_ledger,
    append_usage_record,
    monthly_model_tokens,
    tokens_look_corrupt,
)


def test_append_and_aggregate_day(tmp_path, monkeypatch) -> None:
    root = tmp_path / "llm_usage"
    monkeypatch.setattr(
        "pallas.product.llm.usage_ledger.usage_ledger_dir",
        lambda: root,
    )
    monkeypatch.setattr(
        "pallas.product.llm.token_metrics.today_key",
        lambda: "2026-07-26",
    )
    # 2026-07-26 13:00:00 / 14:00:00 local
    ts_afternoon = 1785042000.0
    append_usage_record(
        task="llm_chat",
        provider="ds",
        model="deepseek-v4-flash",
        prompt_tokens=1000,
        completion_tokens=100,
        cache_read_tokens=500,
        cost=0.0013,
        currency="cny",
        trigger_source="to_me",
        group_id="733291779",
        day_key="2026-07-26",
        ts=ts_afternoon,
    )
    append_usage_record(
        task="drunk",
        provider="local",
        model="qwen2.5:0.5b",
        prompt_tokens=200,
        completion_tokens=10,
        cost=0.0,
        currency="CNY",
        trigger_source="followup",
        day_key="2026-07-26",
        ts=ts_afternoon + 3600,
    )
    bucket = aggregate_day_from_ledger("2026-07-26")
    assert bucket is not None
    assert bucket["prompt_tokens"] == 1200
    assert bucket["completion_tokens"] == 110
    assert bucket["cache_read_tokens"] == 500
    assert bucket["request_count"] == 2
    assert abs(float(bucket["cost_total"]) - 0.0013) < 1e-9
    assert bucket["cost_currency"] == "CNY"
    assert bucket["by_model"]["deepseek-v4-flash"]["prompt_tokens"] == 1000
    assert bucket["by_hour"]["13"]["total_tokens"] == 1100
    assert bucket["by_hour"]["14"]["total_tokens"] == 210
    assert bucket["by_trigger_source"]["to_me"]["requests"] == 1
    assert bucket["by_trigger_source"]["followup"]["requests"] == 1
    assert bucket["by_group"]["733291779"]["total_tokens"] == 1100
    assert bucket["by_group_task"]["733291779"]["llm_chat"]["requests"] == 1
    assert bucket["by_group_task"]["733291779"]["llm_chat"]["cache_read_tokens"] == 500
    assert (root / "2026-07-26.jsonl").is_file()


def test_aggregate_day_invalidates_cache_after_append(tmp_path, monkeypatch) -> None:
    root = tmp_path / "llm_usage"
    monkeypatch.setattr("pallas.product.llm.usage_ledger.usage_ledger_dir", lambda: root)
    append_usage_record(
        task="llm_chat",
        provider="ds",
        model="m1",
        prompt_tokens=10,
        completion_tokens=2,
        day_key="2026-09-02",
        ts=1788307200,
    )
    first = aggregate_day_from_ledger("2026-09-02")
    assert first is not None
    assert first["request_count"] == 1
    append_usage_record(
        task="llm_chat",
        provider="ds",
        model="m1",
        prompt_tokens=5,
        completion_tokens=1,
        day_key="2026-09-02",
        ts=1788307201,
    )
    second = aggregate_day_from_ledger("2026-09-02")
    assert second is not None
    assert second["request_count"] == 2


def test_tokens_look_corrupt() -> None:
    assert tokens_look_corrupt({"total_tokens": 17_000_000_000})
    assert tokens_look_corrupt({"prompt_tokens": 60_000_000, "completion_tokens": 0})
    assert not tokens_look_corrupt({"total_tokens": 186_000})


def test_monthly_model_tokens_uses_shanghai_month(tmp_path, monkeypatch) -> None:
    root = tmp_path / "llm_usage"
    monkeypatch.setattr("pallas.product.llm.usage_ledger.usage_ledger_dir", lambda: root)
    append_usage_record(
        task="llm_chat",
        provider="ds",
        model="m1",
        prompt_tokens=10,
        completion_tokens=5,
        day_key="2026-09-01",
        ts=1788192000,
    )
    assert monthly_model_tokens("ds", "m1", ts=1788192000) == 15


def test_usage_ledger_preserves_pricing_rule_snapshot(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("pallas.product.llm.usage_ledger.usage_ledger_dir", lambda: tmp_path)
    append_usage_record(
        task="llm_chat",
        provider="ds",
        model="m1",
        prompt_tokens=10,
        completion_tokens=2,
        pricing_rule={"rule_id": "sept", "kind": "token_tiered", "tier_index": 1},
        day_key="2026-09-01",
    )
    rows = [json.loads(line) for line in (tmp_path / "2026-09-01.jsonl").read_text().splitlines()]
    assert rows == [
        {
            "ts": rows[0]["ts"],
            "day": "2026-09-01",
            "task": "llm_chat",
            "provider": "ds",
            "model": "m1",
            "prompt_tokens": 10,
            "completion_tokens": 2,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "cost": 0.0,
            "currency": "",
            "pricing_rule": {"rule_id": "sept", "kind": "token_tiered", "tier_index": 1},
        }
    ]


def test_usage_ledger_preserves_trigger_source(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("pallas.product.llm.usage_ledger.usage_ledger_dir", lambda: tmp_path)
    append_usage_record(
        task="llm_chat",
        provider="ds",
        model="m1",
        prompt_tokens=10,
        completion_tokens=2,
        trigger_source="followup",
        day_key="2026-09-01",
    )
    rows = [json.loads(line) for line in (tmp_path / "2026-09-01.jsonl").read_text().splitlines()]
    assert rows[0]["trigger_source"] == "followup"


def test_usage_csv_export_and_count(tmp_path, monkeypatch) -> None:
    from pallas.product.llm.usage_ledger import (
        count_ledger_rows,
        iter_usage_csv_lines,
    )

    monkeypatch.setattr("pallas.product.llm.usage_ledger.usage_ledger_dir", lambda: tmp_path)
    # 2026-07-26 13:00:00 local
    append_usage_record(
        task="llm_chat",
        provider="ds",
        model="deepseek-v4-flash",
        prompt_tokens=1000,
        completion_tokens=100,
        cache_read_tokens=500,
        cache_write_tokens=2,
        cost=0.0013,
        currency="cny",
        day_key="2026-07-26",
        ts=1785042000.0,
        pricing_rule={"rule_id": "rule-1", "kind": "token"},
    )
    (tmp_path / "2026-07-27.jsonl").write_text("not-json\n\n", encoding="utf-8")

    lines = list(iter_usage_csv_lines(start_day="2026-07-26", end_day="2026-07-27"))
    assert lines[0].startswith("﻿")
    assert (
        "时间,任务,Provider,模型,输入 Token,输出 Token,缓存读 Token,"
        "缓存写 Token,总 Token,费用,币种,定价规则,触发来源,群号\r\n" in lines[0]
    )
    data_rows = [line for line in lines[1:] if line.strip()]
    assert len(data_rows) == 1
    row_cells = data_rows[0].strip("\r\n").split(",")
    assert row_cells[1] == "llm_chat"
    assert row_cells[2] == "ds"
    assert row_cells[3] == "deepseek-v4-flash"
    assert row_cells[4:9] == ["1000", "100", "500", "2", "1100"]
    assert row_cells[9] == "0.0013"
    assert row_cells[10] == "CNY"
    assert row_cells[11] == "rule-1"
    # 区间外日期不参与
    assert not list(iter_usage_csv_lines(start_day="2026-08-01", end_day="2026-08-02"))[1:]
    assert count_ledger_rows("2026-07-26", "2026-07-27") == 2
    assert count_ledger_rows("2026-08-01", "2026-08-02") == 0

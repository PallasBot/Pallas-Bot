from __future__ import annotations

import json
from datetime import date

import pytest

from pallas.product.llm.runtime_debug import find_runtime_trace, runtime_trace_paths
from pallas.product.llm.runtime_retention import prune_llm_observability_files


def test_trace_retention_keeps_fourteen_calendar_days_and_only_strict_shards(tmp_path) -> None:
    runtime_root = tmp_path / "llm_runtime"
    trace_root = runtime_root / "runtime_traces" / "v2"
    trace_root.mkdir(parents=True)
    telemetry_root = tmp_path / "llm_telemetry"
    telemetry_root.mkdir()
    files = {
        "stale": trace_root / "runtime_traces-2026-11-28-v2-host-1-a.jsonl",
        "boundary": trace_root / "runtime_traces-2026-11-29-v2-host-1-b.jsonl",
        "today": trace_root / "runtime_traces-2026-12-12-v2-host-1-c.jsonl",
        "invalid_date": trace_root / "runtime_traces-2026-13-01-v2-host-1-d.jsonl",
        "extra_suffix": trace_root / "runtime_traces-2026-11-01-v2-host-1-e.jsonl.bak",
        "legacy": runtime_root / "runtime_traces.jsonl",
        "hmac_key": telemetry_root / "hmac.key",
    }
    before = {}
    for name, path in files.items():
        payload = f"{name}\n".encode() + bytes([len(name), 255])
        path.write_bytes(payload)
        before[path] = payload

    result = prune_llm_observability_files(
        snapshot_root=runtime_root,
        telemetry_root=telemetry_root,
        today=date(2026, 12, 12),
    )

    assert result["traces"] == 1
    assert not files["stale"].exists()
    for name in ("boundary", "today", "invalid_date", "extra_suffix", "legacy", "hmac_key"):
        assert files[name].read_bytes() == before[files[name]]


def test_runtime_trace_reader_skips_deleted_shards_and_bad_rows(tmp_path, monkeypatch) -> None:
    legacy = tmp_path / "runtime_traces.jsonl"
    legacy.write_bytes(b"\xff\nnot-json\n")
    deleted = tmp_path / "runtime_traces" / "v2" / "runtime_traces-2026-12-12-v2-host-1-gone.jsonl"
    shard = tmp_path / "runtime_traces" / "v2" / "runtime_traces-2026-12-12-v2-host-1-live.jsonl"
    shard.parent.mkdir(parents=True)
    valid_row = json.dumps({"request_id": "found", "trace": {"status": "success"}}).encode()
    shard.write_bytes(b"[]\nnot-json\n" + valid_row + b"\n")
    monkeypatch.setattr(
        "pallas.product.llm.runtime_debug.runtime_trace_paths",
        lambda: [legacy, deleted, shard],
    )

    assert find_runtime_trace(request_id="found") == {
        "request_id": "found",
        "trace": {"status": "success"},
    }


def test_runtime_trace_reader_does_not_follow_directory_symlink(tmp_path, monkeypatch) -> None:
    target = tmp_path / "outside"
    target.mkdir()
    (target / "v2").mkdir()
    (target / "v2" / "runtime_traces-2026-12-12-v2-host-1-shard.jsonl").write_text(
        '{"request_id":"outside","trace":{"status":"success"}}\n',
        encoding="utf-8",
    )
    try:
        (tmp_path / "runtime_traces").symlink_to(target, target_is_directory=True)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"symlink creation is unavailable: {exc}")
    legacy = tmp_path / "runtime_traces.jsonl"
    monkeypatch.setattr("pallas.product.llm.runtime_debug.runtime_trace_path", lambda: legacy)

    assert runtime_trace_paths() == [legacy]
    assert find_runtime_trace(request_id="outside") is None

import json
import sys
import time
from pathlib import Path
from types import ModuleType

from tools import observe_runtime as tool


def test_redact_masks_sensitive_keys():
    data = {
        "system_prompt": "secret",
        "messages": [{"role": "user", "content": "hi"}],
        "ok": {"nested": "keep", "reply": "mask"},
        "plain": "value",
    }
    out = tool._redact(data)
    assert out["system_prompt"] == tool.REDACTION_MASK
    assert out["messages"] == tool.REDACTION_MASK
    assert out["ok"]["nested"] == "keep"
    assert out["ok"]["reply"] == tool.REDACTION_MASK
    assert out["plain"] == "value"


def test_redact_depth_limit():
    deep = {"a": {"b": {"c": {"d": {"e": {"f": {"g": "x"}}}}}}}
    out = tool._redact(deep)
    assert out["a"]["b"]["c"]["d"]["e"]["f"]["g"] == tool.REDACTION_MASK


def test_failure_classification_extracts_fields():
    bundle = {
        "request_id": "r1",
        "snapshot": {"created_at": 123, "task": "t"},
        "trace": {
            "stages": [{"name": "ingress", "status": "ok"}],
            "error": {"class": "TimeoutError"},
        },
    }
    out = tool._failure_classification(bundle)
    assert out["request_id"] == "r1"
    assert out["error_class"] == "TimeoutError"
    assert out["stages"] == [{"name": "ingress", "status": "ok"}]
    assert out["created_at"] == 123
    assert out["task"] == "t"


def test_failure_classification_handles_missing():
    out = tool._failure_classification({})
    assert out["stages"] == []
    assert out["error_class"] is None


def test_failure_classification_reads_sanitized_trace_fields():
    out = tool._failure_classification({
        "request_id": "v2",
        "snapshot": {"created_at": 456, "task": "llm_chat"},
        "trace": {
            "status": "failed",
            "stage_durations_ms": {"generate": 42, "total": 57},
            "tool_call_count": 3,
            "budget_exhausted": True,
            "error_class": "TimeoutError",
        },
    })

    assert out["status"] == "failed"
    assert out["stages"] == [{"name": "generate", "duration_ms": 42}, {"name": "total", "duration_ms": 57}]
    assert out["stage_durations_ms"] == {"generate": 42, "total": 57}
    assert out["tool_call_count"] == 3
    assert out["budget_exhausted"] is True
    assert out["error_class"] == "TimeoutError"
    assert out["created_at"] == 456
    assert out["task"] == "llm_chat"


def test_list_request_ids_parses_jsonl(tmp_path, monkeypatch):
    legacy = tmp_path / "request_snapshots.jsonl"
    shard = tmp_path / "request_snapshots-2026-12-12-v2-host-1-nonce.jsonl"
    legacy.write_text(
        '{"request_id": "a"}\n{"request_id": "b"}\n{"request_id": "a"}\nnot-json\n',
        encoding="utf-8",
    )
    shard.write_text('{"request_id": "c"}\n', encoding="utf-8")
    monkeypatch.setattr("pallas.product.llm.runtime_debug.request_snapshot_paths", lambda: [legacy, shard])
    monkeypatch.setattr(
        "pallas.product.llm.runtime_debug.runtime_trace_path", lambda: tmp_path / "missing-traces.jsonl"
    )
    original_read_text = Path.read_text

    def reject_shard_read_text(path, *args, **kwargs):
        if path == shard:
            raise AssertionError("v2 snapshot shard must be streamed")
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", reject_shard_read_text)
    assert tool._list_request_ids() == ["a", "b", "c"]


def test_list_request_ids_includes_trace_only_without_exposing_trace_data(tmp_path, monkeypatch):
    snapshot = tmp_path / "request_snapshots.jsonl"
    trace = tmp_path / "runtime_traces.jsonl"
    snapshot.write_text('{"request_id":"snapshot-id"}\n', encoding="utf-8")
    trace.write_bytes(
        b'[]\n{"request_id":"trace-only","trace":{"provider_calls":"PRIVATE_TRACE_BODY"}}\xff\n'
        b'{"request_id":"trace-only","trace":{"trace_state":"content_redacted"}}\n'
    )
    monkeypatch.setattr("pallas.product.llm.runtime_debug.request_snapshot_paths", lambda: [snapshot])
    monkeypatch.setattr("pallas.product.llm.runtime_debug.runtime_trace_path", lambda: trace)

    request_ids = tool._list_request_ids()

    assert request_ids == ["snapshot-id", "trace-only"]
    assert "PRIVATE_TRACE_BODY" not in json.dumps(request_ids)


def test_list_request_ids_includes_new_trace_shards(tmp_path, monkeypatch):
    snapshot = tmp_path / "request_snapshots.jsonl"
    trace = tmp_path / "runtime_traces.jsonl"
    shard = tmp_path / "runtime_traces" / "v2" / "runtime_traces-2026-12-12-v2-host-1-shard.jsonl"
    snapshot.write_text('{"request_id":"snapshot-id"}\n', encoding="utf-8")
    trace.write_text('{"request_id":"shared-id"}\n', encoding="utf-8")
    shard.parent.mkdir(parents=True)
    shard.write_text(
        '{"request_id":"shared-id","trace":{"provider_calls":"PRIVATE_TRACE_BODY"}}\n'
        '{"request_id":"trace-only"}\n',
        encoding="utf-8",
    )
    monkeypatch.setattr("pallas.product.llm.runtime_debug.request_snapshot_paths", lambda: [snapshot])
    monkeypatch.setattr("pallas.product.llm.runtime_debug.runtime_trace_path", lambda: trace)

    request_ids = tool._list_request_ids()

    assert request_ids == ["snapshot-id", "shared-id", "trace-only"]
    assert "PRIVATE_TRACE_BODY" not in json.dumps(request_ids)


def test_list_request_ids_reports_read_errors(tmp_path, monkeypatch, capsys):
    trace = tmp_path / "runtime_traces.jsonl"
    trace.write_text("", encoding="utf-8")
    original_open = Path.open

    class BrokenReader:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def __iter__(self):
            raise PermissionError("read denied")

    def fail_trace_read(path, *args, **kwargs):
        if path == trace:
            return BrokenReader()
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr("pallas.product.llm.runtime_debug.request_snapshot_paths", list)
    monkeypatch.setattr("pallas.product.llm.runtime_debug.runtime_trace_path", lambda: trace)
    monkeypatch.setattr(Path, "open", fail_trace_read)

    assert tool._list_request_ids() == []
    error = capsys.readouterr().err
    assert "runtime_traces.jsonl" in error
    assert "PermissionError" in error


def test_prune_jsonl_removes_stale(tmp_path):
    path = tmp_path / "x.jsonl"
    now = 1_000_000
    fresh = {"created_at": now - 10}
    stale = {"created_at": now - 10_000_000}
    path.write_text(
        f"{__import__('json').dumps(fresh)}\n{__import__('json').dumps(stale)}\n",
        encoding="utf-8",
    )
    removed = tool._prune_jsonl(path, cutoff=now - 100)
    assert removed == 1
    remaining = [
        __import__("json").loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert remaining == [fresh]


def test_explicit_prune_keeps_legacy_behavior_without_rewriting_v2(tmp_path, monkeypatch):
    legacy = tmp_path / "runtime_traces.jsonl"
    fresh = {"created_at": int(time.time()), "request_id": "fresh"}
    legacy.write_text(
        json.dumps({"created_at": 1, "request_id": "stale"}) + "\n" + json.dumps(fresh) + "\n",
        encoding="utf-8",
    )
    shard = tmp_path / "runtime_traces" / "v2" / "runtime_traces-2026-12-12-v2-host-1-shard.jsonl"
    shard.parent.mkdir(parents=True)
    shard.write_bytes(b'{"created_at":1,"request_id":"v2"}\n')
    shard_before = shard.read_bytes()
    monkeypatch.setattr("pallas.product.llm.runtime_debug.request_snapshot_path", lambda: tmp_path / "missing.jsonl")
    monkeypatch.setattr("pallas.product.llm.runtime_debug.runtime_trace_path", lambda: legacy)
    monkeypatch.setattr(tool, "_ensure_nonebot", lambda: None)
    pb_webui = ModuleType("packages.pb_webui")
    pb_webui.__path__ = []
    ingress_history = ModuleType("packages.pb_webui.ingress_metrics_history")
    ingress_history.prune_ingress_metrics_history = lambda: 0
    monkeypatch.setitem(sys.modules, "packages.pb_webui", pb_webui)
    monkeypatch.setitem(sys.modules, "packages.pb_webui.ingress_metrics_history", ingress_history)

    result = tool._prune_observe_store()

    assert result["runtime_traces"] == 1
    assert [json.loads(line) for line in legacy.read_text(encoding="utf-8").splitlines()] == [fresh]
    assert shard.read_bytes() == shard_before


def test_build_observation_snapshot_shape(monkeypatch):
    monkeypatch.setattr(tool, "_startup_report_snapshot", lambda: {"facts": {}})
    monkeypatch.setattr(tool, "_ingress_metrics", lambda **kw: {"points": []})
    monkeypatch.setattr(tool, "_route_candidate_history", list)
    monkeypatch.setattr(tool, "_list_request_ids", lambda: ["a", "b"])
    snap = tool.build_observation_snapshot()
    assert snap["startup_report"] == {"facts": {}}
    assert snap["ingress_metrics"] == {"points": []}
    assert snap["request_ids"] == ["a", "b"]
    assert "generated_at" in snap

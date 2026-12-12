from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from pallas.product.llm.runtime_debug import (
    append_request_snapshot,
    append_runtime_trace,
    build_replay_payload,
    find_request_snapshot,
    find_runtime_trace,
    load_runtime_debug_bundle,
)


def _raise_oserror(_message: str = "runtime debug unavailable") -> None:
    raise OSError(_message)


class _OpenFails:
    def open(self, *_args, **_kwargs):
        raise OSError("open failed")


class _WriteFailsHandle:
    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> bool:
        return False

    def write(self, _data: str) -> None:
        raise OSError("write failed")


class _WriteFailsPath:
    def open(self, *_args, **_kwargs) -> _WriteFailsHandle:
        return _WriteFailsHandle()


def _snapshot_kwargs() -> dict:
    return {
        "request_id": "req-fail",
        "task": "llm_chat",
        "system_prompt": "你是牛牛",
        "messages": [{"role": "user", "content": "你好"}],
        "metadata": {"task": "llm_chat", "bot_id": 1, "group_id": 2},
    }


def test_runtime_debug_snapshot_and_trace_roundtrip(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        "pallas.product.llm.runtime_debug.runtime_debug_dir",
        lambda: tmp_path,
    )
    snapshot_id = append_request_snapshot(
        enabled=True,
        request_id="req-1",
        task="llm_chat",
        system_prompt="你是牛牛",
        messages=[{"role": "user", "content": "你好"}],
        metadata={
            "task": "llm_chat",
            "persona_shaping_active": True,
            "persona_affect_block": "【本轮牛格塑形】\n- 像顺口接话",
            "variation_hint": "【本轮表达去重】\n- 最近解释偏满",
            "agent_stage_plan": ["plan", "tool_loop", "generate"],
            "tool_catalog": {"version": "tool_catalog/v1"},
            "hybrid_retrieval_trace": {
                "sources": ["memory", "knowledge"],
                "memory": {"hit_count": 1},
                "knowledge": {"hit_count": 2},
                "relationship": {"hit_count": 0},
            },
        },
    )
    append_runtime_trace(
        request_id="req-1",
        trace={"request_snapshot_id": snapshot_id, "version": "agent_trace/v1", "tool_call_count": 1},
    )
    bundle = load_runtime_debug_bundle(request_id="req-1")
    assert bundle["snapshot"]["request_snapshot_id"] == snapshot_id
    assert bundle["snapshot"]["stage_inputs"]["plan"]["agent_stage_plan"] == ["plan", "tool_loop", "generate"]
    assert bundle["snapshot"]["stage_inputs"]["retrieve"]["sources"] == ["memory", "knowledge"]
    assert bundle["persona_shaping"]["persona_shaping_active"] is True
    assert bundle["persona_shaping"]["lines"] == ["像顺口接话"]
    assert bundle["trace"]["tool_call_count"] == 1
    assert bundle["tool_trace"]["tool_call_count"] == 1
    assert bundle["tool_trace"]["tool_schema_count"] >= 0
    replay = build_replay_payload(request_id="req-1")
    assert replay["request_snapshot_id"] == snapshot_id
    assert replay["mode"] == "mock_tools"
    assert replay["stage_inputs"]["retrieve"]["memory"]["hit_count"] == 1


def test_runtime_trace_persistence_keeps_only_bounded_diagnostics(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("pallas.product.llm.runtime_debug.runtime_debug_dir", lambda: tmp_path)
    sentinel = "TRACE_BODY_SENTINEL"
    trace = {
        "request_snapshot_id": "reqsnap_0123456789abcdef",
        "status": "success",
        "tool_call_count": 2,
        "budget_http_attempts_used": 2_000_000,
        "stage_durations_ms": {"generate": 42, "total": 100_000_000, sentinel: 999},
        "error_class": sentinel,
        "agent_trace": {
            "status": "required_tool_failed",
            "final_stage": "required_tool_failed",
            "reply_source": "required_tool_failed",
            "tool_call_count": 2,
            "failed_tool_call_count": 1,
            "tool_names": ["web.search", sentinel],
            "rounds": [
                {
                    "calls": [
                        {"tool": "web.search", "result_preview": sentinel, "error": sentinel},
                    ],
                },
            ],
            "background_results": [{"result": sentinel, "error": sentinel}],
            "arbitrary_callback_field": sentinel,
        },
        "error": sentinel,
        "arbitrary_callback_field": sentinel,
        "provider_calls": [{"response": sentinel}],
    }
    original = json.loads(json.dumps(trace))

    append_runtime_trace(request_id="req-trace", trace=trace)

    persisted = json.loads((tmp_path / "runtime_traces.jsonl").read_text(encoding="utf-8"))
    assert persisted["trace"]["status"] == "success"
    assert persisted["trace"]["request_snapshot_id"] == "reqsnap_0123456789abcdef"
    assert persisted["trace"]["stage_durations_ms"] == {"generate": 42, "total": 86_400_000}
    assert persisted["trace"]["tool_call_count"] == 2
    assert persisted["trace"]["budget_http_attempts_used"] == 1_000_000
    assert persisted["trace"]["error_class"] == "OtherError"
    assert persisted["trace"]["agent_trace"] == {
        "status": "required_tool_failed",
        "final_stage": "required_tool_failed",
        "reply_source": "required_tool_failed",
        "tool_call_count": 2,
        "failed_tool_call_count": 1,
    }
    assert sentinel not in json.dumps(persisted)
    assert "web.search" not in json.dumps(persisted)
    assert trace == original


def test_runtime_trace_keeps_safe_failure_diagnostics(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("pallas.product.llm.runtime_debug.runtime_debug_dir", lambda: tmp_path)
    append_runtime_trace(
        request_id="req-failed",
        trace={
            "status": "failed",
            "stage_durations_ms": {"generate": 42},
            "tool_call_count": 3,
            "budget_exhausted": True,
            "error_class": "TimeoutError",
            "error": "failure body must not persist",
        },
    )

    persisted = json.loads((tmp_path / "runtime_traces.jsonl").read_text(encoding="utf-8"))["trace"]
    assert persisted == {
        "status": "failed",
        "stage_durations_ms": {"generate": 42},
        "tool_call_count": 3,
        "budget_exhausted": True,
        "error_class": "TimeoutError",
    }


def test_runtime_trace_marks_presence_when_all_callback_fields_are_redacted(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("pallas.product.llm.runtime_debug.runtime_debug_dir", lambda: tmp_path)
    callback_trace = {"provider_calls": [{"response": "private response"}]}
    original = json.loads(json.dumps(callback_trace))

    append_runtime_trace(request_id="trace-only", trace=callback_trace)

    persisted = json.loads((tmp_path / "runtime_traces.jsonl").read_text(encoding="utf-8"))
    assert persisted["trace"] == {"trace_state": "content_redacted"}
    assert "private response" not in json.dumps(persisted)
    assert callback_trace == original
    bundle = load_runtime_debug_bundle(request_id="trace-only")
    assert bundle["trace"] == {"trace_state": "content_redacted"}
    assert build_replay_payload(request_id="trace-only")["error"] == "snapshot_not_found"


def test_find_runtime_trace_preserves_legacy_rows(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("pallas.product.llm.runtime_debug.runtime_debug_dir", lambda: tmp_path)
    legacy_trace = {"status": "success", "agent_trace": {"result_preview": "legacy body"}}
    (tmp_path / "runtime_traces.jsonl").write_text(
        json.dumps({"request_id": "legacy", "trace": legacy_trace}) + "\n",
        encoding="utf-8",
    )

    assert find_runtime_trace(request_id="legacy")["trace"] == legacy_trace


def test_malformed_legacy_tool_count_does_not_break_display_or_replay(tmp_path, monkeypatch) -> None:
    import pallas.product.llm.runtime_debug as runtime_debug

    monkeypatch.setattr(runtime_debug, "runtime_debug_dir", lambda: tmp_path)
    append_request_snapshot(enabled=True, **{**_snapshot_kwargs(), "request_id": "legacy-bad-count"})
    (tmp_path / "runtime_traces.jsonl").write_text(
        json.dumps(
            {
                "request_id": "legacy-bad-count",
                "trace": {"status": "success", "tool_call_count": "bad", "tool_schema_count": []},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    bundle = load_runtime_debug_bundle(request_id="legacy-bad-count")

    assert bundle["trace"]["tool_call_count"] == "bad"
    assert bundle["tool_trace"]["tool_call_count"] == 0
    assert bundle["tool_trace"]["tool_schema_count"] == 0
    monkeypatch.setattr(runtime_debug, "build_tool_trace_ui", lambda **_kwargs: (_ for _ in ()).throw(ValueError()))
    replay = build_replay_payload(request_id="legacy-bad-count")
    assert replay["messages"] == [{"role": "user", "content": "你好"}]
    assert replay["trace"]["tool_call_count"] == "bad"


def test_find_runtime_trace_skips_non_objects_and_bad_utf8(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("pallas.product.llm.runtime_debug.runtime_debug_dir", lambda: tmp_path)
    (tmp_path / "runtime_traces.jsonl").write_bytes(
        b'[]\nnull\nnot-json\n{"request_id":"broken"\xff}\n{"request_id":"found","trace":{"status":"success"}}\n'
    )

    assert find_runtime_trace(request_id="found") == {"request_id": "found", "trace": {"status": "success"}}


def test_find_runtime_trace_surfaces_and_logs_io_errors(tmp_path, monkeypatch) -> None:
    path = tmp_path / "runtime_traces.jsonl"
    path.write_text('{"request_id":"found"}\n', encoding="utf-8")
    monkeypatch.setattr("pallas.product.llm.runtime_debug.runtime_debug_dir", lambda: tmp_path)
    monkeypatch.setattr(Path, "open", lambda *_args, **_kwargs: (_ for _ in ()).throw(PermissionError("read denied")))
    logged = []
    monkeypatch.setattr("pallas.product.llm.runtime_debug.logger.exception", lambda *args: logged.append(args))

    with pytest.raises(PermissionError, match="read denied"):
        find_runtime_trace(request_id="found")
    assert logged


def test_find_request_snapshot_skips_invalid_rows_and_utf8(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("pallas.product.llm.runtime_debug.runtime_debug_dir", lambda: tmp_path)
    (tmp_path / "request_snapshots.jsonl").write_bytes(
        b'{"request_id":"broken"\xff}\nnot-json\n[]\n{"request_id":"found"}\n'
    )

    assert find_request_snapshot(request_id="found") == {"request_id": "found"}


def test_find_request_snapshot_skips_only_open_cleanup_race(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("pallas.product.llm.runtime_debug.runtime_debug_dir", lambda: tmp_path)
    path = tmp_path / "request_snapshots.jsonl"
    path.write_text('{"request_id":"found"}\n', encoding="utf-8")
    original_open = Path.open

    def missing_snapshot_open(target, *args, **kwargs):
        if target == path:
            raise FileNotFoundError(path)
        return original_open(target, *args, **kwargs)

    monkeypatch.setattr(Path, "open", missing_snapshot_open)

    assert find_request_snapshot(request_id="found") is None


def test_find_request_snapshot_surfaces_other_read_errors(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("pallas.product.llm.runtime_debug.runtime_debug_dir", lambda: tmp_path)
    path = tmp_path / "request_snapshots.jsonl"
    path.write_text('{"request_id":"found"}\n', encoding="utf-8")
    original_open = Path.open

    def denied_snapshot_open(target, *args, **kwargs):
        if target == path:
            raise PermissionError("read denied")
        return original_open(target, *args, **kwargs)

    monkeypatch.setattr(Path, "open", denied_snapshot_open)

    with pytest.raises(PermissionError, match="read denied"):
        find_request_snapshot(request_id="found")


def test_request_snapshot_is_disabled_by_default(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        "pallas.product.llm.runtime_debug.runtime_debug_dir",
        lambda: tmp_path,
    )

    assert append_request_snapshot(**_snapshot_kwargs()) is None
    assert list(tmp_path.glob("request_snapshots-*.jsonl")) == []


def test_request_snapshot_reader_keeps_legacy_and_reads_new_shards(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        "pallas.product.llm.runtime_debug.runtime_debug_dir",
        lambda: tmp_path,
    )
    legacy = tmp_path / "request_snapshots.jsonl"
    legacy.write_text(
        '{"request_id":"legacy","request_snapshot_id":"reqsnap_legacy","created_at":1,'
        '"task":"llm_chat","system_prompt":"legacy prompt","messages":[{"role":"user","content":"history"}]}\n',
        encoding="utf-8",
    )
    snapshot_id = append_request_snapshot(enabled=True, **{**_snapshot_kwargs(), "request_id": "new"})
    original_read_text = Path.read_text

    def reject_shard_read_text(path, *args, **kwargs):
        if "-v2-" in path.name:
            raise AssertionError("v2 snapshot shard must be streamed")
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", reject_shard_read_text)

    assert snapshot_id
    assert find_request_snapshot(request_id="legacy")["request_snapshot_id"] == "reqsnap_legacy"
    assert build_replay_payload(request_id="legacy")["messages"] == [{"role": "user", "content": "history"}]
    assert find_request_snapshot(request_id="new")["request_snapshot_id"] == snapshot_id
    assert len(list(tmp_path.glob("request_snapshots-*-v2-*.jsonl"))) == 1


def test_append_request_snapshot_returns_none_when_dir_unavailable(monkeypatch) -> None:
    monkeypatch.setattr("pallas.product.llm.runtime_debug.runtime_debug_dir", lambda: _raise_oserror())
    assert append_request_snapshot(enabled=True, **_snapshot_kwargs()) is None


def test_append_request_snapshot_returns_none_when_open_fails(monkeypatch) -> None:
    monkeypatch.setattr("pallas.product.llm.runtime_debug.request_snapshot_write_path", lambda: _OpenFails())
    assert append_request_snapshot(enabled=True, **_snapshot_kwargs()) is None


def test_append_request_snapshot_returns_none_when_write_fails(monkeypatch) -> None:
    monkeypatch.setattr("pallas.product.llm.runtime_debug.request_snapshot_write_path", lambda: _WriteFailsPath())
    assert append_request_snapshot(enabled=True, **_snapshot_kwargs()) is None


def test_append_request_snapshot_returns_none_when_serialization_fails(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("pallas.product.llm.runtime_debug.runtime_debug_dir", lambda: tmp_path)
    kwargs = _snapshot_kwargs()
    kwargs["metadata"]["tool_catalog"] = {"tools": [], "unserializable": {1, 2}}
    assert append_request_snapshot(enabled=True, **kwargs) is None


def test_append_request_snapshot_returns_none_when_stage_inputs_fail(monkeypatch) -> None:
    def broken_stage_inputs(**_kwargs):
        raise ValueError("stage inputs failed")

    monkeypatch.setattr("pallas.product.llm.runtime_debug.build_stage_inputs", broken_stage_inputs)
    assert append_request_snapshot(enabled=True, **_snapshot_kwargs()) is None


def test_append_runtime_trace_swallows_write_failure(monkeypatch) -> None:
    monkeypatch.setattr("pallas.product.llm.runtime_debug.runtime_debug_dir", lambda: _raise_oserror())
    append_runtime_trace(request_id="req-trace", trace={"status": "success"})


def test_snapshot_failure_logs_rate_limited(monkeypatch) -> None:
    calls: list[tuple] = []
    monkeypatch.setattr(
        "pallas.product.llm.runtime_debug.log_rate_limited",
        lambda *args, **_kwargs: calls.append(args),
    )
    monkeypatch.setattr("pallas.product.llm.runtime_debug.runtime_debug_dir", lambda: _raise_oserror())
    append_request_snapshot(enabled=True, **_snapshot_kwargs())
    assert calls
    assert "req-fail" in calls[0]
    assert "OSError" in calls[0]


def test_append_request_snapshot_does_not_swallow_base_exception(monkeypatch) -> None:
    def broken_stage_inputs(**_kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr("pallas.product.llm.runtime_debug.build_stage_inputs", broken_stage_inputs)
    with pytest.raises(KeyboardInterrupt):
        append_request_snapshot(enabled=True, **_snapshot_kwargs())


def test_append_runtime_trace_does_not_swallow_cancelled(monkeypatch) -> None:
    def cancelled_path():
        raise asyncio.CancelledError

    monkeypatch.setattr("pallas.product.llm.runtime_debug.runtime_trace_path", cancelled_path)
    with pytest.raises(asyncio.CancelledError):
        append_runtime_trace(request_id="req-cancel", trace={})

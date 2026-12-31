from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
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


def _trace_row(tmp_path, *, request_id: str | None = None) -> dict:
    paths = sorted((tmp_path / "runtime_traces" / "v2").glob("runtime_traces-*.jsonl"))
    assert paths
    rows = [
        json.loads(line)
        for path in paths
        for line in path.read_text(encoding="utf-8").splitlines()
    ]
    if request_id is not None:
        rows = [row for row in rows if row.get("request_id") == request_id]
    assert rows
    return rows[-1]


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
            "turn_tool_policy": "preselected",
            "candidate_tool_count": 2,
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
    stage = bundle["snapshot"]["stage_inputs"]["tool_loop"]
    assert stage["turn_tool_policy"] == "preselected"
    assert stage["candidate_tool_count"] == 2 and stage["tool_schema_count"] == 0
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
        "vision_input": sentinel,
        "query_evidence": sentinel,
        "agent_trace": {
            "status": "required_tool_failed",
            "vision_input": "description",
            "query_evidence": True,
            "web_evidence": False,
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

    persisted = _trace_row(tmp_path, request_id="req-trace")
    assert persisted["trace"]["status"] == "success"
    assert persisted["trace"]["request_snapshot_id"] == "reqsnap_0123456789abcdef"
    assert persisted["trace"]["stage_durations_ms"] == {"generate": 42, "total": 86_400_000}
    assert persisted["trace"]["tool_call_count"] == 2
    assert persisted["trace"]["budget_http_attempts_used"] == 1_000_000
    assert persisted["trace"]["error_class"] == "OtherError"
    assert persisted["trace"]["agent_trace"] == {
        "status": "required_tool_failed",
        "vision_input": "description",
        "query_evidence": True,
        "web_evidence": False,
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

    persisted = _trace_row(tmp_path, request_id="req-failed")["trace"]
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

    persisted = _trace_row(tmp_path, request_id="trace-only")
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


def test_find_runtime_trace_prefers_new_shard_over_legacy(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("pallas.product.llm.runtime_debug.runtime_debug_dir", lambda: tmp_path)
    legacy = tmp_path / "runtime_traces.jsonl"
    legacy.write_text(
        '{"request_id":"duplicate","trace":{"status":"failed","error":"legacy body"}}\n',
        encoding="utf-8",
    )

    append_runtime_trace(request_id="duplicate", trace={"status": "success"})

    assert find_runtime_trace(request_id="duplicate")["trace"] == {"status": "success"}


def test_find_runtime_trace_uses_newest_created_at_not_filename_order(tmp_path, monkeypatch) -> None:
    legacy = tmp_path / "runtime_traces.jsonl"
    shard_root = tmp_path / "runtime_traces" / "v2"
    shard_root.mkdir(parents=True)
    legacy.write_text(
        '{"request_id":"same","created_at":100,"trace":{"status":"failed"}}\n',
        encoding="utf-8",
    )
    newest = shard_root / "runtime_traces-2026-12-12-v2-host-a-1.jsonl"
    older = shard_root / "runtime_traces-2026-12-12-v2-host-z-2.jsonl"
    newest.write_text(
        '{"request_id":"same","created_at":300,"trace":{"status":"success"}}\n',
        encoding="utf-8",
    )
    older.write_text(
        '{"request_id":"same","created_at":200,"trace":{"status":"failed"}}\n',
        encoding="utf-8",
    )
    monkeypatch.setattr("pallas.product.llm.runtime_debug.runtime_trace_path", lambda: legacy)

    assert find_runtime_trace(request_id="same")["trace"]["status"] == "success"


def test_find_runtime_trace_ties_prefer_v2_then_stable_file_and_line_order(tmp_path, monkeypatch) -> None:
    legacy = tmp_path / "runtime_traces.jsonl"
    shard_root = tmp_path / "runtime_traces" / "v2"
    shard_root.mkdir(parents=True)
    legacy.write_text(
        '{"request_id":"same","created_at":200,"trace":{"status":"legacy"}}\n',
        encoding="utf-8",
    )
    first = shard_root / "runtime_traces-2026-12-12-v2-host-a-1.jsonl"
    last = shard_root / "runtime_traces-2026-12-12-v2-host-z-2.jsonl"
    first.write_text(
        '{"request_id":"same","created_at":200,"trace":{"status":"first-line"}}\n'
        '{"request_id":"same","created_at":200,"trace":{"status":"last-line"}}\n',
        encoding="utf-8",
    )
    last.write_text(
        '{"request_id":"same","created_at":200,"trace":{"status":"last-file"}}\n',
        encoding="utf-8",
    )
    monkeypatch.setattr("pallas.product.llm.runtime_debug.runtime_trace_path", lambda: legacy)

    assert find_runtime_trace(request_id="same")["trace"]["status"] == "last-file"


def test_find_runtime_trace_ignores_untrusted_created_at_values(tmp_path, monkeypatch) -> None:
    legacy = tmp_path / "runtime_traces.jsonl"
    legacy.write_text(
        '{"request_id":"same","created_at":100,"trace":{"status":"valid"}}\n'
        '{"request_id":"same","created_at":{"nested":[true]},"trace":{"status":"invalid"}}\n'
        '{"request_id":"same","created_at":' + ("9" * 5000) + ',"trace":{"status":"huge"}}\n',
        encoding="utf-8",
    )
    monkeypatch.setattr("pallas.product.llm.runtime_debug.runtime_trace_path", lambda: legacy)

    assert find_runtime_trace(request_id="same")["trace"]["status"] == "valid"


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


def test_debug_lookup_matches_escaped_ulid_and_ignores_nested_ids(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("pallas.product.llm.runtime_debug.runtime_debug_dir", lambda: tmp_path)
    rid = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
    rows = [
        json.dumps({"request_id": rid, "v": 1}),
        json.dumps({"request_id": rid, "v": 2}).replace("01A", r"01\u0041"),
        json.dumps({"request_id": "other", "nested": {"request_id": rid}}),
    ]
    for name, lookup in (("request_snapshots", find_request_snapshot), ("runtime_traces", find_runtime_trace)):
        (tmp_path / f"{name}.jsonl").write_text("\n".join(rows), encoding="utf-8")
        assert lookup(request_id=rid)["v"] == 2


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


def test_request_snapshot_shard_day_uses_created_at(tmp_path, monkeypatch) -> None:
    import pallas.product.llm.runtime_debug as runtime_debug

    monkeypatch.setattr(runtime_debug, "runtime_debug_dir", lambda: tmp_path)
    midnight = int(time.mktime((2026, 12, 12, 0, 0, 0, 0, 0, -1)))
    created_at = midnight - 1
    after_midnight = midnight + 1
    original_localtime = time.localtime
    time_calls = []

    def localtime(timestamp=None):
        return original_localtime(after_midnight if timestamp is None else timestamp)

    def current_time():
        time_calls.append(None)
        return created_at

    monkeypatch.setattr(runtime_debug.time, "time", current_time)
    monkeypatch.setattr(runtime_debug.time, "localtime", localtime)
    monkeypatch.setattr(runtime_debug, "_SNAPSHOT_SHARD_DAY", "")

    snapshot_id = append_request_snapshot(enabled=True, **_snapshot_kwargs())

    created_day = time.strftime("%Y-%m-%d", original_localtime(created_at))
    assert snapshot_id
    path = next(tmp_path.glob("request_snapshots-*-v2-*.jsonl"))
    row = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    assert path.name.startswith(f"request_snapshots-{created_day}-v2-")
    assert row["created_at"] == created_at
    assert len(time_calls) == 1


def test_snapshot_lock_waits_share_one_deadline(tmp_path, monkeypatch) -> None:
    import pallas.product.llm.runtime_debug as runtime_debug
    from pallas.core.foundation.fs_lock import interprocess_file_lock

    monkeypatch.setattr(runtime_debug, "runtime_debug_dir", lambda: tmp_path)
    timeouts = []
    original_try_lock = runtime_debug.try_interprocess_file_lock
    real_thread_lock = runtime_debug._SNAPSHOT_WRITE_LOCK
    acquire_started = threading.Event()

    def observe_try_lock(lock_path, *, timeout_sec=0.0, dir_fd=None):
        timeouts.append(timeout_sec)
        return original_try_lock(lock_path, timeout_sec=timeout_sec, dir_fd=dir_fd)

    monkeypatch.setattr(runtime_debug, "try_interprocess_file_lock", observe_try_lock)

    class TrackingRLock:
        def acquire(self, timeout: float = -1) -> bool:
            acquire_started.set()
            if timeout < 0:
                return real_thread_lock.acquire()
            return real_thread_lock.acquire(timeout=timeout)

        def release(self) -> None:
            real_thread_lock.release()

        def __enter__(self) -> TrackingRLock:
            self.acquire()
            return self

        def __exit__(self, *_exc: object) -> None:
            self.release()

    monkeypatch.setattr(runtime_debug, "_SNAPSHOT_WRITE_LOCK", TrackingRLock())
    held = threading.Event()

    def hold_thread_lock() -> None:
        real_thread_lock.acquire()
        try:
            held.set()
            acquire_started.wait(timeout=1)
            time.sleep(0.04)
        finally:
            real_thread_lock.release()

    with interprocess_file_lock(tmp_path / ".shards.lock"):
        holder = threading.Thread(target=hold_thread_lock)
        holder.start()
        assert held.wait(timeout=1)
        started_at = time.monotonic()
        snapshot_id = append_request_snapshot(enabled=True, **_snapshot_kwargs())
        elapsed = time.monotonic() - started_at
        holder.join(timeout=1)

    assert snapshot_id is None
    assert timeouts
    assert timeouts[0] < 0.04
    assert elapsed < 0.075
    assert list(tmp_path.glob("request_snapshots-*-v2-*.jsonl")) == []


def test_append_request_snapshot_returns_none_when_dir_unavailable(monkeypatch) -> None:
    monkeypatch.setattr("pallas.product.llm.runtime_debug.runtime_debug_dir", lambda: _raise_oserror())
    assert append_request_snapshot(enabled=True, **_snapshot_kwargs()) is None


def test_append_request_snapshot_returns_none_when_open_fails(monkeypatch) -> None:
    monkeypatch.setattr(
        "pallas.product.llm.runtime_debug.request_snapshot_write_path",
        lambda *_args, **_kwargs: _OpenFails(),
    )
    assert append_request_snapshot(enabled=True, **_snapshot_kwargs()) is None


def test_append_request_snapshot_returns_none_when_write_fails(monkeypatch) -> None:
    monkeypatch.setattr(
        "pallas.product.llm.runtime_debug.request_snapshot_write_path",
        lambda *_args, **_kwargs: _WriteFailsPath(),
    )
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


@pytest.mark.parametrize("missing_nofollow", [False, True])
def test_append_snapshot_does_not_follow_symlink(tmp_path, monkeypatch, missing_nofollow) -> None:
    import pallas.product.llm.runtime_debug as runtime_debug

    monkeypatch.setattr(runtime_debug, "runtime_debug_dir", lambda: tmp_path)
    target = tmp_path / "request_snapshots.jsonl"
    target.write_bytes(b"legacy snapshot bytes stay unchanged\n")
    snapshot = tmp_path / "request_snapshots-2026-12-12-v2-host-1.jsonl"
    try:
        snapshot.symlink_to(target)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"symlink creation is unavailable: {exc}")
    monkeypatch.setattr(runtime_debug, "request_snapshot_write_path", lambda *_args, **_kwargs: snapshot)
    logged = []
    monkeypatch.setattr(runtime_debug, "log_rate_limited", lambda *args, **_kwargs: logged.append(args))
    if missing_nofollow:
        monkeypatch.delattr(runtime_debug.os, "O_NOFOLLOW", raising=False)

    snapshot_id = append_request_snapshot(enabled=True, **_snapshot_kwargs())

    assert snapshot_id is None
    assert target.read_bytes() == b"legacy snapshot bytes stay unchanged\n"
    assert logged


def test_append_runtime_trace_swallows_file_write_failure(tmp_path, monkeypatch) -> None:
    import pallas.product.llm.runtime_debug as runtime_debug

    legacy = tmp_path / "runtime_traces.jsonl"
    legacy.write_bytes(b"legacy bytes stay unchanged\n")
    monkeypatch.setattr(runtime_debug, "runtime_debug_dir", lambda: tmp_path)

    def fail_write(*_args, **_kwargs):
        raise OSError("write failed")

    monkeypatch.setattr(runtime_debug.os, "write", fail_write)

    append_runtime_trace(request_id="req-write-fail", trace={"status": "success"})

    assert legacy.read_bytes() == b"legacy bytes stay unchanged\n"
    shard = next((tmp_path / "runtime_traces" / "v2").glob("runtime_traces-*.jsonl"))
    assert shard.read_bytes() == b""


@pytest.mark.parametrize("linked_component", ["runtime_traces", "v2"])
def test_append_runtime_trace_does_not_follow_directory_symlink(tmp_path, monkeypatch, linked_component) -> None:
    import pallas.product.llm.runtime_debug as runtime_debug

    monkeypatch.setattr(runtime_debug, "runtime_debug_dir", lambda: tmp_path)
    shard = runtime_debug.runtime_trace_write_path()
    target = tmp_path / "outside"
    target.mkdir()
    try:
        if linked_component == "runtime_traces":
            (tmp_path / "runtime_traces").symlink_to(target, target_is_directory=True)
        else:
            shard.parent.parent.mkdir()
            shard.parent.symlink_to(target, target_is_directory=True)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"symlink creation is unavailable: {exc}")

    append_runtime_trace(request_id="req-symlink", trace={"status": "success"})

    assert list(target.iterdir()) == []


def test_append_runtime_trace_does_not_follow_shard_symlink(tmp_path, monkeypatch) -> None:
    import pallas.product.llm.runtime_debug as runtime_debug

    monkeypatch.setattr(runtime_debug, "runtime_debug_dir", lambda: tmp_path)
    shard = runtime_debug.runtime_trace_write_path()
    shard.parent.mkdir(parents=True)
    target = tmp_path / "outside"
    target.write_bytes(b"do not overwrite")
    try:
        shard.symlink_to(target)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"symlink creation is unavailable: {exc}")

    append_runtime_trace(request_id="req-symlink", trace={"status": "success"})

    assert target.read_bytes() == b"do not overwrite"


def test_append_runtime_trace_fails_closed_without_nofollow(tmp_path, monkeypatch) -> None:
    import pallas.product.llm.runtime_debug as runtime_debug

    monkeypatch.setattr(runtime_debug, "runtime_debug_dir", lambda: tmp_path)
    shard = runtime_debug.runtime_trace_write_path()
    shard.parent.mkdir(parents=True)
    legacy = tmp_path / "runtime_traces.jsonl"
    legacy.write_bytes(b"legacy bytes stay unchanged\n")
    try:
        shard.symlink_to(legacy)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"symlink creation is unavailable: {exc}")
    monkeypatch.delattr(runtime_debug.os, "O_NOFOLLOW", raising=False)
    logged = []
    monkeypatch.setattr(runtime_debug, "log_rate_limited", lambda *args, **_kwargs: logged.append(args))

    append_runtime_trace(request_id="req-no-nofollow", trace={"status": "success"})

    assert legacy.read_bytes() == b"legacy bytes stay unchanged\n"
    assert logged


def test_append_runtime_trace_uses_one_timestamp_for_row_and_shard_day(tmp_path, monkeypatch) -> None:
    import pallas.product.llm.runtime_debug as runtime_debug

    monkeypatch.setattr(runtime_debug, "runtime_debug_dir", lambda: tmp_path)
    original_localtime = runtime_debug.time.localtime
    before_midnight = time.mktime((2030, 12, 31, 23, 59, 59, 0, 0, -1))
    after_midnight = time.mktime((2031, 1, 1, 0, 0, 0, 0, 0, -1))
    timestamps = iter((before_midnight, after_midnight))
    monkeypatch.setattr(runtime_debug.time, "time", lambda: next(timestamps))
    monkeypatch.setattr(
        runtime_debug.time,
        "localtime",
        lambda value=None: original_localtime(after_midnight if value is None else value),
    )

    append_runtime_trace(request_id="midnight", trace={"status": "success"})

    shards = list((tmp_path / "runtime_traces" / "v2").glob("runtime_traces-*.jsonl"))
    assert len(shards) == 1
    assert shards[0].name.startswith("runtime_traces-2030-12-31-v2-")
    row = json.loads(shards[0].read_text(encoding="utf-8"))
    assert row["created_at"] == int(before_midnight)


@pytest.mark.parametrize("writer_kind", ["trace", "snapshot", "telemetry"])
@pytest.mark.parametrize("with_reader", [False, True], ids=["no-reader", "reader-open"])
def test_versioned_append_does_not_block_or_write_fifo(tmp_path, writer_kind, with_reader) -> None:
    if not hasattr(os, "mkfifo"):
        pytest.skip("FIFO creation is unavailable")
    if with_reader and not hasattr(os, "O_NONBLOCK"):
        pytest.skip("non-blocking FIFO reads are unavailable")
    root = tmp_path / writer_kind
    if writer_kind == "trace":
        fifo = root / "runtime_traces" / "v2" / "trace.jsonl"
    else:
        fifo = root / "v2" / "events.jsonl"
    fifo.parent.mkdir(parents=True)
    os.mkfifo(fifo)
    reader_fd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK) if with_reader else None
    child = """
import sys
from pathlib import Path

kind, root, target = sys.argv[1:]
if kind == "telemetry":
    from pallas.product.llm.turn_telemetry import TurnTelemetryWriter
    writer = TurnTelemetryWriter(Path(root), instance_id="fifo")
    writer._event_path = lambda: Path(target)
    writer.emit({"turn_id": "fifo", "stage": "ingress", "decision": "proceed"})
else:
    import pallas.product.llm.runtime_debug as runtime_debug
    runtime_debug.runtime_debug_dir = lambda: Path(root)
    if kind == "trace":
        runtime_debug.runtime_trace_write_path = lambda *_args, **_kwargs: Path(target)
        runtime_debug.append_runtime_trace(request_id="fifo", trace={"status": "success"})
    else:
        runtime_debug.request_snapshot_write_path = lambda *_args, **_kwargs: Path(target)
        runtime_debug.append_request_snapshot(
            enabled=True,
            request_id="fifo",
            task="llm_chat",
            system_prompt="prompt",
            messages=[],
            metadata={},
        )
"""
    try:
        result = subprocess.run(
            [sys.executable, "-c", child, writer_kind, str(root), str(fifo)],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        if reader_fd is not None:
            assert os.read(reader_fd, 4096) == b""
    finally:
        if reader_fd is not None:
            os.close(reader_fd)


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
    def cancelled_path(*_args, **_kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr("pallas.product.llm.runtime_debug.runtime_trace_write_path", cancelled_path)
    with pytest.raises(asyncio.CancelledError):
        append_runtime_trace(request_id="req-cancel", trace={})

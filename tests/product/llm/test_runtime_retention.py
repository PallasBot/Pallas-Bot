from __future__ import annotations

import asyncio
import json
import multiprocessing
import os
import threading
from datetime import date, timedelta
from pathlib import Path

import pytest

from pallas.core.foundation.fs_lock import interprocess_file_lock
from pallas.product.llm import runtime_retention
from pallas.product.llm.runtime_retention import prune_llm_observability_files
from pallas.product.llm.turn_telemetry import TurnTelemetryWriter


def _write_idle_shards(
    snapshot_root: str, telemetry_root: str, ready_queue, rotate_event, rotated_queue, release_event
) -> None:
    from pallas.product.llm import runtime_debug, turn_telemetry
    from pallas.product.llm.runtime_debug import append_request_snapshot, append_runtime_trace
    from pallas.product.llm.turn_telemetry import TurnTelemetryWriter

    runtime_debug.runtime_debug_dir = lambda: Path(snapshot_root)
    day = ["2026-10-01"]
    runtime_debug.time.strftime = lambda *_args, **_kwargs: day[0]
    turn_telemetry._day_key = lambda: day[0]

    def append() -> list[str]:
        append_request_snapshot(
            enabled=True,
            request_id=f"req-{day[0]}",
            task="llm_chat",
            system_prompt="system",
            messages=[],
            metadata={},
        )
        append_runtime_trace(request_id=f"trace-{day[0]}", trace={"status": "success"})
        writer = TurnTelemetryWriter(root=Path(telemetry_root), instance_id="active")
        writer.emit({"stage": "ingress", "decision": "proceed", "turn_id": day[0], "ts": 1})
        return [
            str(path)
            for root in (
                Path(snapshot_root),
                Path(snapshot_root) / "runtime_traces" / "v2",
                Path(telemetry_root) / "v2",
            )
            for path in root.glob("*.jsonl")
        ]

    ready_queue.put(append())
    rotate_event.wait(timeout=15)
    day[0] = "2026-12-12"
    rotated_queue.put(append())
    release_event.wait(timeout=15)


def _write_and_hold_shard_locks(snapshot_root: str, telemetry_root: str, ready_queue, release_event) -> None:
    from pallas.product.llm import runtime_debug
    from pallas.product.llm.runtime_debug import append_request_snapshot, append_runtime_trace
    from pallas.product.llm.turn_telemetry import TurnTelemetryWriter

    runtime_debug.runtime_debug_dir = lambda: Path(snapshot_root)
    append_request_snapshot(
        enabled=True,
        request_id="req-crash",
        task="llm_chat",
        system_prompt="system",
        messages=[],
        metadata={},
    )
    append_runtime_trace(request_id="trace-crash", trace={"status": "success"})
    writer = TurnTelemetryWriter(root=Path(telemetry_root), instance_id="active")
    writer.emit({"stage": "ingress", "decision": "proceed", "turn_id": "turn-crash", "ts": 1})
    paths = [
        str(path)
        for root in (
            Path(snapshot_root),
            Path(snapshot_root) / "runtime_traces" / "v2",
            Path(telemetry_root) / "v2",
        )
        for path in root.glob("*.jsonl")
    ]
    with interprocess_file_lock(Path(snapshot_root) / ".shards.lock"):
        with interprocess_file_lock(Path(snapshot_root) / "runtime_traces" / "v2" / ".shards.lock"):
            with interprocess_file_lock(Path(telemetry_root) / "v2" / ".shards.lock"):
                ready_queue.put(paths)
                release_event.wait(timeout=15)


def _prune_in_child(snapshot_root: str, telemetry_root: str, result_queue) -> None:
    result_queue.put(
        prune_llm_observability_files(
            snapshot_root=Path(snapshot_root),
            telemetry_root=Path(telemetry_root),
            today=date(2026, 12, 12),
        )
    )


def _write_telemetry_batch(telemetry_root: str, instance_id: str, count: int) -> None:
    writer = TurnTelemetryWriter(Path(telemetry_root), instance_id=instance_id)
    for index in range(count):
        writer.emit(
            {
                "schema_version": 1,
                "turn_id": f"{instance_id}-{index}",
                "stage": "ingress",
                "decision": "proceed",
            }
        )


def test_retention_keeps_calendar_windows_and_never_touches_legacy_files(tmp_path) -> None:
    snapshot_root = tmp_path / "llm_runtime"
    telemetry_root = tmp_path / "llm_telemetry"
    snapshot_root.mkdir()
    versioned_telemetry_root = telemetry_root / "v2"
    versioned_telemetry_root.mkdir(parents=True)
    files = {
        "stale_snapshot": snapshot_root / "request_snapshots-2026-12-05-v2-host-10-a.jsonl",
        "second_stale_snapshot": snapshot_root / "request_snapshots-2026-12-04-v2-host-11-unleased.jsonl",
        "last_kept_snapshot": snapshot_root / "request_snapshots-2026-12-06-v2-host-10-b.jsonl",
        "today_snapshot": snapshot_root / "request_snapshots-2026-12-12-v2-host-10-c.jsonl",
        "legacy_snapshot": snapshot_root / "request_snapshots.jsonl",
        "trace": snapshot_root / "runtime_traces.jsonl",
        "stale_event": versioned_telemetry_root / "turn_events-2026-11-28-v2-host-10-a.jsonl",
        "second_stale_event": versioned_telemetry_root / "turn_events-2026-11-27-v2-host-11-unleased.jsonl",
        "last_kept_event": versioned_telemetry_root / "turn_events-2026-11-29-v2-host-10-b.jsonl",
        "legacy_event": telemetry_root / "turn_events-2026-11-28-v2-worker-123.jsonl",
        "stale_report": versioned_telemetry_root / "turn_report-2026-11-28-v2.json",
        "legacy_report": telemetry_root / "turn_report-2026-11-28.json",
        "hmac_key": telemetry_root / "hmac.key",
    }
    for name, path in files.items():
        path.write_text(name, encoding="utf-8")
    snapshot_lock = snapshot_root / ".shards.lock"
    telemetry_lock = telemetry_root / ".shards.lock"
    snapshot_lock.touch()
    telemetry_lock.touch()
    lock_inodes = (snapshot_lock.stat().st_ino, telemetry_lock.stat().st_ino)

    result = prune_llm_observability_files(
        snapshot_root=snapshot_root,
        telemetry_root=telemetry_root,
        today=date(2026, 12, 12),
    )

    assert result == {"snapshots": 2, "telemetry": 3, "traces": 0}
    assert not files["stale_snapshot"].exists()
    assert not files["second_stale_snapshot"].exists()
    assert not files["stale_event"].exists()
    assert not files["second_stale_event"].exists()
    assert not files["stale_report"].exists()
    assert (snapshot_lock.stat().st_ino, telemetry_lock.stat().st_ino) == lock_inodes
    for name in (
        "last_kept_snapshot",
        "today_snapshot",
        "legacy_snapshot",
        "trace",
        "last_kept_event",
        "legacy_event",
        "legacy_report",
        "hmac_key",
    ):
        assert files[name].read_text(encoding="utf-8") == name


def test_retention_preserves_every_legacy_v2_prefixed_event_byte(tmp_path) -> None:
    telemetry_root = tmp_path / "llm_telemetry"
    versioned_root = telemetry_root / "v2"
    versioned_root.mkdir(parents=True)
    legacy_names = (
        "turn_events-2026-11-28-v2-123.jsonl",
        "turn_events-2026-11-28-v2-worker-123.jsonl",
        "turn_events-2026-11-28-v2-worker_2-456.jsonl",
        "turn_events-2026-11-28-v2--789.jsonl",
        "turn_events-2026-11-28-v2-worker-123-extra.jsonl",
    )
    legacy_files = {}
    for index, name in enumerate(legacy_names):
        path = telemetry_root / name
        payload = f"legacy-{index}\n".encode() + bytes([index, 255])
        path.write_bytes(payload)
        legacy_files[path] = payload

    stale_versioned = versioned_root / "turn_events-2026-11-28-v2-host-1-shard.jsonl"
    stale_report = versioned_root / "turn_report-2026-11-28-v2.json"
    stale_versioned.write_bytes(b"new-v2-event")
    stale_report.write_bytes(b"new-v2-report")

    result = prune_llm_observability_files(
        snapshot_root=tmp_path / "llm_runtime",
        telemetry_root=telemetry_root,
        today=date(2026, 12, 12),
    )

    assert result == {"snapshots": 0, "telemetry": 2, "traces": 0}
    assert all(path.read_bytes() == payload for path, payload in legacy_files.items())
    assert not stale_versioned.exists()
    assert not stale_report.exists()


@pytest.mark.parametrize("linked_root", ["snapshot", "telemetry", "telemetry_v2", "trace"])
def test_retention_never_follows_symlink_directories(tmp_path, linked_root) -> None:
    snapshot_root = tmp_path / "llm_runtime"
    telemetry_root = tmp_path / "llm_telemetry"
    target = tmp_path / "legacy-target"
    target.mkdir()
    try:
        if linked_root == "snapshot":
            snapshot_root.symlink_to(target, target_is_directory=True)
            victim = target / "request_snapshots-2026-12-01-v2-host-1-a.jsonl"
        elif linked_root == "telemetry":
            telemetry_root.symlink_to(target, target_is_directory=True)
            (target / "v2").mkdir()
            victim = target / "v2" / "turn_events-2026-11-01-v2-host-1-a.jsonl"
        elif linked_root == "trace":
            snapshot_root.mkdir()
            (snapshot_root / "runtime_traces").mkdir()
            (snapshot_root / "runtime_traces" / "v2").symlink_to(target, target_is_directory=True)
            victim = target / "runtime_traces-2026-11-01-v2-host-1-a.jsonl"
        else:
            telemetry_root.mkdir()
            (telemetry_root / "v2").symlink_to(".", target_is_directory=True)
            victim = telemetry_root / "turn_events-2026-11-28-v2-worker-123.jsonl"
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"symlink creation is unavailable: {exc}")
    victim.write_bytes(b"must remain untouched")

    result = prune_llm_observability_files(
        snapshot_root=snapshot_root,
        telemetry_root=telemetry_root,
        today=date(2026, 12, 12),
    )

    assert result == {"snapshots": 0, "telemetry": 0, "traces": 0}
    assert victim.read_bytes() == b"must remain untouched"


@pytest.mark.parametrize("linked_entry", ["shard", "lock"])
def test_trace_retention_never_follows_symlink_files(tmp_path, linked_entry) -> None:
    snapshot_root = tmp_path / "llm_runtime"
    trace_root = snapshot_root / "runtime_traces" / "v2"
    trace_root.mkdir(parents=True)
    target = tmp_path / "target"
    target.write_bytes(b"must remain untouched")
    if linked_entry == "shard":
        victim = trace_root / "runtime_traces-2026-11-01-v2-host-1-a.jsonl"
        victim.symlink_to(target)
    else:
        victim = trace_root / "runtime_traces-2026-11-01-v2-host-1-a.jsonl"
        victim.write_bytes(b"stale")
        (trace_root / ".shards.lock").symlink_to(target)

    result = prune_llm_observability_files(
        snapshot_root=snapshot_root,
        telemetry_root=tmp_path / "llm_telemetry",
        today=date(2026, 12, 12),
    )

    assert result["traces"] == 0
    assert target.read_bytes() == b"must remain untouched"
    assert victim.is_symlink() if linked_entry == "shard" else victim.is_file()


@pytest.mark.parametrize("replaced_root", ["snapshot", "telemetry", "telemetry_v2", "trace"])
def test_retention_skips_when_parent_is_replaced_after_scan(tmp_path, monkeypatch, replaced_root) -> None:
    snapshot_root = tmp_path / "llm_runtime"
    telemetry_root = tmp_path / "llm_telemetry"
    target = tmp_path / "legacy-target"
    target.mkdir()
    if replaced_root == "snapshot":
        parent = snapshot_root
        parent.mkdir()
        replaced_path = parent
        candidate = parent / "request_snapshots-2026-12-01-v2-host-1-a.jsonl"
        kwargs = {"snapshot_root": parent, "telemetry_root": telemetry_root}
        target_parent = target
    elif replaced_root == "telemetry":
        telemetry_root.mkdir()
        parent = telemetry_root / "v2"
        parent.mkdir()
        replaced_path = telemetry_root
        candidate = parent / "turn_events-2026-11-01-v2-host-1-a.jsonl"
        kwargs = {"snapshot_root": snapshot_root, "telemetry_root": telemetry_root}
        target_parent = target / "v2"
        target_parent.mkdir()
    elif replaced_root == "trace":
        snapshot_root.mkdir()
        parent = snapshot_root / "runtime_traces" / "v2"
        parent.mkdir(parents=True)
        replaced_path = parent
        candidate = parent / "runtime_traces-2026-11-01-v2-host-1-a.jsonl"
        kwargs = {"snapshot_root": snapshot_root, "telemetry_root": telemetry_root}
        target_parent = target
    else:
        telemetry_root.mkdir()
        parent = telemetry_root / "v2"
        parent.mkdir()
        replaced_path = parent
        candidate = parent / "turn_events-2026-11-01-v2-host-1-a.jsonl"
        kwargs = {"snapshot_root": snapshot_root, "telemetry_root": telemetry_root}
        target_parent = target
    candidate.write_bytes(b"same inode after replacement")
    legacy_target = target_parent / candidate.name
    try:
        os.link(candidate, legacy_target)
    except OSError as exc:
        pytest.skip(f"hardlinks are unavailable: {exc}")
    displaced = tmp_path / "displaced-parent"
    displaced_candidate = displaced / candidate.relative_to(replaced_path)
    original_lock = runtime_retention.try_interprocess_file_lock
    lock_name = ".shards.lock"
    directory_identity = (parent.stat().st_dev, parent.stat().st_ino)
    replaced = False

    def replace_parent_before_lock(requested_lock_name, **lock_kwargs):
        nonlocal replaced
        locked_directory = os.fstat(lock_kwargs["dir_fd"])
        if (
            not replaced
            and requested_lock_name == lock_name
            and (locked_directory.st_dev, locked_directory.st_ino) == directory_identity
        ):
            replaced = True
            replaced_path.rename(displaced)
            replaced_path.symlink_to(target, target_is_directory=True)
        return original_lock(requested_lock_name, **lock_kwargs)

    monkeypatch.setattr(runtime_retention, "try_interprocess_file_lock", replace_parent_before_lock)

    result = prune_llm_observability_files(**kwargs, today=date(2026, 12, 12))

    assert legacy_target.read_bytes() == b"same inode after replacement"
    assert displaced_candidate.read_bytes() == b"same inode after replacement"
    assert result["snapshots"] == 0
    assert result["telemetry"] == 0
    assert result["traces"] == 0


def test_retention_fails_closed_without_secure_directory_operations(tmp_path, monkeypatch) -> None:
    snapshot_root = tmp_path / "llm_runtime"
    snapshot_root.mkdir()
    stale = snapshot_root / "request_snapshots-2026-12-01-v2-host-1-a.jsonl"
    stale.write_bytes(b"must remain untouched")
    trace_root = snapshot_root / "runtime_traces" / "v2"
    trace_root.mkdir(parents=True)
    stale_trace = trace_root / "runtime_traces-2026-11-01-v2-host-1-a.jsonl"
    stale_trace.write_bytes(b"trace must remain untouched")
    monkeypatch.setattr(runtime_retention, "_supports_secure_directory_ops", lambda: False)
    warnings = []
    monkeypatch.setattr(runtime_retention.logger, "warning", lambda *args: warnings.append(args))

    result = prune_llm_observability_files(
        snapshot_root=snapshot_root,
        telemetry_root=tmp_path / "llm_telemetry",
        today=date(2026, 12, 12),
    )

    assert result == {"snapshots": 0, "telemetry": 0, "traces": 0}
    assert stale.read_bytes() == b"must remain untouched"
    assert stale_trace.read_bytes() == b"trace must remain untouched"
    assert warnings


def test_concurrent_retention_runs_are_serialized_and_idempotent(tmp_path) -> None:
    snapshot_root = tmp_path / "llm_runtime"
    telemetry_root = tmp_path / "llm_telemetry"
    snapshot_root.mkdir()
    telemetry_root.mkdir()
    stale = snapshot_root / "request_snapshots-2026-12-05-v2-host-10-a.jsonl"
    stale.write_text("stale", encoding="utf-8")

    context = multiprocessing.get_context("spawn")
    result_queue = context.Queue()
    processes = [
        context.Process(target=_prune_in_child, args=(str(snapshot_root), str(telemetry_root), result_queue))
        for _ in range(2)
    ]
    for process in processes:
        process.start()
    for process in processes:
        process.join(timeout=10)

    assert [process.exitcode for process in processes] == [0, 0]
    results = [result_queue.get(timeout=2) for _ in processes]
    assert sum(result["snapshots"] for result in results) == 1
    assert not stale.exists()


def test_retention_skips_bad_files_and_continues(tmp_path, monkeypatch) -> None:
    snapshot_root = tmp_path / "llm_runtime"
    telemetry_root = tmp_path / "llm_telemetry"
    snapshot_root.mkdir()
    telemetry_root.mkdir()
    denied = snapshot_root / "request_snapshots-2026-12-01-v2-host-1-a.jsonl"
    stale = snapshot_root / "request_snapshots-2026-12-02-v2-host-1-b.jsonl"
    non_regular = snapshot_root / "request_snapshots-2026-12-03-v2-host-1-c.jsonl"
    denied.write_text("denied", encoding="utf-8")
    stale.write_text("stale", encoding="utf-8")
    non_regular.mkdir()
    snapshot_identity = (snapshot_root.stat().st_dev, snapshot_root.stat().st_ino)

    def deny_one_file(name, directory_fd):
        directory = os.fstat(directory_fd)
        if name == denied.name and (directory.st_dev, directory.st_ino) == snapshot_identity:
            raise PermissionError("unlink denied")
        runtime_retention.os.unlink(name, dir_fd=directory_fd)

    warnings = []
    monkeypatch.setattr(runtime_retention, "_unlink_at", deny_one_file)
    monkeypatch.setattr(runtime_retention.logger, "warning", lambda *args: warnings.append(args))

    result = prune_llm_observability_files(
        snapshot_root=snapshot_root,
        telemetry_root=telemetry_root,
        today=date(2026, 12, 12),
    )

    assert result == {"snapshots": 1, "telemetry": 0, "traces": 0}
    assert denied.read_text(encoding="utf-8") == "denied"
    assert not stale.exists()
    assert non_regular.is_dir()
    assert len(warnings) == 2


def test_retention_lock_error_does_not_block_other_roots(tmp_path, monkeypatch) -> None:
    snapshot_root = tmp_path / "llm_runtime"
    telemetry_root = tmp_path / "llm_telemetry"
    snapshot_root.mkdir()
    (telemetry_root / "v2").mkdir(parents=True)
    stale_snapshot = snapshot_root / "request_snapshots-2026-12-01-v2-host-1-a.jsonl"
    stale_event = telemetry_root / "v2" / "turn_events-2026-11-01-v2-host-1-a.jsonl"
    stale_snapshot.write_text("snapshot", encoding="utf-8")
    stale_event.write_text("event", encoding="utf-8")
    original_lock = runtime_retention.try_interprocess_file_lock
    snapshot_identity = (snapshot_root.stat().st_dev, snapshot_root.stat().st_ino)

    def deny_snapshot_lock(lock_name, **kwargs):
        directory = os.fstat(kwargs["dir_fd"])
        if lock_name == ".shards.lock" and (directory.st_dev, directory.st_ino) == snapshot_identity:
            raise PermissionError("lock denied")
        return original_lock(lock_name, **kwargs)

    monkeypatch.setattr(runtime_retention, "try_interprocess_file_lock", deny_snapshot_lock)
    warnings = []
    monkeypatch.setattr(runtime_retention.logger, "warning", lambda *args: warnings.append(args))

    result = prune_llm_observability_files(
        snapshot_root=snapshot_root,
        telemetry_root=telemetry_root,
        today=date(2026, 12, 12),
    )

    assert result == {"snapshots": 0, "telemetry": 1, "traces": 0}
    assert stale_snapshot.is_file()
    assert not stale_event.exists()
    assert warnings


def test_retention_reaps_idle_shards_and_live_writer_rotates_after_midnight(tmp_path) -> None:
    snapshot_root = tmp_path / "llm_runtime"
    telemetry_root = tmp_path / "llm_telemetry"
    snapshot_root.mkdir()
    telemetry_root.mkdir()

    context = multiprocessing.get_context("spawn")
    ready_queue = context.Queue()
    rotated_queue = context.Queue()
    rotate_event = context.Event()
    release_event = context.Event()
    process = context.Process(
        target=_write_idle_shards,
        args=(str(snapshot_root), str(telemetry_root), ready_queue, rotate_event, rotated_queue, release_event),
    )
    process.start()
    try:
        stale_paths = [Path(path) for path in ready_queue.get(timeout=10)]
        assert len(stale_paths) == 3

        result = prune_llm_observability_files(
            snapshot_root=snapshot_root,
            telemetry_root=telemetry_root,
            today=date(2026, 12, 12),
        )

        assert result == {"snapshots": 1, "telemetry": 1, "traces": 1}
        assert all(not path.exists() for path in stale_paths)
        assert process.is_alive()
        rotate_event.set()
        rotated_paths = [Path(path) for path in rotated_queue.get(timeout=10)]
        assert len(rotated_paths) == 3
        assert all(path.exists() for path in rotated_paths)
        assert all("2026-12-12" in path.name for path in rotated_paths)
    finally:
        release_event.set()
        process.join(timeout=10)

    assert process.exitcode == 0


def test_retention_reaps_shards_after_crashed_writer_releases_stable_locks(tmp_path) -> None:
    snapshot_root = tmp_path / "llm_runtime"
    telemetry_root = tmp_path / "llm_telemetry"
    snapshot_root.mkdir()
    telemetry_root.mkdir()

    context = multiprocessing.get_context("spawn")
    ready_queue = context.Queue()
    release_event = context.Event()
    process = context.Process(
        target=_write_and_hold_shard_locks,
        args=(str(snapshot_root), str(telemetry_root), ready_queue, release_event),
    )
    process.start()
    try:
        active_paths = [Path(path) for path in ready_queue.get(timeout=10)]
        process.terminate()
        process.join(timeout=10)

        assert process.exitcode is not None
        assert process.exitcode != 0
        lock_paths = [snapshot_root / ".shards.lock", telemetry_root / "v2" / ".shards.lock"]
        lock_inodes = [path.stat().st_ino for path in lock_paths]

        result = prune_llm_observability_files(
            snapshot_root=snapshot_root,
            telemetry_root=telemetry_root,
            today=date.today() + timedelta(days=30),
        )

        assert result == {"snapshots": 1, "telemetry": 1, "traces": 1}
        assert all(not path.exists() for path in active_paths)
        assert all(path.is_file() for path in lock_paths)
        assert [path.stat().st_ino for path in lock_paths] == lock_inodes
    finally:
        if process.is_alive():
            process.terminate()
        process.join(timeout=10)


def test_writer_skips_lock_held_by_another_process_without_blocking(tmp_path, monkeypatch) -> None:
    from pallas.product.llm import runtime_debug

    snapshot_root = tmp_path / "llm_runtime"
    telemetry_root = tmp_path / "llm_telemetry"
    snapshot_root.mkdir()
    telemetry_root.mkdir()
    monkeypatch.setattr(runtime_debug, "runtime_debug_dir", lambda: snapshot_root)
    context = multiprocessing.get_context("spawn")
    ready_queue = context.Queue()
    release_event = context.Event()
    process = context.Process(
        target=_write_and_hold_shard_locks,
        args=(str(snapshot_root), str(telemetry_root), ready_queue, release_event),
    )
    process.start()
    thread = None
    try:
        active_paths = [Path(path) for path in ready_queue.get(timeout=10)]
        before = {path: path.read_bytes() for path in active_paths}
        writer = TurnTelemetryWriter(telemetry_root, instance_id="contended")
        warnings = []
        monkeypatch.setattr(writer, "_log_failure", lambda: warnings.append("telemetry"))
        monkeypatch.setattr(
            runtime_debug,
            "log_rate_limited",
            lambda _logger, _level, key, *_args, **_kwargs: warnings.append(key),
        )
        completed = threading.Event()

        def append_while_locked() -> None:
            runtime_debug.append_request_snapshot(
                enabled=True,
                request_id="contended-snapshot",
                task="llm_chat",
                system_prompt="private",
                messages=[],
                metadata={},
            )
            runtime_debug.append_runtime_trace(request_id="contended-trace", trace={"status": "success"})
            writer.emit({"stage": "ingress", "decision": "proceed", "turn_id": "contended"})
            completed.set()

        thread = threading.Thread(target=append_while_locked, daemon=True)
        thread.start()
        returned_while_locked = completed.wait(timeout=1)
        assert returned_while_locked
        assert warnings == [
            "llm_runtime_debug_snapshot",
            "llm_runtime_debug_trace",
            "telemetry",
        ]
        assert {path: path.read_bytes() for path in active_paths} == before
    finally:
        release_event.set()
        process.join(timeout=10)
        if thread is not None:
            thread.join(timeout=3)

    assert process.exitcode == 0


def test_retention_skips_a_shard_changed_after_enumeration(tmp_path, monkeypatch) -> None:
    from contextlib import contextmanager

    telemetry_root = tmp_path / "llm_telemetry"
    versioned_root = telemetry_root / "v2"
    versioned_root.mkdir(parents=True)
    candidate = versioned_root / "turn_events-2026-11-01-v2-host-1-shard.jsonl"
    candidate.write_bytes(b"before")
    original_lock = runtime_retention.try_interprocess_file_lock

    directory_identity = (versioned_root.stat().st_dev, versioned_root.stat().st_ino)

    @contextmanager
    def append_before_shard_lock(lock_name, **lock_kwargs):
        directory = os.fstat(lock_kwargs["dir_fd"])
        if lock_name == ".shards.lock" and (directory.st_dev, directory.st_ino) == directory_identity:
            candidate.write_bytes(b"before plus concurrent append")
        with original_lock(lock_name, **lock_kwargs) as acquired:
            yield acquired

    monkeypatch.setattr(runtime_retention, "try_interprocess_file_lock", append_before_shard_lock)
    result = prune_llm_observability_files(
        snapshot_root=tmp_path / "missing-runtime",
        telemetry_root=telemetry_root,
        today=date(2026, 12, 12),
    )

    assert result["telemetry"] == 0
    assert candidate.read_bytes() == b"before plus concurrent append"
    assert (versioned_root / ".shards.lock").is_file()


def test_report_reads_legacy_and_versioned_shards_after_cross_process_writes(tmp_path) -> None:
    from pallas.product.llm.turn_telemetry import _day_key

    telemetry_root = tmp_path / "llm_telemetry"
    day_key = _day_key()
    legacy = telemetry_root / f"turn_events-{day_key}-legacy-host.jsonl"
    legacy.parent.mkdir(parents=True)
    legacy.write_text(
        json.dumps({"schema_version": 1, "turn_id": "legacy-turn", "stage": "ingress", "decision": "proceed"})
        + "\n",
        encoding="utf-8",
    )
    context = multiprocessing.get_context("spawn")
    processes = [
        context.Process(
            target=_write_telemetry_batch,
            args=(str(telemetry_root), f"worker-{worker}", 12),
        )
        for worker in range(3)
    ]
    for process in processes:
        process.start()
    for process in processes:
        process.join(timeout=15)

    assert [process.exitcode for process in processes] == [0, 0, 0]
    report = TurnTelemetryWriter(telemetry_root, instance_id="reader").report(day_key)

    assert report["funnel"]["turns"] == 37
    assert (telemetry_root / "v2" / f"turn_report-{day_key}-v2.json").is_file()


def test_retention_scheduler_runs_without_events_and_contains_failures(monkeypatch) -> None:
    from pallas.product.llm import runtime_retention_scheduler as scheduler_module

    class FakeScheduler:
        job = None
        get_calls = 0
        remove_calls = 0
        add_calls = 0

        def get_job(self, _job_id):
            self.get_calls += 1
            return self.job

        def add_job(self, callback, **kwargs):
            self.add_calls += 1
            self.job = {"callback": callback, **kwargs}

        def remove_job(self, _job_id):
            self.remove_calls += 1
            self.job = None

    scheduler = FakeScheduler()
    monkeypatch.setattr(scheduler_module, "scheduler", scheduler)
    monkeypatch.setattr(scheduler_module, "should_run_llm_observability_retention", lambda: True)
    asyncio.run(scheduler_module.start_llm_observability_retention_job())

    assert scheduler.job["trigger"] == "interval"
    assert scheduler.job["hours"] == 6
    assert scheduler.job["max_instances"] == 1
    assert scheduler.job["coalesce"] is True
    assert scheduler.job["callback"] is scheduler_module.run_llm_observability_retention_round
    assert scheduler.get_calls == 0
    assert scheduler.remove_calls == 0
    assert scheduler.add_calls == 1

    scheduler.job = {"existing": True}
    asyncio.run(scheduler_module.start_llm_observability_retention_job())
    assert scheduler.get_calls == 0
    assert scheduler.remove_calls == 0
    assert scheduler.add_calls == 2
    assert scheduler.job["replace_existing"] is True

    failures = []

    def fail_pruning():
        raise OSError("unavailable")

    monkeypatch.setattr(scheduler_module, "prune_llm_observability_files", fail_pruning)
    monkeypatch.setattr(scheduler_module.logger, "exception", lambda message: failures.append(message))
    asyncio.run(scheduler_module.run_llm_observability_retention_round())

    assert failures == ["LLM observability retention failed; chat behavior is unchanged"]


def test_real_startup_hook_contains_scheduler_add_failure(monkeypatch) -> None:
    from pallas.product.llm import runtime_retention_scheduler as scheduler_module

    hooks = []
    messages = []

    class FakeDriver:
        def on_startup(self, callback):
            hooks.append(callback)
            return callback

    class FakeScheduler:
        def get_job(self, _job_id):
            return None

        def add_job(self, *_args, **_kwargs):
            raise OSError("scheduler unavailable")

    monkeypatch.setattr(scheduler_module, "_LIFECYCLE_BOUND", False)
    monkeypatch.setattr(scheduler_module, "is_sharded_worker", lambda: False)
    monkeypatch.setattr(scheduler_module, "get_driver", FakeDriver)
    monkeypatch.setattr(scheduler_module, "scheduler", FakeScheduler())
    monkeypatch.setattr(
        scheduler_module.logger,
        "warning",
        lambda message, *args: messages.append((message, args)),
    )

    scheduler_module.bind_llm_observability_retention_lifecycle()
    assert len(hooks) == 1
    asyncio.run(hooks[0]())
    assert messages
    assert "chat behavior is unchanged" in messages[0][0]

from __future__ import annotations

import os
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta

import pytest

from pallas.core.foundation.fs_lock import interprocess_file_lock
from pallas.product.llm import runtime_retention as retention

TODAY = date(2026, 6, 22)

pytestmark = pytest.mark.skipif(
    not retention._supports_secure_directory_ops(), reason="requires secure directory operations"
)


def set_age(path, days):
    timestamp = datetime.combine(TODAY - timedelta(days=days), time(12)).timestamp()
    os.utime(path, (timestamp, timestamp))


@pytest.mark.parametrize(("snapshot_age", "trace_age", "removed"), [(8, 15, 1), (6, 13, 0)])
def test_legacy_retention_uses_mtime_and_preserves_counts(tmp_path, snapshot_age, trace_age, removed):
    snapshot = tmp_path / "request_snapshots.jsonl"
    trace = tmp_path / "runtime_traces.jsonl"
    unrelated = tmp_path / "runtime_traces.jsonl.bak"
    for path, age in ((snapshot, snapshot_age), (trace, trace_age), (unrelated, 30)):
        path.write_text("{}\n")
        set_age(path, age)

    result = retention.prune_llm_observability_files(snapshot_root=tmp_path, today=TODAY)

    assert result == {"snapshots": removed, "telemetry": 0, "traces": removed}
    assert snapshot.exists() is (removed == 0)
    assert trace.exists() is (removed == 0)
    assert unrelated.is_file()


def test_legacy_retention_keeps_symlinks_and_directories(tmp_path):
    target = tmp_path / "other.jsonl"
    target.write_text("{}\n")
    set_age(target, 30)
    snapshot = tmp_path / "request_snapshots.jsonl"
    snapshot.symlink_to(target)
    trace = tmp_path / "runtime_traces.jsonl"
    trace.mkdir()
    set_age(trace, 30)

    assert retention.prune_llm_observability_files(snapshot_root=tmp_path, today=TODAY) == {
        "snapshots": 0,
        "telemetry": 0,
        "traces": 0,
    }
    assert snapshot.is_symlink()
    assert target.is_file()
    assert trace.is_dir()


def test_legacy_retention_skips_held_writer_lock(tmp_path):
    snapshot = tmp_path / "request_snapshots.jsonl"
    snapshot.write_text("{}\n")
    set_age(snapshot, 30)

    with interprocess_file_lock(tmp_path / ".shards.lock"):
        assert retention.prune_llm_observability_files(snapshot_root=tmp_path, today=TODAY)["snapshots"] == 0

    assert snapshot.is_file()
    assert retention.prune_llm_observability_files(snapshot_root=tmp_path, today=TODAY)["snapshots"] == 1


def test_legacy_retention_rechecks_signature_under_lock(tmp_path, monkeypatch):
    trace = tmp_path / "runtime_traces.jsonl"
    trace.write_text("{}\n")
    set_age(trace, 30)
    original_lock = retention.try_interprocess_file_lock

    @contextmanager
    def change_before_recheck(*args, **kwargs):
        with original_lock(*args, **kwargs) as acquired:
            assert acquired
            with trace.open("a") as stream:
                stream.write("{}\n")
            set_age(trace, 30)
            yield acquired

    monkeypatch.setattr(retention, "try_interprocess_file_lock", change_before_recheck)

    assert retention.prune_llm_observability_files(snapshot_root=tmp_path, today=TODAY)["traces"] == 0
    assert trace.read_text() == "{}\n{}\n"

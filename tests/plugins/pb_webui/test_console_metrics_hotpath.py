from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from packages.pb_webui import console_live_stats as live
from packages.pb_webui import console_metrics_runtime as metrics
from packages.repeater import opportunity_trace as trace
from pallas.core.foundation.config import repo_settings as settings


@pytest.mark.parametrize(
    ("key", "counter"), [("api_call_buckets", "apis"), ("msg_traffic_buckets", "received"), ("matcher_hist", "plugins")]
)
def test_history_tail_fast_path_rotation_and_rollback(monkeypatch, key, counter):
    row = {}
    at = metrics._hist_bucket_start_local(1_767_260_000, 60)
    now = at
    monkeypatch.setattr(metrics, "_API_HIST_MAX_BUCKETS", 3)
    monkeypatch.setattr(metrics, "_API_HIST_BUCKET_SEC", 60)
    monkeypatch.setattr(
        metrics, "time", SimpleNamespace(time=lambda: now, localtime=time.localtime, mktime=time.mktime)
    )
    monkeypatch.setattr(metrics, "_plugin_run_bot_bucket", lambda sid: row)

    def bump():
        if key == "api_call_buckets":
            metrics._api_call_history_bump(row, "help")
        elif key == "msg_traffic_buckets":
            metrics._msg_traffic_history_bump(row, recv_delta=1)
        else:
            metrics._matcher_hist_bump("42", "help", False)

    now = at - 120
    bump()
    now = at
    bump()
    with monkeypatch.context() as hot_path:
        hot_path.setattr(metrics, "history_is_ordered", lambda _: pytest.fail("same-bucket update scanned history"))
        bump()
    assert row[key][-1][counter] in (2, {"help": 2})

    now = at + 60
    bump()
    assert [bucket["at"] for bucket in row[key]] == [at, at + 60]
    sealed = row[key][0]
    row[key][:] = [row[key][1], None, {"at": "bad"}, row[key][0]]
    now = at
    bump()
    assert [bucket["at"] for bucket in row[key]] == [at, at + 60]
    assert row[key][0][counter] in (3, {"help": 3})
    assert sealed[counter] in (2, {"help": 2})

    now = at + 120
    bump()
    now = at + 180
    bump()
    now = at
    bump()
    assert [bucket["at"] for bucket in row[key]] == [at, at + 120, at + 180]


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="requires time.tzset")
def test_bucket_cache_keeps_historical_local_alignment(monkeypatch):
    def original_bucket(ts, width):
        local = time.localtime(ts)
        midnight = int(time.mktime((*local[:3], 0, 0, 0, *local[6:])))
        return ts - (ts - midnight) % width

    conversions = []
    monkeypatch.setattr(
        metrics,
        "time",
        SimpleNamespace(
            localtime=lambda ts: conversions.append("localtime") or time.localtime(ts),
            mktime=lambda parts: conversions.append("mktime") or time.mktime(parts),
        ),
    )
    try:
        with monkeypatch.context() as zone:
            zone.setenv("TZ", "EST5EDT,M3.2.0/2,M11.1.0/2")
            time.tzset()
            transitions = (
                datetime(2026, 3, 8, 7, tzinfo=UTC),
                datetime(2026, 11, 1, 6, tzinfo=UTC),
                datetime(2026, 11, 2, 5, tzinfo=UTC),
            )
            for transition in transitions:
                at = int(transition.timestamp())
                for delta in (*range(-110, 111, 5), -18, 33, -110):
                    assert metrics._hist_bucket_start_local(at + delta, 97) == original_bucket(at + delta, 97)

            at += 3100
            expected = metrics._hist_bucket_start_local(at, 60)
            conversions.clear()
            assert metrics._hist_bucket_start_local(at + 1, 60) == expected
            assert conversions == []
    finally:
        time.tzset()


def test_message_snapshot_shares_sealed_history_and_isolates_tail():
    msg = {
        "api_call_buckets": [None, {"at": 60, "apis": {"help": 1}}, {"at": 120, "apis": {"help": 1}}],
        "msg_traffic_buckets": [None, {"at": 60, "received": 1}, {"at": 120, "received": 1}],
    }
    row = metrics._msg_stats_from_snapshot(msg, today="2026-01-01")
    snapshot = metrics._msg_stats_for_snapshot(row)
    for key in msg:
        assert len(snapshot[key]) == 2
        assert snapshot[key][0] is row[key][0]
    row["api_call_buckets"][-1]["apis"]["help"] += 1
    row["msg_traffic_buckets"][-1]["received"] += 1
    assert snapshot["api_call_buckets"][-1]["apis"] == {"help": 1}
    assert snapshot["msg_traffic_buckets"][-1]["received"] == 1


def test_live_stats_reuses_signature_and_merges_external_write(tmp_path, monkeypatch):
    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    path = live.live_stats_path()
    reads = []
    read = live._read_raw
    monkeypatch.setattr(live, "_read_raw", lambda: reads.append(path) or read())
    assert live.write_bots_sync({"42": {"msg": {"sent": 1}}})
    assert not live.write_bots_sync({"42": {"msg": {"sent": 1}}})
    assert reads == []

    hist = [{"at": 60, "plugins": {"help": 1}}]
    external = path.with_suffix(".external")
    external.write_text(json.dumps({"bots": {"42": {"matcher_hist": hist}, "43": {"msg": {"sent": 4}}}}))
    external.replace(path)
    assert live.write_bots_sync({"42": {"msg": {"sent": 2}}}, preserve_matcher_hist=True)
    assert not live.write_bots_sync({"42": {"msg": {"sent": 2}}}, preserve_matcher_hist=True)
    assert reads == [path]
    assert json.loads(path.read_text())["bots"] == {
        "42": {"matcher_hist": hist, "msg": {"sent": 2}},
        "43": {"msg": {"sent": 4}},
    }


def test_live_stats_cleans_only_stale_dead_pid_temps(tmp_path, monkeypatch):
    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    from pallas.console.cli import process_util

    monkeypatch.setattr(process_util, "pid_alive", lambda pid: pid == 2)
    live.clear_live_stats_cache()
    path = live.live_stats_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    pids = ("1", "2", "3", str(os.getpid()), "invalid")
    files = [path.with_name(f"{path.stem}.{pid}.tmp") for pid in pids]
    for file in files:
        file.touch()
    past = time.time() - 120
    for file in (*files[:2], *files[3:]):
        os.utime(file, (past, past))
    live.write_bots_sync({})
    assert [file.exists() for file in files] == [False, True, True, True, True]


def test_opportunity_trace_appends_until_high_water_and_rechecks_external_revision(tmp_path, monkeypatch):
    path = tmp_path / "trace.jsonl"
    monkeypatch.setattr(trace, "repeater_opportunity_trace_path", lambda: path)
    monkeypatch.setattr(trace, "_MAX_LINES", 3)
    monkeypatch.setattr(trace, "_COMPACT_HIGH_WATER", 5)
    modes = []
    original_open = Path.open

    def record_open(self, mode="r", *args, **kwargs):
        if self == path:
            modes.append(mode)
        return original_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", record_open)
    for i in range(5):
        assert trace.append_repeater_opportunity_trace({"i": i})
        if i == 0:
            inode = path.stat().st_ino
        assert path.stat().st_ino == inode
    assert modes == ["a"] * 5
    assert trace.append_repeater_opportunity_trace({"i": 5})
    assert [row["i"] for row in trace.read_recent_repeater_opportunity_trace()] == [3, 4, 5]

    with path.open("a") as handle:
        handle.write('{"i": 6}\n{"i": 7}\n')
    modes.clear()
    assert trace.append_repeater_opportunity_trace({"i": 8})
    assert modes == ["rb", "r"]
    assert [row["i"] for row in trace.read_recent_repeater_opportunity_trace()] == [6, 7, 8]

    monkeypatch.setattr(trace, "_trace_state_line_count", None)
    modes.clear()
    assert trace.append_repeater_opportunity_trace({"i": 9})
    assert modes == ["rb", "a"]


def test_repo_settings_revision_ttl_and_clear(monkeypatch):
    now = 0.0
    reads = []
    monkeypatch.setattr(settings, "time", SimpleNamespace(monotonic=lambda: now), raising=False)
    monkeypatch.setattr(settings, "repo_settings_disk_revision", lambda: reads.append(1) or ((len(reads), 0),))
    monkeypatch.setattr(settings, "_load_pallas_toml_upper", dict)
    monkeypatch.setattr(settings, "_load_legacy_dotenv_upper", dict)
    monkeypatch.setattr(settings, "_load_webui_json_upper", lambda: {"COUNT": str(len(reads))})
    settings.clear_merged_repo_settings_cache()

    async def check():
        nonlocal now
        assert settings.runtime_settings_revision() == ((1, 0),)
        snapshot = settings.merged_repo_settings_upper()
        assert snapshot == {"COUNT": "1"}
        await asyncio.sleep(0)
        now = 0.49
        assert settings.runtime_settings_revision() == ((1, 0),)
        assert settings.merged_repo_settings_upper() is snapshot
        now = 0.5
        assert settings.runtime_settings_revision() == ((2, 0),)
        assert settings.merged_repo_settings_upper() == {"COUNT": "2"}
        settings.clear_merged_repo_settings_cache()
        assert settings.runtime_settings_revision() == ((3, 0),)
        assert settings.merged_repo_settings_upper() == {"COUNT": "3"}

    try:
        asyncio.run(check())
        assert settings.runtime_settings_revision() == ((4, 0),)
        assert settings.runtime_settings_revision() == ((5, 0),)
    finally:
        settings.clear_merged_repo_settings_cache()

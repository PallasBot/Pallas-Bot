from __future__ import annotations

import packages.pb_webui.extended_api as ext
from packages.pb_webui import daily_stats_store


def test_collect_flush_entries_uses_local_stats() -> None:
    ext._MSG_STATS.clear()
    ext._PLUGIN_RUN_STATS.clear()
    ext._CONSOLE_CAL_DAY.clear()

    ext._MSG_STATS["333"] = {
        "day_received": 7,
        "day_sent": 1,
        "day_key": "2026-05-24",
    }
    ext._PLUGIN_RUN_STATS["333"] = {
        "day_key": "2026-05-24",
        "by_plugin": {"like": {"day_runs": 3}},
    }
    ext._CONSOLE_CAL_DAY["333"] = "2026-05-24"

    entries = ext._collect_console_daily_flush_entries("2026-05-24")
    by_sid = {sid: (day, dr, ds, mr) for day, sid, dr, ds, mr, _api in entries}

    assert set(by_sid) == {"333"}
    assert by_sid["333"] == ("2026-05-24", 7, 1, 3)


def test_daily_stats_store_skips_rewrite_when_batch_is_unchanged(tmp_path, monkeypatch) -> None:
    stats = tmp_path / "console_daily_stats.json"
    monkeypatch.setattr(daily_stats_store, "stats_file_path", lambda: stats)

    daily_stats_store.write_batch_day_totals([("2026-05-24", "111", 40, 2, 5)])
    first = stats.read_text(encoding="utf-8")

    daily_stats_store.write_batch_day_totals([("2026-05-24", "111", 40, 2, 5)])
    second = stats.read_text(encoding="utf-8")

    assert first == second

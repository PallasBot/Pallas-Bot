def test_repeated_active_groups_flush_reuses_only_verified_disk_state(tmp_path, monkeypatch, webui_modules):
    from packages.pb_webui import active_groups_store as store

    path = tmp_path / "active_groups.json"
    monkeypatch.setattr(store, "stats_file_path", lambda: path)
    original_read = store._read_raw
    reads = 0

    def count_reads():
        nonlocal reads
        reads += 1
        return original_read()

    monkeypatch.setattr(store, "_read_raw", count_reads)
    day = "2026-12-30"
    entries = [(day, "42", {12})]
    store.write_batch_day_groups(entries)
    store.write_batch_day_groups(entries)
    reads_before_repeat = reads
    store.write_batch_day_groups([(day, "42", {"12"})])
    assert reads == reads_before_repeat

    replacement = tmp_path / "replacement.json"
    replacement.write_text('{"v":1,"by_day":{"2026-12-30":{"42":["34"]}}}', encoding="utf-8")
    replacement.replace(path)
    store.write_batch_day_groups(entries)
    assert reads == reads_before_repeat + 1
    assert store.load_day_groups(day=day) == {"42": ["12", "34"]}

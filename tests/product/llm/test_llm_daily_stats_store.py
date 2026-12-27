def test_daily_snapshot_reuse_and_external_replace(tmp_path, monkeypatch):
    from pallas.product.llm import llm_daily_stats_store as store

    path = tmp_path / "daily.json"
    monkeypatch.setattr(store, "stats_file_path", lambda: path)
    day = "2026-12-28"
    snapshot = {"tokens": {"total": 3}}
    store.write_day_side(day, "bot", snapshot)
    snapshot["tokens"]["total"] = 5
    rows = store.load_range(start_day=day, end_day=day)[0]
    assert rows[0]["bot"]["tokens"]["total"] == 3
    rows[0]["bot"]["tokens"].clear()
    with monkeypatch.context() as patch:
        patch.setattr(type(path), "read_text", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError()))
        store.write_day_side(day, "ai", {"source": "ai"})
    assert store.load_range(start_day=day, end_day=day)[0][0]["bot"]["tokens"]["total"] == 3
    replacement = tmp_path / "new"
    replacement.write_text('{"by_day":{}}')
    replacement.replace(path)
    assert not store.load_range(start_day=day, end_day=day)[0]

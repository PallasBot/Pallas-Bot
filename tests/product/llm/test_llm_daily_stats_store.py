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


def test_concurrent_rag_flush_preserves_newer_snapshot(tmp_path, monkeypatch):
    import json
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from pallas.product.llm import llm_daily_stats_store, rag_metrics

    path = tmp_path / "rag.json"
    monkeypatch.setattr(rag_metrics, "stats_file_path", lambda: path)
    monkeypatch.setattr(llm_daily_stats_store, "stats_file_path", lambda: tmp_path / "daily.json")
    started, resume = threading.Event(), threading.Event()
    write = type(path).write_text

    def pause_first(file, data, **kwargs):
        if not started.is_set():
            started.set()
            assert resume.wait(5)
        return write(file, data, **kwargs)

    monkeypatch.setattr(type(path), "write_text", pause_first)
    rag_metrics.clear_llm_rag_metrics_for_tests()
    try:
        rag_metrics.record_rag_query_result(hit=True)
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(rag_metrics.flush_rag_stats_sync)
            assert started.wait(5)
            rag_metrics.record_rag_query_result(hit=True)
            second = pool.submit(rag_metrics.flush_rag_stats_sync)
            try:
                second.result(timeout=0.2)
            except TimeoutError:
                pass
            resume.set()
            first.result()
            second.result()
        assert json.loads(path.read_text())["hit_count"] == 2
    finally:
        rag_metrics.clear_llm_rag_metrics_for_tests()


def test_merged_reply_quality_uses_counts_across_restarts():
    from pallas.product.llm.llm_daily_stats_store import merge_side_snapshot

    existing = {"totals": {"reply_evaluated": 4, "reply_trimmed": 2, "reply_retried": 2}}
    incoming = {"totals": {"reply_evaluated": 5, "reply_retry_failed": 1, "reply_quality_silent": 1}}
    merged = merge_side_snapshot(existing, incoming)
    assert merged["reply_quality"] == {
        "trim_rate": 0.4,
        "retry_rate": 0.4,
        "retry_failure_rate": 0.5,
        "silence_rate": 0.2,
    }

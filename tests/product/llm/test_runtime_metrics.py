from __future__ import annotations

from pallas.product.llm import runtime_metrics


def test_collect_runtime_metrics_aggregates_snapshots_and_errors(monkeypatch) -> None:
    from pallas.product.llm import memory_rag_metrics, provider_request_metrics, rag_metrics, token_metrics

    calls: list[str] = []
    monkeypatch.setattr(token_metrics, "flush_stats_sync", lambda: calls.append("token_flush"))
    monkeypatch.setattr(
        token_metrics,
        "llm_token_metrics_snapshot",
        lambda *, include_persisted=True: calls.append(f"token_snapshot:{include_persisted}") or {"total_tokens": 9},
    )
    monkeypatch.setattr(provider_request_metrics, "flush_provider_request_stats_sync", lambda: None)
    monkeypatch.setattr(
        provider_request_metrics,
        "llm_provider_request_metrics_snapshot",
        lambda *, include_persisted=True: {"provider_stats": {"p": 1}},
    )
    monkeypatch.setattr(rag_metrics, "flush_rag_stats_sync", lambda: None)
    monkeypatch.setattr(rag_metrics, "llm_rag_metrics_snapshot", lambda *, include_persisted=True: {"hit_count": 2})
    monkeypatch.setattr(memory_rag_metrics, "flush_memory_rag_stats_sync", lambda: None)
    monkeypatch.setattr(
        memory_rag_metrics,
        "llm_memory_rag_metrics_snapshot",
        lambda *, include_persisted=True: (_ for _ in ()).throw(RuntimeError("broken")),
    )

    snap = runtime_metrics.collect_runtime_metrics(
        task_snapshot={"day_key": "2026-01-01"},
        include_persisted=True,
        flush=True,
    )

    assert snap.task == {"day_key": "2026-01-01"}
    assert snap.token == {"total_tokens": 9}
    assert snap.provider_request == {"provider_stats": {"p": 1}}
    assert snap.rag == {"hit_count": 2}
    assert snap.memory_rag == {}
    assert snap.errors["memory_rag"] == "broken"
    assert calls == ["token_flush", "token_snapshot:True"]


def test_flush_runtime_metrics_continues_after_failure(monkeypatch) -> None:
    from pallas.product.llm import (
        memory_rag_metrics,
        provider_request_metrics,
        rag_metrics,
        task_metrics,
        token_metrics,
    )

    calls: list[str] = []
    monkeypatch.setattr(task_metrics, "flush_stats_sync", lambda: (_ for _ in ()).throw(RuntimeError("task fail")))
    monkeypatch.setattr(token_metrics, "flush_stats_sync", lambda: calls.append("token"))
    monkeypatch.setattr(provider_request_metrics, "flush_provider_request_stats_sync", lambda: calls.append("provider"))
    monkeypatch.setattr(rag_metrics, "flush_rag_stats_sync", lambda: calls.append("rag"))
    monkeypatch.setattr(memory_rag_metrics, "flush_memory_rag_stats_sync", lambda: calls.append("memory_rag"))

    errors = runtime_metrics.flush_runtime_metrics()

    assert errors == {"task": "task fail"}
    assert calls == ["token", "provider", "rag", "memory_rag"]

    calls.clear()
    errors = runtime_metrics.flush_runtime_metrics(include_provider_request=False, include_memory_rag=False)
    assert errors == {"task": "task fail"}
    assert calls == ["token", "rag"]

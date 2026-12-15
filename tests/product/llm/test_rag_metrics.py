"""RAG 查询级命中计量。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pallas.product.llm.rag_metrics import (
    clear_llm_rag_metrics_for_tests,
    llm_rag_metrics_snapshot,
    record_rag_query_result,
)

if TYPE_CHECKING:
    import pytest


def test_record_rag_query_hit_and_miss() -> None:
    clear_llm_rag_metrics_for_tests()
    record_rag_query_result(hit=True, documents=[("清空会话", "pallas.bot_faq"), ("多轮记忆", "pallas.bot_faq")])
    record_rag_query_result(hit=False)
    snap = llm_rag_metrics_snapshot(include_persisted=False)
    assert snap["hit_count"] == 1
    assert snap["miss_count"] == 1
    assert snap["skip_count"] == 0
    assert snap["hit_rate"] == 50.0
    assert snap["by_document"]["清空会话"] == 1
    assert snap["by_document"]["多轮记忆"] == 1
    assert snap["by_source"]["pallas.bot_faq"] == 2


def test_record_rag_skip_not_in_hit_rate() -> None:
    from pallas.product.llm.rag_metrics import record_rag_skip

    clear_llm_rag_metrics_for_tests()
    record_rag_skip()
    record_rag_skip()
    record_rag_query_result(hit=True, documents=[("A", "s")])
    snap = llm_rag_metrics_snapshot(include_persisted=False)
    assert snap["skip_count"] == 2
    assert snap["hit_count"] == 1
    assert snap["miss_count"] == 0
    assert snap["hit_rate"] == 100.0


def test_rag_flush_does_not_double_count(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm import rag_metrics as rm

    clear_llm_rag_metrics_for_tests()
    path = tmp_path / "llm_rag_stats.json"
    monkeypatch.setattr(rm, "stats_file_path", lambda: path)

    record_rag_query_result(hit=True, documents=[("doc", "src")])
    record_rag_query_result(hit=False)
    rm.flush_rag_stats_sync()
    rm.flush_rag_stats_sync()
    snap = llm_rag_metrics_snapshot(include_persisted=True)
    assert snap["hit_count"] == 1
    assert snap["miss_count"] == 1
    assert snap["by_document"]["doc"] == 1

import pytest

from pallas.product.llm.tools import result_store as store


@pytest.fixture(autouse=True)
def isolated_results():
    store.clear_tool_results_for_tests()
    yield
    store.clear_tool_results_for_tests()


def test_keyword_offsets_refer_to_unfolded_text():
    record = store.store_tool_result(1, 2, 3, "demo", {"text": "ß" * 100 + " TARGET"})
    assert record is not None
    match = store.read_stored_tool_result(1, 2, 3, record.result_id, keyword="target")["result"]["matches"][0]
    assert match["offset"] == record.text.index("TARGET")
    assert "TARGET" in match["text"]


def test_result_budget_keeps_utf8_boundary_and_exposes_truncation(monkeypatch):
    monkeypatch.setattr(store, "MAX_RESULT_BYTES", 128)
    record = store.store_tool_result(1, 2, 3, "demo", {"text": "测试" * 300})
    assert record is not None
    assert record.size_bytes <= 128
    result = store.read_stored_tool_result(1, 2, 3, record.result_id)["result"]
    assert result["stored_truncated"] is True
    assert result["original_chars"] > result["total_chars"]
    assert "\ufffd" not in result["text"]


def test_total_budget_eviction_and_idle_owner_expiration(monkeypatch):
    monkeypatch.setattr(store, "MAX_RESULT_BYTES", 128)
    monkeypatch.setattr(store, "MAX_STORED_RESULT_BYTES", 200)
    first = store.store_tool_result(1, 2, 3, "demo", {"text": "a" * 120}, now=0)
    second = store.store_tool_result(1, 2, 4, "demo", {"text": "b" * 120}, now=1)
    assert first is not None
    assert second is not None
    assert store.stored_tool_result(1, 2, 3, first.result_id, now=2) is None
    assert store.stored_tool_result(1, 2, 4, second.result_id, now=2) is second
    fresh = store.store_tool_result(1, 2, 3, "demo", {"text": "fresh"}, now=1000)
    assert fresh is not None
    assert fresh.result_id not in {first.result_id, second.result_id}
    assert (1, 2, 4) not in store._owner_results
    assert store._stored_result_bytes == fresh.size_bytes

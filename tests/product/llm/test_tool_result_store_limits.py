import pytest

from pallas.product.llm.tools.context import ToolInvokeContext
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


def test_long_result_preview_extracts_intent_and_keeps_source_retrievable():
    intent = "最后的材料数量、批次编号和资料链接"
    relevant = (
        "最终核对：材料数量为 24 件；批次编号 LOT-2026-051；"
        "资料链接 https://example.invalid/report?id=LOT-2026-051"
    )
    source = "\n".join(["背景说明：此段与当前查询无关。" * 4 for _ in range(100)] + [relevant])
    context = ToolInvokeContext(bot_id=1, group_id=2, user_id=3)

    display, record = store.prepare_tool_result_context(
        context,
        "demo.query",
        {"ok": True, "result": {"content": source}},
        user_intent=intent,
    )

    assert record is not None
    assert display["truncated"] is True
    assert len(display["preview"]) <= store.MAX_TOOL_RESULT_PREVIEW_CHARS
    assert "材料数量为 24 件" in display["preview"]
    assert "LOT-2026-051" in display["preview"]
    assert "https://example.invalid/report?id=LOT-2026-051" in display["preview"]
    recalled = store.read_stored_tool_result(1, 2, 3, record.result_id, keyword="最终核对")
    assert recalled["result"]["found"] is True
    source_offset = record.text.index("最终核对")
    recalled = store.read_stored_tool_result(
        1,
        2,
        3,
        record.result_id,
        offset=source_offset,
        max_chars=200,
    )
    assert relevant in recalled["result"]["text"]


def test_compressed_result_keeps_image_references():
    context = ToolInvokeContext(bot_id=1, group_id=2, user_id=3)
    image_url = "https://example.invalid/image.png?scan=42"
    display, record = store.prepare_tool_result_context(
        context,
        "demo.scan",
        {
            "ok": True,
            "result": {
                "content": "说明。" * 1000,
                "image_url": image_url,
            },
        },
        user_intent="查看扫描结果图片",
    )

    assert record is not None
    assert record.image_refs == [{"image_id": f"{record.result_id}.img1", "url": image_url}]
    assert display["image_refs"] == [{"image_id": f"{record.result_id}.img1"}]
    assert display["image_hint"]


def test_preview_budget_prefers_relevant_candidates_before_source_order(monkeypatch):
    monkeypatch.setattr(store, "MAX_TOOL_RESULT_PREVIEW_CHARS", 60)
    preview = store._tool_result_preview(
        {
            "low": "alpha " + "x" * 35,
            "high": "alpha beta gamma",
        },
        "alpha beta gamma",
    )

    assert preview == "high: alpha beta gamma"


def test_unmatched_long_result_has_safe_prefix_and_checks_tail_within_budget(monkeypatch):
    preview = store._tool_result_preview(
        {"content": "前" * 1090 + " LOT-2026-051 https://example.invalid/" + "x" * 100},
        "完全不匹配的查询",
    )

    assert preview
    assert len(preview) <= store.MAX_TOOL_RESULT_PREVIEW_CHARS
    assert "LOT-2026-051" in preview
    assert "https://example.invalid/" not in preview

    monkeypatch.setattr(store, "MAX_TOOL_RESULT_PREVIEW_SOURCE_CHARS", 64)
    tail_preview = store._tool_result_preview(
        {"content": "x" * 100 + "批次编号 LOT-2026-051"},
        "批次编号",
    )
    assert "批次编号 LOT-2026-051" in tail_preview


def test_preview_limits_intent_input(monkeypatch):
    monkeypatch.setattr(store, "MAX_TOOL_RESULT_PREVIEW_INTENT_CHARS", 12)
    received: list[str] = []
    monkeypatch.setattr(store, "_intent_terms", lambda intent: received.append(intent) or ())

    store._tool_result_preview({"content": "short"}, "abcdefghijklmno")

    assert received == ["abcdef klmno"]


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

from __future__ import annotations

from types import SimpleNamespace

import pytest

from pallas.product.llm.memory import timeline, trash


@pytest.mark.asyncio
async def test_memory_trash_archive_list_restore_and_purge(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr("pallas.product.llm.memory.ops._data_dir", lambda: tmp_path)
    saved = {}

    async def fake_save(bot_id, group_id, content, **kwargs):
        saved.update(bot_id=bot_id, group_id=group_id, content=content, **kwargs)
        return True

    monkeypatch.setattr("pallas.product.llm.memory.store.save_memory_entry", fake_save)
    trash.archive_memory_entries(
        [{"id": 7, "bot_id": 1, "group_id": 2, "content": "记住周六开黑", "source": "teach"}]
    )
    items = trash.list_memory_trash(1, 2)
    assert len(items) == 1
    assert items[0]["trash_id"]
    assert trash.list_memory_trash(2, 2) == []
    restored = await trash.restore_memory_trash(items[0]["trash_id"], bot_id=1)
    assert restored and restored["restored"] is True
    assert saved["content"] == "记住周六开黑"
    assert trash.list_memory_trash(1, 2) == []

    trash.archive_memory_entries([{"id": 8, "bot_id": 1, "group_id": 2, "content": "清理", "source": "auto"}])
    item = trash.list_memory_trash(1, 2)[0]
    assert trash.purge_memory_trash(item["trash_id"], bot_id=1)
    assert trash.list_memory_trash(1, 2) == []


@pytest.mark.asyncio
async def test_timeline_merges_live_records_and_audit_events(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr("pallas.product.llm.memory.ops._data_dir", lambda: tmp_path)

    async def fake_memory(*_args, **_kwargs):
        return [{
            "id": 11, "bot_id": 1, "group_id": 2, "content": "喜欢明日方舟",
            "source": "auto_ip_knowledge", "keywords": "明日方舟", "created_at": 100, "updated_at": 100,
        }]

    monkeypatch.setattr("pallas.product.llm.memory.store.list_memory_entries", fake_memory)
    monkeypatch.setattr("pallas.product.llm.memory.person_facts.list_person_facts", lambda **_kwargs: [])
    monkeypatch.setattr("pallas.product.llm.memory.relationship_store.is_relationship_store_available", lambda: False)
    monkeypatch.setattr("pallas.product.llm.memory.mid_term.list_mid_term_summaries", lambda **_kwargs: _empty_async())
    monkeypatch.setattr("pallas.product.llm.memory.ops.list_memory_preferences", lambda **_kwargs: [])
    monkeypatch.setattr("pallas.product.llm.memory.observation.records", lambda *_args: [])
    timeline.record_memory_event(
        bot_id=1, group_id=2, category="memory", action="corrected",
        title="喜欢鸣潮", summary="喜欢鸣潮", timestamp=200,
    )
    data = await timeline.build_memory_timeline(bot_id=1, group_id=2, limit=10)
    assert [item["action"] for item in data["items"]] == ["corrected", "created"]
    filtered = await timeline.build_memory_timeline(bot_id=1, group_id=2, category="memory", query="鸣潮")
    assert len(filtered["items"]) == 1
    assert filtered["items"][0]["source"] == "audit"


async def _empty_async():
    return []

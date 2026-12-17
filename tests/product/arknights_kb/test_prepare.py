from unittest.mock import AsyncMock, Mock

import pytest

from pallas.product.arknights_kb import prepare
from pallas.product.arknights_kb.config import ArknightsKbConfig


@pytest.mark.asyncio
async def test_explicit_prepare_once_and_retry(monkeypatch):
    cfg = ArknightsKbConfig(prts_corpus_packs="entities")
    monkeypatch.setattr(prepare, "get_arknights_kb_config", lambda: cfg)
    monkeypatch.setattr(prepare, "kb_status_snapshot", lambda: {"ready": True})
    store = Mock()
    store.status.return_value = {"packs": []}
    monkeypatch.setattr(prepare, "corpus_store", lambda: store)
    monkeypatch.setattr(prepare, "sync_kb_data_async", AsyncMock(return_value=True))
    update = Mock()
    monkeypatch.setattr(prepare, "update_corpus", update)
    assert not prepare.status()["ready"]
    update.assert_not_called()
    task = prepare.schedule()
    assert prepare.schedule() is task
    await task
    update.assert_called_once()
    assert prepare.status()["stage"] == "failed"
    store.status.return_value = {"packs": [{"pack_id": "entities", "documents": 3}]}
    await prepare.schedule()
    assert prepare.status()["ready"]
    assert prepare.status()["documents"] == 3
    monkeypatch.setattr(prepare, "get_arknights_kb_config", lambda: ArknightsKbConfig(arknights_kb_enabled=False))
    assert prepare.schedule() is None

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from pallas.product.llm import sticker_library
from pallas.product.llm.sticker_labels import StickerSemanticLabel, content_hash_for_bytes
from pallas.product.llm.sticker_pending import pop_pending_sticker
from pallas.product.llm.tools.context import ToolInvokeContext
from pallas.product.llm.tools.sticker import (
    build_sticker_intent,
    handle_sticker_collect,
    handle_sticker_search,
    handle_sticker_send,
)


@pytest.fixture(autouse=True)
async def isolated_sticker_tools(tmp_path, monkeypatch: pytest.MonkeyPatch):
    from pallas.core.foundation.db.repository_pg.schema import Base
    from pallas.core.foundation.db.sticker_library_repository import StickerLibraryRepository

    monkeypatch.setenv("PALLAS_STICKER_LIBRARY_DIR", str(tmp_path / "sticker_library"))
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    repository = StickerLibraryRepository(async_sessionmaker(engine, expire_on_commit=False))
    monkeypatch.setattr(sticker_library, "sticker_library_repository", lambda: repository)
    from pallas.product.llm.sticker_pending import reset_pending_stickers_for_tests

    reset_pending_stickers_for_tests()
    try:
        yield repository
    finally:
        reset_pending_stickers_for_tests()
        await engine.dispose()


def _context(**kwargs: object) -> ToolInvokeContext:
    defaults = {
        "bot_id": 100,
        "group_id": 200,
        "user_id": 300,
        "request_id": "req-1",
        "message_id": 10,
    }
    defaults.update(kwargs)
    return ToolInvokeContext(**defaults)


async def _add_sticker(content: bytes, **label_kwargs: object) -> str:
    content_hash = content_hash_for_bytes(content)
    label = StickerSemanticLabel(
        content_hash=content_hash,
        is_sticker=True,
        confidence=0.95,
        **label_kwargs,
    )
    await sticker_library.add_sticker(content, source="manual", label=label)
    return content_hash


def test_sticker_send_prompt_domains_include_sticker() -> None:
    from pallas.product.llm.tools.select import infer_tool_domains

    assert "sticker" in infer_tool_domains("发个表情")
    assert "sticker" in infer_tool_domains("斗图一下")
    assert "sticker" in infer_tool_domains("搜个表情")
    assert "sticker" in infer_tool_domains("收藏这个表情")


def test_build_sticker_intent_maps_controlled_vocabulary_and_usage() -> None:
    assert build_sticker_intent("开心", "猫猫挥手").split() == ["emotion:开心", "usage:猫猫挥手"]
    assert build_sticker_intent("有点害羞", "") == "emotion:害羞"
    assert build_sticker_intent("不知道", "") == "usage:不知道"


@pytest.mark.asyncio
async def test_send_sticker_selects_from_library_and_queues_for_delivery() -> None:
    content = b"happy-library"
    content_hash = await _add_sticker(content, caption="开心猫猫", emotions=("开心",))
    context = _context()

    result = await handle_sticker_send({"emotion": "开心"}, context)

    assert result["ok"] is True
    assert result["result"]["content_hash"] == content_hash
    pending = pop_pending_sticker("req-1", bot_id=100, group_id=200, user_id=300)
    assert pending is not None
    assert pending["content_hash"] == content_hash


@pytest.mark.asyncio
async def test_send_sticker_without_match_or_intent_fails_cleanly() -> None:
    await _add_sticker(b"sad-library", caption="难过", emotions=("难过",))
    context = _context()

    missing = await handle_sticker_send({"emotion": "愤怒"}, context)
    no_intent = await handle_sticker_send({}, context)

    assert missing["ok"] is False
    assert missing["error"] == "no_matching_sticker"
    assert no_intent["ok"] is False
    assert no_intent["error"] == "intent_required"


@pytest.mark.asyncio
async def test_send_sticker_by_id_and_context_message(monkeypatch: pytest.MonkeyPatch) -> None:
    explicit = b"explicit-library"
    explicit_hash = await _add_sticker(explicit, caption="指定表情", emotions=("开心",))
    context = _context()

    by_id = await handle_sticker_send({"sticker_id": explicit_hash[:12]}, context)
    assert by_id["ok"] is True
    assert by_id["result"]["content_hash"] == explicit_hash

    fresh_context = _context(request_id="req-2", source_segments=({"type": "image", "url": "https://example/x.png"},))
    monkeypatch.setattr(
        "pallas.product.llm.tools.sticker._bytes_from_url",
        AsyncMock(return_value=b"from-context"),
    )
    collected = await handle_sticker_send({"message_id": "current"}, fresh_context)

    assert collected["ok"] is True
    assert collected["result"]["content_hash"] == content_hash_for_bytes(b"from-context")


@pytest.mark.asyncio
async def test_collect_sticker_from_current_message(monkeypatch: pytest.MonkeyPatch) -> None:
    context = _context(source_segments=({"type": "image", "url": "https://example/cute.png"},))
    monkeypatch.setattr("pallas.product.llm.tools.sticker._bytes_from_url", AsyncMock(return_value=b"cute-image"))
    monkeypatch.setattr(
        "pallas.core.foundation.db.make_sticker_label_repository",
        lambda: SimpleNamespace(get=AsyncMock(return_value=None)),
    )
    enqueue = AsyncMock(return_value=True)
    monkeypatch.setattr("pallas.product.llm.sticker_label_jobs.enqueue_sticker_label_candidate", enqueue)

    result = await handle_sticker_collect({}, context)

    assert result["ok"] is True
    assert result["result"]["count"] == 1
    assert await sticker_library.read_sticker_bytes(content_hash_for_bytes(b"cute-image")) == b"cute-image"
    enqueue.assert_awaited_once()


@pytest.mark.asyncio
async def test_search_sticker_returns_descriptions() -> None:
    content_hash = await _add_sticker(b"search-library", caption="狗头调侃", tones=("调侃",))

    result = await handle_sticker_search({"query": "调侃"}, _context())

    assert result["ok"] is True
    assert result["result"]["count"] == 1
    assert result["result"]["items"][0]["content_hash"] == content_hash

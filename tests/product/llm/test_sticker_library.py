from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from pallas.product.llm import sticker_library
from pallas.product.llm.sticker_labels import StickerSemanticLabel, content_hash_for_bytes


@pytest.fixture(autouse=True)
async def isolated_sticker_library(tmp_path, monkeypatch: pytest.MonkeyPatch):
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


def _label(content: bytes, **kwargs: object) -> StickerSemanticLabel:
    return StickerSemanticLabel(
        content_hash=content_hash_for_bytes(content),
        is_sticker=bool(kwargs.pop("is_sticker", True)),
        confidence=float(kwargs.pop("confidence", 0.95)),
        **kwargs,
    )


@pytest.mark.asyncio
async def test_sticker_library_persists_blob_and_label_across_reads() -> None:
    content = b"library-sticker"
    content_hash = content_hash_for_bytes(content)
    label = _label(content, caption="猫猫挥手", emotions=("开心",), actions=("挥手",), usage=("打招呼",))

    record = await sticker_library.add_sticker(content, source="manual", label=label, group_id=1, user_id=2)

    assert record is not None
    assert record["content_hash"] == content_hash
    assert await sticker_library.read_sticker_bytes(content_hash) == content
    stored = await sticker_library.get_sticker(content_hash)
    assert stored is not None
    assert sticker_library.record_label(stored) == label
    assert (await sticker_library.find_sticker_by_id(content_hash[:12]))["content_hash"] == content_hash
    assert (await sticker_library.library_stats())["sticker"] == 1


@pytest.mark.asyncio
async def test_sticker_library_duplicate_updates_label_and_marks_usage() -> None:
    content = b"duplicate-sticker"
    content_hash = content_hash_for_bytes(content)
    old_label = _label(content, caption="旧描述", emotions=("难过",))
    new_label = _label(content, caption="新描述", emotions=("开心",))

    await sticker_library.add_sticker(content, source="auto", label=old_label)
    await sticker_library.add_sticker(content, source="auto", label=new_label)
    await sticker_library.mark_sticker_used(content_hash, group_id=9, user_id=10)

    assert len(await sticker_library.list_stickers()) == 1
    record = await sticker_library.get_sticker(content_hash)
    assert record is not None
    assert sticker_library.record_label(record) == new_label
    assert record["use_count"] == 1
    assert record["last_group_id"] == 9


@pytest.mark.asyncio
async def test_sticker_library_evicts_cold_auto_record_but_keeps_manual() -> None:
    manual_content = b"manual-sticker"
    await sticker_library.add_sticker(manual_content, source="manual", label=_label(manual_content))
    for index in range(19):
        content = f"auto-sticker-{index}".encode()
        await sticker_library.add_sticker(content, source="auto", label=_label(content), max_items=20)
    assert (await sticker_library.library_stats())["total"] == 20

    extra = b"new-auto-sticker"
    added = await sticker_library.add_sticker(extra, source="auto", label=_label(extra), max_items=20)

    assert added is not None
    assert await sticker_library.get_sticker(content_hash_for_bytes(manual_content)) is not None
    assert await sticker_library.read_sticker_bytes(content_hash_for_bytes(extra)) == extra


@pytest.mark.asyncio
async def test_select_library_sticker_matches_intent_and_excludes_recent() -> None:
    happy = b"happy-sticker"
    sad = b"sad-sticker"
    await sticker_library.add_sticker(happy, label=_label(happy, caption="开心", emotions=("开心",)))
    await sticker_library.add_sticker(sad, label=_label(sad, caption="难过", emotions=("难过",)))

    picked = await sticker_library.select_library_sticker("emotion:开心", recent_hashes=())

    assert picked is not None
    assert picked.content_hash == content_hash_for_bytes(happy)
    recent_pick = await sticker_library.select_library_sticker(
        "emotion:开心",
        recent_hashes=(content_hash_for_bytes(happy),),
    )
    assert recent_pick is None


@pytest.mark.asyncio
async def test_rank_library_stickers_uses_stored_label_embedding(monkeypatch: pytest.MonkeyPatch) -> None:
    weak = b"semantic-weak"
    strong = b"semantic-strong"
    await sticker_library.add_sticker(
        weak,
        label=_label(weak, confidence=0.95, embedding=[0.1, 0.9], embedding_model="m1"),
    )
    await sticker_library.add_sticker(
        strong,
        label=_label(strong, confidence=0.95, embedding=[0.9, 0.1], embedding_model="m1"),
    )
    monkeypatch.setattr(
        sticker_library,
        "_query_embedding_if_needed",
        AsyncMock(return_value=([1.0, 0.0], "m1")),
    )

    ranked, _labels, _records = await sticker_library.rank_library_stickers("emotion:开心")

    assert ranked[0].content_hash == content_hash_for_bytes(strong)
    assert any(reason.startswith("semantic:") for reason in ranked[0].reasons)


@pytest.mark.asyncio
async def test_search_library_stickers_returns_matching_caption_or_tags() -> None:
    content = b"searchable-sticker"
    await sticker_library.add_sticker(
        content,
        label=_label(content, caption="猫猫点赞", emotions=("开心",), actions=("点赞",)),
    )
    content2 = b"other-sticker"
    await sticker_library.add_sticker(content2, label=_label(content2, caption="狗头保命", tones=("调侃",)))

    assert [item["content_hash"] for item in await sticker_library.search_library_stickers("猫猫")] == [
        content_hash_for_bytes(content)
    ]
    assert [item["content_hash"] for item in await sticker_library.search_library_stickers("调侃")] == [
        content_hash_for_bytes(content2)
    ]


@pytest.mark.asyncio
async def test_send_library_sticker_sends_cached_bytes_and_marks_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from pallas.product.llm.sticker_followup import reset_repeater_image_followup_state_for_tests

    reset_repeater_image_followup_state_for_tests()
    content = b"send-library-image"
    content_hash = content_hash_for_bytes(content)
    await sticker_library.add_sticker(content, label=_label(content, caption="发送测试", emotions=("开心",)))
    monkeypatch.setattr(
        "pallas.product.llm.config.get_llm_config",
        lambda: SimpleNamespace(
            llm_chat_sticker_enabled=True,
            llm_sticker_library_enabled=True,
            llm_chat_sticker_cooldown_sec=0,
            llm_chat_sticker_max_per_hour=8,
        ),
    )
    bot = type("Bot", (), {"call_api": AsyncMock(return_value={"message_id": 1})})()

    sent = await sticker_library.send_library_sticker_image(bot, 5, 6, content_hash, cooldown_sec=0)

    assert sent is True
    bot.call_api.assert_awaited_once()
    record = await sticker_library.get_sticker(content_hash)
    assert record is not None
    assert record["use_count"] == 1
    reset_repeater_image_followup_state_for_tests()


@pytest.mark.asyncio
async def test_collect_sticker_bytes_enqueues_missing_label(monkeypatch: pytest.MonkeyPatch) -> None:
    content = b"collected-sticker"
    monkeypatch.setattr(
        "pallas.core.foundation.db.make_sticker_label_repository",
        lambda: type("Repo", (), {"get": AsyncMock(return_value=None)})(),
    )
    enqueue = AsyncMock(return_value=True)
    monkeypatch.setattr("pallas.product.llm.sticker_label_jobs.enqueue_sticker_label_candidate", enqueue)

    record = await sticker_library.collect_sticker_bytes(content, source="manual", group_id=3, user_id=4)

    assert record is not None
    assert await sticker_library.read_sticker_bytes(content_hash_for_bytes(content)) == content
    enqueue.assert_awaited_once()


@pytest.mark.asyncio
async def test_sticker_label_worker_auto_collects_new_sticker(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm import sticker_label_jobs

    content = b"auto-collected-sticker"
    content_hash = content_hash_for_bytes(content)
    label = _label(content, caption="自动收录", emotions=("开心",))
    repository = type("Repo", (), {"upsert": AsyncMock(), "get": AsyncMock(return_value=None)})()
    monkeypatch.setattr(sticker_label_jobs, "sticker_label_repository", lambda: repository)
    monkeypatch.setattr(sticker_label_jobs, "save_sticker_label_observation", AsyncMock())
    monkeypatch.setattr(sticker_label_jobs, "label_sticker_with_vision", AsyncMock(return_value=(label, "p", "m")))
    monkeypatch.setattr(
        "pallas.core.shared.utils.media_cache.get_image_by_content_hash",
        AsyncMock(return_value=content),
    )

    await sticker_label_jobs.handle_sticker_label_visual({
        "job_id": "job-auto-collect",
        "content_hash": content_hash,
        "source": "followup_candidate",
        "observation": {},
    })

    record = await sticker_library.get_sticker(content_hash)
    assert record is not None
    assert sticker_library.record_label(record) == label
    assert await sticker_library.read_sticker_bytes(content_hash) == content


@pytest.mark.asyncio
async def test_sync_sticker_library_label_updates_existing_library_record() -> None:
    from pallas.product.llm import sticker_label_jobs

    content = b"sync-label-sticker"
    await sticker_library.add_sticker(content, source="auto")
    label = _label(content, caption="同步后的描述", emotions=("开心",))

    await sticker_label_jobs.sync_sticker_library_label(label, content, "followup_candidate")

    record = await sticker_library.get_sticker(content_hash_for_bytes(content))
    assert record is not None
    assert sticker_library.record_label(record) == label

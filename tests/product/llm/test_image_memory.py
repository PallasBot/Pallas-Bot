from __future__ import annotations

import base64
import pathlib
from unittest.mock import AsyncMock

import pytest

from pallas.product.llm.image_memory import (
    build_image_memory_block,
    clear_image_memory_cache_for_tests,
    image_hash_from_data_uri,
    recall_image_observations,
    record_image_observation,
)
from pallas.product.llm.vision_messages import (
    describe_images_as_text,
    prepare_messages_for_provider_capabilities,
)


@pytest.fixture(autouse=True)
def _image_memory_tmp_store(monkeypatch, tmp_path):
    monkeypatch.setenv("PALLAS_IMAGE_MEMORY_PATH", str(tmp_path / "image_memory.json"))
    clear_image_memory_cache_for_tests()
    yield
    clear_image_memory_cache_for_tests()


def _data_uri(data: bytes = b"fake-image") -> str:
    return "data:image/png;base64," + base64.b64encode(data).decode("ascii")


def test_image_memory_record_recall_scope_and_fail_safe(monkeypatch, tmp_path) -> None:
    uri = _data_uri()
    content_hash = image_hash_from_data_uri(uri)
    assert content_hash is not None
    assert image_hash_from_data_uri("not-a-data-uri") is None

    assert record_image_observation(group_id=100, content_hash=content_hash, text="一只猫") is True
    assert record_image_observation(group_id=100, content_hash=content_hash, text="一只猫") is True
    assert record_image_observation(group_id=100, content_hash=content_hash, text="一只橘猫") is True
    assert recall_image_observations(100, content_hash) == ["一只猫", "一只橘猫"]
    assert recall_image_observations(200, content_hash) == []
    assert recall_image_observations(None, content_hash) == []
    assert record_image_observation(group_id=100, content_hash="bad", text="x") is False
    assert "一只猫" in build_image_memory_block(100, content_hash)
    assert build_image_memory_block(200, content_hash) == ""

    import os
    from pathlib import Path

    Path(os.environ["PALLAS_IMAGE_MEMORY_PATH"]).write_text("{bad", encoding="utf-8")
    clear_image_memory_cache_for_tests()
    assert recall_image_observations(100, content_hash) == []


@pytest.mark.asyncio
async def test_describe_images_reuses_cached_description_per_group(monkeypatch) -> None:
    from pallas.product.llm import vision_messages

    uri = _data_uri(b"cat-image")
    content_hash = image_hash_from_data_uri(uri)
    assert content_hash is not None
    describe = AsyncMock(return_value="[图片理解]\n一只黑猫")
    monkeypatch.setattr(vision_messages, "fetch_vision_data_uris", AsyncMock(return_value=[uri]))
    monkeypatch.setattr(vision_messages, "resolve_endpoint_for_task", lambda _task: None)
    monkeypatch.setattr(
        vision_messages,
        "find_image_capable_provider",
        lambda **_kwargs: {"id": "vision", "default_model": "m1"},
    )
    monkeypatch.setattr(
        "pallas.product.llm.providers_store.provider_task_model",
        lambda *_args, **_kwargs: "m1",
    )
    monkeypatch.setattr("pallas.product.llm.providers_store.resolve_provider_base_url", lambda *_args, **_kwargs: "")
    monkeypatch.setattr("pallas.product.llm.providers_store.resolve_provider_api_key", lambda *_args, **_kwargs: "")
    monkeypatch.setattr(vision_messages, "_run_vision_description", describe)
    metadata = {"vision_image_urls": ["https://example.com/a.png"], "vision_plain_text": "这是啥"}

    first = await describe_images_as_text(metadata, group_id=100)
    second = await describe_images_as_text(metadata, group_id=100)
    third = await describe_images_as_text(metadata, group_id=200)

    assert first == "[图片理解]\n一只黑猫"
    assert second == first
    assert third == first
    assert describe.await_count == 2


@pytest.mark.asyncio
async def test_native_vision_injects_same_image_memory(monkeypatch) -> None:
    from pallas.product.llm import vision_messages

    uri = _data_uri(b"seen-before")
    content_hash = image_hash_from_data_uri(uri)
    assert content_hash is not None
    record_image_observation(group_id=100, content_hash=content_hash, text="群友以前发过的猫猫图")

    monkeypatch.setattr(vision_messages, "fetch_vision_data_uris", AsyncMock(return_value=[uri]))
    messages = [{"role": "user", "content": "原始消息"}]
    prepared = await prepare_messages_for_provider_capabilities(
        messages,
        metadata={
            "group_id": 100,
            "has_image": True,
            "vision_image_urls": ["https://example.com/a.png"],
            "vision_plain_text": "这是什么",
        },
        provider_row={"id": "vision", "capabilities": ["text", "image"]},
        model="vision-model",
    )
    content = prepared[-1]["content"]
    text_parts = [part.get("text", "") for part in content if part.get("type") == "text"]
    assert any("群友以前发过的猫猫图" in text for text in text_parts)
    assert any("【这张图此前的记忆】" in text for text in text_parts)

    other_group = await prepare_messages_for_provider_capabilities(
        messages,
        metadata={
            "group_id": 200,
            "has_image": True,
            "vision_image_urls": ["https://example.com/a.png"],
            "vision_plain_text": "这是什么",
        },
        provider_row={"id": "vision", "capabilities": ["text", "image"]},
        model="vision-model",
    )
    other_parts = [part.get("text", "") for part in other_group[-1]["content"] if part.get("type") == "text"]
    assert not any("群友以前发过的猫猫图" in text for text in other_parts)


def test_image_memory_prune_and_search() -> None:
    import json
    import os

    from pallas.product.llm.image_memory import (
        prune_image_memory_records,
        search_image_observations,
    )

    path = os.environ["PALLAS_IMAGE_MEMORY_PATH"]
    now = 1_700_000_000
    old_ts = now - 200 * 86400
    new_ts = now - 10 * 86400
    with pathlib.Path(path).open("w", encoding="utf-8") as handle:
        json.dump(
            {
                "version": 1,
                "items": [
                    {
                        "group_id": 100,
                        "content_hash": "a" * 64,
                        "observations": [
                            {"text": "一只橘猫在窗台", "source": "description", "created_at": old_ts},
                            {"text": "后来窗台上有两只猫", "source": "description", "created_at": new_ts},
                        ],
                        "updated_at": new_ts,
                    },
                    {
                        "group_id": 100,
                        "content_hash": "b" * 64,
                        "observations": [
                            {"text": "很久以前的狗", "source": "description", "created_at": old_ts},
                        ],
                        "updated_at": old_ts,
                    },
                    {
                        "group_id": 200,
                        "content_hash": "c" * 64,
                        "observations": [
                            {"text": "其他群的猫", "source": "description", "created_at": new_ts},
                        ],
                        "updated_at": new_ts,
                    },
                ],
            },
            handle,
            ensure_ascii=False,
        )
    clear_image_memory_cache_for_tests()

    hits = search_image_observations(100, "橘猫 窗台")
    assert hits
    assert hits[0]["content_hash"] == "a" * 64
    assert hits[0]["content"] == "一只橘猫在窗台"
    assert all(hit["content_hash"] != "c" * 64 for hit in hits)

    report = prune_image_memory_records(max_age_days=180, now=now)
    assert report == {"removed_records": 1, "removed_observations": 2, "remaining": 2}
    with pathlib.Path(path).open(encoding="utf-8") as handle:
        payload = json.load(handle)
    assert [item["content_hash"] for item in payload["items"]] == ["a" * 64, "c" * 64]
    assert payload["items"][0]["observations"] == [
        {"text": "后来窗台上有两只猫", "source": "description", "created_at": new_ts}
    ]

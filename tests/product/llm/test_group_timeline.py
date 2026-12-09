from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from pallas.core.foundation.db import Message
from pallas.product.llm import group_timeline
from pallas.product.llm.group_timeline import (
    GroupTimelineImage,
    format_group_timeline,
    format_group_timeline_context,
    should_include_group_timeline,
)


def test_format_group_timeline_keeps_speakers_order_and_reply_target() -> None:
    timeline = format_group_timeline([
        Message.model_construct(
            group_id=1,
            user_id=11,
            bot_id=99,
            plain_text="还是笨蛋欸",
            sender_name="兔兔",
            message_id=101,
            time=1,
        ),
        Message.model_construct(
            group_id=1,
            user_id=22,
            bot_id=99,
            plain_text="@牛牛",
            sender_name="醉湖",
            message_id=102,
            reply_to_message_id=101,
            time=2,
        ),
    ])

    assert timeline == "【刚才的群聊】\n- 兔兔：还是笨蛋欸\n- 醉湖（回兔兔的话）：@牛牛"


def test_format_group_timeline_uses_stable_label_for_legacy_messages() -> None:
    timeline = format_group_timeline([
        Message.model_construct(
            group_id=1,
            user_id=11,
            bot_id=99,
            plain_text="还在吗",
            time=1,
        )
    ])

    assert timeline == "【刚才的群聊】\n- 群友#0011：还在吗"


def test_format_group_timeline_skips_reply_id_when_target_absent() -> None:
    timeline = format_group_timeline([
        Message.model_construct(
            group_id=1,
            user_id=22,
            bot_id=99,
            plain_text="@牛牛",
            sender_name="醉湖",
            message_id=102,
            reply_to_message_id=999,
            time=2,
        )
    ])

    assert timeline == "【刚才的群聊】\n- 醉湖：@牛牛"


@pytest.mark.asyncio
async def test_build_recent_group_timeline_excludes_current_message(monkeypatch: pytest.MonkeyPatch) -> None:
    messages = [
        Message.model_construct(
            group_id=1,
            user_id=11,
            bot_id=99,
            plain_text="兔兔刚说的",
            sender_name="兔兔",
            message_id=101,
            time=1,
        ),
        Message.model_construct(
            group_id=1,
            user_id=22,
            bot_id=99,
            plain_text="@牛牛",
            sender_name="醉湖",
            message_id=102,
            time=2,
        ),
    ]
    repo = SimpleNamespace(
        find_recent_in_group=AsyncMock(return_value=messages),
    )
    monkeypatch.setattr(group_timeline, "make_message_repository", lambda: repo)

    timeline = await group_timeline.build_recent_group_timeline(
        1,
        current_message_id=102,
        current_message_time=2,
    )

    assert "兔兔刚说的" in timeline
    assert "醉湖：@牛牛" not in timeline
    repo.find_recent_in_group.assert_awaited_once_with(1, before_time=2, limit=9)


@pytest.mark.asyncio
@pytest.mark.parametrize("current_message_id", [-10, 10])
async def test_build_recent_group_timeline_excludes_same_second_for_any_message_id(
    monkeypatch: pytest.MonkeyPatch,
    current_message_id: int,
) -> None:
    messages = [
        Message.model_construct(group_id=1, user_id=11, bot_id=99, plain_text="更早", message_id=-999, time=9),
        Message.model_construct(
            group_id=1,
            user_id=10,
            bot_id=99,
            plain_text="当前消息",
            message_id=current_message_id,
            time=9,
        ),
        Message.model_construct(group_id=1, user_id=12, bot_id=99, plain_text="同秒小 ID", message_id=-20, time=10),
        Message.model_construct(group_id=1, user_id=13, bot_id=99, plain_text="同秒大 ID", message_id=20, time=10),
        Message.model_construct(group_id=1, user_id=14, bot_id=99, plain_text="之后", message_id=-1000, time=11),
    ]
    repo = SimpleNamespace()

    async def find_recent_in_group(
        _group_id: int,
        *,
        before_time: int | None = None,
        before_message_id: int | None = None,
        limit: int = 8,
    ) -> list[Message]:
        assert before_message_id is None
        return [message for message in messages if message.time < before_time][-limit:]

    repo.find_recent_in_group = AsyncMock(side_effect=find_recent_in_group)
    monkeypatch.setattr(group_timeline, "make_message_repository", lambda: repo)

    context = await group_timeline.build_recent_group_timeline_context(
        1,
        current_message_id=current_message_id,
        current_message_time=10,
    )

    assert "更早" in context.text
    assert "当前消息" not in context.text
    assert "同秒小 ID" not in context.text
    assert "同秒大 ID" not in context.text
    assert "之后" not in context.text
    repo.find_recent_in_group.assert_awaited_once_with(1, before_time=10, limit=9)


@pytest.mark.asyncio
@pytest.mark.parametrize("current_message_time", [None, object()])
async def test_build_recent_group_timeline_without_reliable_time_is_empty(
    monkeypatch: pytest.MonkeyPatch,
    current_message_time: object,
) -> None:
    repo = SimpleNamespace(find_recent_in_group=AsyncMock(return_value=[]))
    monkeypatch.setattr(group_timeline, "make_message_repository", lambda: repo)

    context = await group_timeline.build_recent_group_timeline_context(
        1,
        current_message_id=-10,
        current_message_time=current_message_time,  # type: ignore[arg-type]
    )

    assert context.text == ""
    assert context.images == ()
    repo.find_recent_in_group.assert_not_awaited()


@pytest.mark.asyncio
async def test_build_recent_group_timeline_repository_error_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(*_args: object, **_kwargs: object) -> list[Message]:
        raise RuntimeError("repository unavailable")

    repo = SimpleNamespace(find_recent_in_group=AsyncMock(side_effect=fail))
    monkeypatch.setattr(group_timeline, "make_message_repository", lambda: repo)

    context = await group_timeline.build_recent_group_timeline_context(
        1,
        current_message_id=10,
        current_message_time=10,
    )

    assert context.text == ""
    assert context.snapshot_sources == ()


@pytest.mark.asyncio
async def test_build_recent_group_timeline_without_time_keeps_legacy_call_valid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = SimpleNamespace(find_recent_in_group=AsyncMock(return_value=[]))
    monkeypatch.setattr(group_timeline, "make_message_repository", lambda: repo)

    assert await group_timeline.build_recent_group_timeline(1, current_message_id=10) == ""
    repo.find_recent_in_group.assert_not_awaited()


def test_format_group_timeline_labels_own_and_peer_bot_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pallas.product.llm import sender_identity

    monkeypatch.setattr(sender_identity, "peer_bot_ids", lambda: frozenset({77}))
    sender_identity.clear_sender_identity_cache()

    timeline = format_group_timeline(
        [
            Message.model_construct(
                group_id=1,
                user_id=99,
                bot_id=99,
                plain_text="我自己说的",
                sender_name="牛牛",
                message_id=101,
                time=1,
            ),
            Message.model_construct(
                group_id=1,
                user_id=77,
                bot_id=99,
                plain_text="别的牛说的",
                sender_name="阿灿",
                message_id=102,
                time=2,
            ),
            Message.model_construct(
                group_id=1,
                user_id=11,
                bot_id=99,
                plain_text="真人说的",
                sender_name="阿灿",
                message_id=103,
                time=3,
            ),
        ],
        self_bot_id=99,
    )

    assert "- 牛牛：我自己说的" in timeline
    assert "- 别的牛：别的牛说的" in timeline
    assert "- 阿灿：真人说的" in timeline


def test_format_group_timeline_context_extracts_raw_images_and_keeps_placeholder() -> None:
    context = format_group_timeline_context([
        Message.model_construct(
            group_id=1,
            user_id=11,
            bot_id=99,
            raw_message="[CQ:image,file=photo,url=https://example.com/a.png] 看这个",
            plain_text="看这个",
            sender_name="兔兔",
            message_id=101,
            time=1,
        ),
    ])

    assert context.text == "【刚才的群聊】\n- 兔兔：[图片] 看这个"
    assert context.images == (GroupTimelineImage(speaker="兔兔", text="看这个", url="https://example.com/a.png"),)


def test_format_group_timeline_context_extracts_raw_mface_image() -> None:
    context = format_group_timeline_context([
        Message.model_construct(
            group_id=1,
            user_id=11,
            bot_id=99,
            raw_message="[CQ:mface,emoji_id=128077,url=https://example.com/mface.png]",
            plain_text="",
            sender_name="兔兔",
            message_id=101,
            time=1,
        ),
    ])

    assert context.text == "【刚才的群聊】\n- 兔兔：[图片]"
    assert context.images == (GroupTimelineImage(speaker="兔兔", text="", url="https://example.com/mface.png"),)


def test_should_include_group_timeline_for_vision_turn() -> None:
    assert should_include_group_timeline(is_to_me=False, speak_trigger="vision") is True


def test_format_group_timeline_context_keeps_image_without_url_as_text_placeholder() -> None:
    context = format_group_timeline_context([
        Message.model_construct(
            group_id=1,
            user_id=11,
            bot_id=99,
            raw_message="[CQ:image,file=photo]",
            plain_text="",
            sender_name="兔兔",
            message_id=101,
            time=1,
        ),
    ])

    assert context.text == "【刚才的群聊】\n- 兔兔：[图片]"
    assert context.images == ()


def test_format_group_timeline_context_deduplicates_urls_and_keeps_latest_images() -> None:
    messages = [
        Message.model_construct(
            group_id=1,
            user_id=index,
            bot_id=99,
            raw_message=f"[CQ:image,url={url}] 图片{index}",
            plain_text=f"图片{index}",
            sender_name=f"用户{index}",
            message_id=index,
            time=index,
        )
        for index, url in enumerate(
            [
                "https://example.com/a.png",
                "HTTPS://EXAMPLE.COM/A.PNG",
                "https://example.com/b.png",
                "https://example.com/c.png",
                "https://example.com/d.png",
            ],
            start=1,
        )
    ]

    context = format_group_timeline_context(messages)

    assert [item.url for item in context.images] == [
        "https://example.com/b.png",
        "https://example.com/c.png",
        "https://example.com/d.png",
    ]


def test_ambient_snapshot_from_timeline_matches_ambient_shape() -> None:
    messages = [
        Message.model_construct(
            group_id=1,
            user_id=99,
            bot_id=99,
            plain_text="我来也",
            sender_name="牛牛",
            message_id=101,
            time=1000,
        ),
        Message.model_construct(
            group_id=1,
            user_id=11,
            bot_id=99,
            plain_text="好耶",
            sender_name="兔兔",
            message_id=102,
            time=1001,
        ),
    ]

    context = format_group_timeline_context(messages, self_bot_id=99)
    snapshot = group_timeline.ambient_snapshot_from_timeline(
        context,
        bot_id=99,
        group_id=1,
        self_bot_id=99,
    )

    assert [item["user_id"] for item in snapshot] == [99, 11]
    assert all(str(item["turn_id"]).startswith("ambient:99:1:") for item in snapshot)
    # 本 bot 发言标 assistant，群友标 user，与群环境摘录快照形态一致。
    assert "assistant" in str(snapshot[0]["turn_id"])
    assert "user" in str(snapshot[1]["turn_id"])
    assert snapshot[1]["text_preview"] == "好耶"

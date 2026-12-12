from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from pallas.core.foundation.db import Message
from pallas.product.llm import group_timeline
from pallas.product.llm.current_turn_decision import ReplyTargetCandidate
from pallas.product.llm.group_timeline import (
    GroupTimelineContext,
    GroupTimelineImage,
    build_current_reply_context,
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


def test_format_group_timeline_links_negative_ids_but_not_zero_ids() -> None:
    timeline = format_group_timeline([
        Message.model_construct(
            group_id=1,
            user_id=11,
            bot_id=99,
            plain_text="负数目标",
            sender_name="兔兔",
            message_id=-101,
            time=1,
        ),
        Message.model_construct(
            group_id=1,
            user_id=22,
            bot_id=99,
            plain_text="回复负数目标",
            sender_name="醉湖",
            message_id=-102,
            reply_to_message_id=-101,
            time=2,
        ),
        Message.model_construct(
            group_id=1,
            user_id=33,
            bot_id=99,
            plain_text="零号目标",
            sender_name="小白",
            message_id=0,
            time=3,
        ),
        Message.model_construct(
            group_id=1,
            user_id=44,
            bot_id=99,
            plain_text="回复零号",
            sender_name="小黑",
            message_id=-103,
            reply_to_message_id=0,
            time=4,
        ),
    ])

    assert "醉湖（回兔兔的话）：回复负数目标" in timeline
    assert "小黑：回复零号" in timeline
    assert "小黑（回小白的话）" not in timeline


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


def test_current_reply_context_distinguishes_recipients_by_exact_target() -> None:
    candidates = [
        ReplyTargetCandidate(message_id=101, sender_id=11, text="同一句话"),
        ReplyTargetCandidate(message_id=102, sender_id=99, text="同一句话"),
    ]

    other_person = build_current_reply_context(
        reply_to_message_id=101,
        reply_candidates=candidates,
        self_bot_id=99,
        explicitly_addressed=False,
    )
    bot = build_current_reply_context(
        reply_to_message_id=102,
        reply_candidates=candidates,
        self_bot_id=99,
        explicitly_addressed=False,
    )

    assert "引用的是群内另一位发言者" in other_person
    assert "不表示在对牛牛说话" in other_person
    assert "引用的是牛牛刚才发出的内容" in bot


def test_current_reply_context_preserves_explicit_address_and_does_not_carry_forward() -> None:
    candidates = [ReplyTargetCandidate(message_id=101, sender_id=11, text="前一条话题")]

    addressed = build_current_reply_context(
        reply_to_message_id=101,
        reply_candidates=candidates,
        self_bot_id=99,
        explicitly_addressed=True,
    )
    after_topic_switch = build_current_reply_context(
        reply_to_message_id=None,
        reply_candidates=candidates,
        self_bot_id=99,
        explicitly_addressed=True,
    )

    assert "明确点名或接续指向牛牛" in addressed
    assert "按当前指向承接" in addressed
    assert after_topic_switch == ""


def test_current_reply_context_ignores_unmatched_or_unknown_targets() -> None:
    candidates = [
        ReplyTargetCandidate(message_id=101, sender_id=11, text="群友甲"),
        ReplyTargetCandidate(message_id=102, sender_id=0, text="发送者未知"),
    ]

    assert (
        build_current_reply_context(
            reply_to_message_id=999,
            reply_candidates=candidates,
            self_bot_id=99,
            explicitly_addressed=False,
        )
        == ""
    )
    assert (
        build_current_reply_context(
            reply_to_message_id=102,
            reply_candidates=candidates,
            self_bot_id=99,
            explicitly_addressed=False,
        )
        == ""
    )


def test_current_reply_context_does_not_contradict_bot_reply_lookup() -> None:
    context = build_current_reply_context(
        reply_to_message_id=101,
        reply_candidates=[
            ReplyTargetCandidate(message_id=101, sender_id=11, text="群友消息"),
        ],
        self_bot_id=99,
        explicitly_addressed=False,
        bot_reply_context_found=True,
    )

    assert "引用的是牛牛刚才发出的内容" in context
    assert "群内另一位发言者" not in context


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
    repo.find_recent_in_group.assert_awaited_once_with(1, before_time=2, limit=32)


@pytest.mark.asyncio
@pytest.mark.parametrize("duplicate_id", [123, -123])
async def test_build_recent_group_timeline_deduplicates_replicated_messages_without_losing_history(
    monkeypatch: pytest.MonkeyPatch,
    duplicate_id: int,
) -> None:
    messages = [
        Message.model_construct(group_id=1, user_id=10, bot_id=10, plain_text="更早历史", message_id=50, time=1),
        *[
            Message.model_construct(
                group_id=1,
                user_id=11,
                bot_id=10 if time % 2 == 0 else 20,
                sender_name=f"副本{time}",
                plain_text="跨 bot 重复",
                message_id=duplicate_id,
                time=time,
            )
            for time in range(2, 8)
        ],
        Message.model_construct(group_id=1, user_id=12, bot_id=10, plain_text="相同正文", message_id=202, time=8),
        Message.model_construct(group_id=1, user_id=13, bot_id=20, plain_text="相同正文", message_id=203, time=9),
    ]
    repo = SimpleNamespace()

    async def find_recent_in_group(
        group_id: int,
        *,
        before_time: int,
        limit: int,
    ) -> list[Message]:
        return [message for message in messages if message.group_id == group_id and message.time < before_time][-limit:]

    repo.find_recent_in_group = AsyncMock(side_effect=find_recent_in_group)
    monkeypatch.setattr(group_timeline, "make_message_repository", lambda: repo)

    context = await group_timeline.build_recent_group_timeline_context(
        1,
        current_message_id=999,
        current_message_time=10,
        limit=4,
    )

    assert "更早历史" in context.text
    assert context.text.count("跨 bot 重复") == 1
    assert "副本7：跨 bot 重复" in context.text
    assert context.text.count("相同正文") == 2
    repo.find_recent_in_group.assert_awaited_once_with(1, before_time=10, limit=32)


@pytest.mark.asyncio
async def test_build_recent_group_timeline_keeps_none_and_zero_ids_when_current_id_is_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    messages = [
        Message.model_construct(group_id=1, user_id=11, bot_id=99, plain_text="无可去重编号", message_id=None, time=1),
        Message.model_construct(group_id=1, user_id=12, bot_id=99, plain_text="无可去重编号", message_id=0, time=2),
        Message.model_construct(group_id=1, user_id=13, bot_id=99, plain_text="无可去重编号", message_id=None, time=3),
        Message.model_construct(group_id=1, user_id=14, bot_id=99, plain_text="无可去重编号", message_id=0, time=4),
    ]
    repo = SimpleNamespace(find_recent_in_group=AsyncMock(return_value=messages))
    monkeypatch.setattr(group_timeline, "make_message_repository", lambda: repo)

    context = await group_timeline.build_recent_group_timeline_context(
        1,
        current_message_id=None,
        current_message_time=10,
    )

    assert context.text.count("无可去重编号") == 4
    repo.find_recent_in_group.assert_awaited_once_with(1, before_time=10, limit=32)


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_id", ["55", 55.0, True])
async def test_build_recent_group_timeline_does_not_deduplicate_invalid_id_types(
    monkeypatch: pytest.MonkeyPatch,
    invalid_id: object,
) -> None:
    messages = [
        Message.model_construct(
            group_id=1, user_id=11, bot_id=99, plain_text="无效编号副本", message_id=invalid_id, time=1
        ),
        Message.model_construct(
            group_id=1, user_id=12, bot_id=99, plain_text="无效编号副本", message_id=invalid_id, time=2
        ),
    ]
    repo = SimpleNamespace(find_recent_in_group=AsyncMock(return_value=messages))
    monkeypatch.setattr(group_timeline, "make_message_repository", lambda: repo)

    context = await group_timeline.build_recent_group_timeline_context(
        1,
        current_message_id=int(invalid_id),
        current_message_time=10,
    )

    assert context.text.count("无效编号副本") == 2


@pytest.mark.asyncio
async def test_build_recent_group_timeline_deduplicates_within_each_group_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    messages = [
        Message.model_construct(group_id=1, user_id=11, bot_id=10, plain_text="群一旧副本", message_id=77, time=1),
        Message.model_construct(group_id=1, user_id=11, bot_id=20, plain_text="群一新副本", message_id=77, time=2),
        Message.model_construct(group_id=2, user_id=22, bot_id=10, plain_text="群二旧副本", message_id=77, time=1),
        Message.model_construct(group_id=2, user_id=22, bot_id=20, plain_text="群二新副本", message_id=77, time=2),
    ]
    repo = SimpleNamespace()

    async def find_recent_in_group(
        group_id: int,
        *,
        before_time: int,
        limit: int,
    ) -> list[Message]:
        return [message for message in messages if message.group_id == group_id and message.time < before_time][-limit:]

    repo.find_recent_in_group = AsyncMock(side_effect=find_recent_in_group)
    monkeypatch.setattr(group_timeline, "make_message_repository", lambda: repo)

    group_one = await group_timeline.build_recent_group_timeline(
        1,
        current_message_id=None,
        current_message_time=10,
    )
    group_two = await group_timeline.build_recent_group_timeline(
        2,
        current_message_id=None,
        current_message_time=10,
    )

    assert "群一旧副本" not in group_one
    assert "群一新副本" in group_one
    assert "群二旧副本" not in group_two
    assert "群二新副本" in group_two
    assert repo.find_recent_in_group.await_args_list[0].args == (1,)
    assert repo.find_recent_in_group.await_args_list[1].args == (2,)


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
        return [message for message in messages if message.group_id == _group_id][-limit:]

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
    repo.find_recent_in_group.assert_awaited_once_with(1, before_time=10, limit=32)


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


def test_timeline_other_sender_count_bucket_uses_recent_unique_unrecognized_senders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pallas.product.llm import sender_identity

    monkeypatch.setattr(sender_identity, "peer_bot_ids", lambda: frozenset({30, 77}))

    def unexpected_repository() -> object:
        raise AssertionError("shadow count must not query a repository")

    monkeypatch.setattr(group_timeline, "make_message_repository", unexpected_repository)
    context = GroupTimelineContext(
        snapshot_sources=(
            (10, 999, "当前用户"),
            (99, 990, "本 bot"),
            (20, 880, "窗口边界"),
            (20, 950, "重复发送"),
            (21, 900, "另一位发送者"),
            (30, 940, "已知 peer bot"),
            (40, 1000, "同秒"),
            (41, 1001, "未来"),
            (50, 879, "超窗"),
        )
    )

    bucket = group_timeline.timeline_other_sender_count_bucket(
        context,
        source_event_time=1000,
        current_user_id=10,
        self_bot_id=99,
    )

    assert bucket == "2+"


def test_timeline_other_sender_count_bucket_can_be_zero_without_claiming_humans(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pallas.product.llm import sender_identity

    monkeypatch.setattr(sender_identity, "peer_bot_ids", lambda: frozenset({30}))
    context = GroupTimelineContext(
        snapshot_sources=(
            (10, 999, "当前用户"),
            (99, 990, "本 bot"),
            (30, 940, "已知 peer bot"),
        )
    )

    assert (
        group_timeline.timeline_other_sender_count_bucket(
            context,
            source_event_time=1000,
            current_user_id=10,
            self_bot_id=99,
        )
        == "0"
    )


def test_timeline_other_sender_count_bucket_counts_each_sender_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pallas.product.llm import sender_identity

    monkeypatch.setattr(sender_identity, "peer_bot_ids", lambda: frozenset())
    context = GroupTimelineContext(snapshot_sources=((20, 900, "first"), (20, 950, "second"), (20, 999, "third")))

    assert (
        group_timeline.timeline_other_sender_count_bucket(
            context,
            source_event_time=1000,
            current_user_id=10,
            self_bot_id=99,
        )
        == "1"
    )


@pytest.mark.parametrize(
    ("created_at", "expected_bucket"),
    [(880, "1"), (879, "0"), (1000, "0"), (1001, "0")],
    ids=["window-lower-bound", "outside-window", "same-second", "future"],
)
def test_timeline_other_sender_count_bucket_uses_source_event_time_window(
    monkeypatch: pytest.MonkeyPatch,
    created_at: int,
    expected_bucket: str,
) -> None:
    from pallas.product.llm import sender_identity

    monkeypatch.setattr(sender_identity, "peer_bot_ids", lambda: frozenset())
    context = GroupTimelineContext(snapshot_sources=((20, created_at, "text"),))

    assert (
        group_timeline.timeline_other_sender_count_bucket(
            context,
            source_event_time=1000,
            current_user_id=10,
            self_bot_id=99,
        )
        == expected_bucket
    )


@pytest.mark.parametrize(
    ("context", "source_event_time"),
    [
        (None, 1000),
        (GroupTimelineContext(), 1000),
        (GroupTimelineContext(snapshot_sources=((20, 990, "有数据"),)), None),
        (GroupTimelineContext(snapshot_sources=((20, 990, "有数据"),)), True),
    ],
    ids=["missing-context", "empty-timeline", "missing-event-time", "invalid-event-time"],
)
def test_timeline_other_sender_count_bucket_is_unknown_without_reliable_coverage(
    monkeypatch: pytest.MonkeyPatch,
    context: GroupTimelineContext | None,
    source_event_time: object,
) -> None:
    from pallas.product.llm import sender_identity

    peer_id_calls: list[bool] = []
    monkeypatch.setattr(sender_identity, "peer_bot_ids", lambda: peer_id_calls.append(True) or frozenset())

    assert (
        group_timeline.timeline_other_sender_count_bucket(
            context,
            source_event_time=source_event_time,
            current_user_id=10,
            self_bot_id=99,
        )
        is None
    )
    assert peer_id_calls == []


def test_timeline_other_sender_count_bucket_does_not_carry_senders_between_contexts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pallas.product.llm import sender_identity

    monkeypatch.setattr(sender_identity, "peer_bot_ids", lambda: frozenset())
    first_group = GroupTimelineContext(snapshot_sources=((20, 990, "first"), (21, 991, "second")))
    second_group = GroupTimelineContext(snapshot_sources=((22, 990, "other group"),))

    first_bucket = group_timeline.timeline_other_sender_count_bucket(
        first_group,
        source_event_time=1000,
        current_user_id=10,
        self_bot_id=99,
    )
    second_bucket = group_timeline.timeline_other_sender_count_bucket(
        second_group,
        source_event_time=1000,
        current_user_id=10,
        self_bot_id=99,
    )

    assert first_bucket == "2+"
    assert second_bucket == "1"

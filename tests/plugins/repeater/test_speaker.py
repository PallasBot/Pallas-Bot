import asyncio
from collections import defaultdict, deque
from unittest.mock import AsyncMock, patch

import pytest


async def _default_resolve_persona(bot_id: int, group_id: int | None = None):
    from pallas.product.persona.model import ResolvedPersona

    return ResolvedPersona(speak_bias=2.0, chaos_bias=0.1, length_pref="short")


def _build_message(group_id: int, user_id: int, raw_message: str, keywords: str, time_value: int):
    from pallas.core.foundation.db import Message as MessageModel

    return MessageModel(
        group_id=group_id,
        user_id=user_id,
        bot_id=10001,
        raw_message=raw_message,
        is_plain_text=True,
        plain_text=raw_message,
        keywords=keywords,
        time=time_value,
    )


@pytest.mark.asyncio
async def test_speak_returns_none_when_no_group_has_enough_messages(beanie_fixture):
    from packages.repeater.message_store import MessageStore
    from packages.repeater.speaker import Speaker

    MessageStore._message_dict = defaultdict(list)
    Speaker._recent_speak = defaultdict(lambda: deque(maxlen=Speaker.DUPLICATE_REPLY))

    reply_dict = defaultdict(lambda: defaultdict(list))
    reply_lock = asyncio.Lock()
    recent_topics = defaultdict(lambda: deque(maxlen=16))
    topics_lock = asyncio.Lock()

    group_id = 30001
    MessageStore._message_dict[group_id] = [_build_message(group_id, 20001, f"m{i}", f"k{i}", i + 1) for i in range(9)]
    reply_dict[group_id][10001] = [{"time": 1, "reply": "x", "reply_keywords": "x"}]

    try:
        with patch("packages.repeater.speaker.time.time", return_value=10000):
            result = await Speaker.speak(reply_dict, reply_lock, recent_topics, topics_lock)
            assert result is None
    finally:
        MessageStore._message_dict.clear()
        Speaker._recent_speak.clear()
        reply_dict.clear()


@pytest.mark.asyncio
async def test_speak_filters_banned_keywords(beanie_fixture):
    from packages.repeater.message_store import MessageStore
    from packages.repeater.speaker import Speaker

    MessageStore._message_dict = defaultdict(list)
    Speaker._recent_speak = defaultdict(lambda: deque(maxlen=Speaker.DUPLICATE_REPLY))

    reply_dict = defaultdict(lambda: defaultdict(list))
    reply_lock = asyncio.Lock()
    recent_topics = defaultdict(lambda: deque(maxlen=16))
    topics_lock = asyncio.Lock()

    group_id = 30002
    bot_id = 10001
    msg_list = [_build_message(group_id, 20001 + i, f"牛牛-warmup-{i}", f"warmup-{i}", i + 1) for i in range(8)]
    msg_list.extend([
        _build_message(group_id, 20021, "banned-content", "ban_kw", 9),
        _build_message(group_id, 20022, "allowed-content", "allow_kw", 10),
    ])
    MessageStore._message_dict[group_id] = msg_list

    reply_dict[group_id][bot_id] = [{"time": 1, "reply": "x", "reply_keywords": "x"}]

    allowed_msg = msg_list[-1]
    try:
        with (
            patch("packages.repeater.speaker.time.time", return_value=10000),
            patch("packages.repeater.speaker.resolve_persona", _default_resolve_persona),
            patch("packages.repeater.speaker.random.choice", return_value=bot_id),
            patch("packages.repeater.speaker.Speaker._pick_speak_message", return_value=allowed_msg),
            patch("packages.repeater.speaker.random.random", return_value=1.0),
            patch(
                "packages.repeater.speaker.BanManager.find_ban_keywords",
                new_callable=AsyncMock,
                return_value={"ban_kw"},
            ),
            patch("packages.repeater.speaker.BotConfig.taken_name", new_callable=AsyncMock, return_value=-1),
        ):
            result = await Speaker.speak(reply_dict, reply_lock, recent_topics, topics_lock)
            assert result is not None
            _, _, speak_list, _ = result
            assert str(speak_list[0]) == "allowed-content"
            from packages.repeater.config import get_repeater_config

            with patch.object(get_repeater_config(), "repeater_speak_enabled", False):
                assert await Speaker.speak(reply_dict, reply_lock, recent_topics, topics_lock) is None
    finally:
        MessageStore._message_dict.clear()
        Speaker._recent_speak.clear()
        reply_dict.clear()


@pytest.mark.asyncio
async def test_speak_recent_dedup_avoids_same_message_twice(beanie_fixture):
    from packages.repeater.message_store import MessageStore
    from packages.repeater.speaker import Speaker

    MessageStore._message_dict = defaultdict(list)
    Speaker._recent_speak = defaultdict(lambda: deque(maxlen=Speaker.DUPLICATE_REPLY))

    reply_dict = defaultdict(lambda: defaultdict(list))
    reply_lock = asyncio.Lock()
    recent_topics = defaultdict(lambda: deque(maxlen=16))
    topics_lock = asyncio.Lock()

    group_id = 30003
    bot_id = 10001
    msg_list = [_build_message(group_id, 21000 + i, f"牛牛-warmup-{i}", f"warmup-{i}", i + 1) for i in range(8)]
    msg_list.extend([
        _build_message(group_id, 21021, "dup-a", "dup-a", 9),
        _build_message(group_id, 21022, "dup-b", "dup-b", 10),
    ])
    MessageStore._message_dict[group_id] = msg_list

    reply_dict[group_id][bot_id] = [{"time": 1, "reply": "x", "reply_keywords": "x"}]

    dup_a_msg = msg_list[-2]
    dup_b_msg = msg_list[-1]
    try:
        with (
            patch("packages.repeater.speaker.time.time", return_value=10000),
            patch("packages.repeater.speaker.resolve_persona", _default_resolve_persona),
            patch("packages.repeater.speaker.random.choice", return_value=bot_id),
            patch("packages.repeater.speaker.Speaker._pick_speak_message", return_value=dup_a_msg),
            patch("packages.repeater.speaker.random.random", return_value=1.0),
            patch(
                "packages.repeater.speaker.BanManager.find_ban_keywords",
                new_callable=AsyncMock,
                return_value=set(),
            ),
            patch("packages.repeater.speaker.BotConfig.taken_name", new_callable=AsyncMock, return_value=-1),
        ):
            first = await Speaker.speak(reply_dict, reply_lock, recent_topics, topics_lock)
            assert first is not None
            assert str(first[2][0]) == "dup-a"

        for idx, msg in enumerate(MessageStore._message_dict[group_id], start=20001):
            msg.time = idx

        with (
            patch("packages.repeater.speaker.time.time", return_value=30000),
            patch("packages.repeater.speaker.resolve_persona", _default_resolve_persona),
            patch("packages.repeater.speaker.random.choice", return_value=bot_id),
            patch("packages.repeater.speaker.Speaker._pick_speak_message", return_value=dup_b_msg),
            patch("packages.repeater.speaker.random.random", return_value=1.0),
            patch(
                "packages.repeater.speaker.BanManager.find_ban_keywords",
                new_callable=AsyncMock,
                return_value=set(),
            ),
            patch("packages.repeater.speaker.BotConfig.taken_name", new_callable=AsyncMock, return_value=-1),
        ):
            second = await Speaker.speak(reply_dict, reply_lock, recent_topics, topics_lock)
            assert second is not None
            assert str(second[2][0]) == "dup-b"
    finally:
        MessageStore._message_dict.clear()
        Speaker._recent_speak.clear()
        reply_dict.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "wording",
    [
        "group message delivery was not confirmed: QQ returned no message receipt",
        "send group message rejected: result=120 err=",
    ],
)
async def test_failed_proactive_speech_waits_for_new_activity(monkeypatch, wording):
    from types import SimpleNamespace

    from nonebot.adapters.onebot.v11 import ActionFailed
    from packages.repeater.handlers import scheduler
    from packages.repeater.message_store import MessageStore
    from packages.repeater.speaker import Speaker
    from pallas.core.foundation.db import Message

    group, bot = 39397, 10001
    messages = [
        Message.model_construct(group_id=group, user_id=20001, bot_id=bot, raw_message="一起玩", keywords="玩", time=i)
        for i in range(10)
    ]
    history = [{"time": 1, "reply": "previous"}]
    send = AsyncMock(side_effect=ActionFailed(retcode=100, wording=wording))
    monkeypatch.setattr(MessageStore, "_message_dict", {group: messages})
    monkeypatch.setattr(Speaker, "_recent_speak", defaultdict(deque))
    monkeypatch.setattr(scheduler.Chat, "_reply_dict", {group: {bot: history}})
    monkeypatch.setattr(scheduler, "should_pause_tasks", lambda: False)
    monkeypatch.setattr(scheduler, "get_bot", lambda _: SimpleNamespace(call_api=send))
    monkeypatch.setattr("packages.repeater.speaker.resolve_persona", _default_resolve_persona)
    monkeypatch.setattr("packages.repeater.speaker.BanManager.find_ban_keywords", AsyncMock(return_value=set()))
    monkeypatch.setattr("packages.repeater.speaker.BotConfig.taken_name", AsyncMock(return_value=-1))
    monkeypatch.setattr("packages.repeater.speaker.random.random", lambda: 1.0)
    monkeypatch.setattr("packages.repeater.speaker.time.time", lambda: 10000)

    await scheduler.speak_up()
    await scheduler.speak_up()
    send.assert_awaited_once()
    assert len(history) == 1 and not Speaker._recent_speak[group]

    messages.append(messages[-1].model_copy(update={"time": 10001}))
    monkeypatch.setattr("packages.repeater.speaker.time.time", lambda: 100000)
    assert await scheduler.Chat.speak() is not None


@pytest.mark.asyncio
async def test_speak_excludes_invalid_payload_before_selection_and_dedup(monkeypatch) -> None:
    from pallas.product import message_scrub
    from pallas.product.message_scrub import group_extra
    from packages.repeater.message_store import MessageStore
    from packages.repeater.speaker import Speaker
    from pallas.core.foundation.db import Message as MessageModel

    group_id = 39393
    bot_id = 10001

    def build_message(user_id: int, raw_message: str, keywords: str, timestamp: int):
        return MessageModel.model_construct(
            group_id=group_id,
            user_id=user_id,
            bot_id=bot_id,
            raw_message=raw_message,
            is_plain_text=True,
            plain_text=raw_message,
            keywords=keywords,
            time=timestamp,
        )

    invalid = build_message(20021, "[CQ:markdown]", "invalid", 9)
    from packages.repeater import message_payload
    from packages.repeater.handlers import scheduler
    from nonebot.adapters.onebot.v11 import ActionFailed, Message, MessageSegment
    from pallas.core.shared.utils import media_cache
    from types import SimpleNamespace

    monkeypatch.setattr(message_payload, "_invalid_media", {})
    expired = "[CQ:image,file=expired.jpg,url=https://example.org/old]"
    message_payload.quarantine_media(bot_id, Message(expired), now=100)
    assert message_payload.media_unavailable(bot_id, Message(expired), now=101)
    assert not message_payload.media_unavailable(bot_id + 1, Message(expired), now=101)
    assert not message_payload.media_unavailable(bot_id, Message(expired), now=3800)
    send = AsyncMock(side_effect=ActionFailed(retcode=100, wording="HTTP download failed: 400"))
    cache = AsyncMock(return_value=None)
    monkeypatch.setattr(media_cache, "get_image", cache)
    monkeypatch.setattr(scheduler, "should_pause_tasks", lambda: False)
    monkeypatch.setattr(scheduler, "get_bot", lambda _: SimpleNamespace(call_api=send))
    monkeypatch.setattr(scheduler.Chat, "speak", AsyncMock(return_value=(bot_id, group_id, [Message(expired)], None)))
    await scheduler.speak_up()
    await scheduler.speak_up()
    send.assert_awaited_once()
    assert send.await_args.kwargs["message"] == Message(expired)
    cached = Message("图[CQ:image,file=ok.image,url=https://example.org/old][CQ:image,file=other,url=https://example.org/b]")
    cache.side_effect = [b"cached", TimeoutError()]
    scheduler.Chat.speak.return_value = (bot_id, group_id, [cached], None)
    await scheduler.speak_up()
    outgoing = send.await_args.kwargs["message"]
    assert cache.await_args_list[-2].args == ("[CQ:image,file=ok.image]",)
    assert outgoing[1] == MessageSegment.image(file=b"cached")
    assert outgoing[2] == cached[2]
    assert cached[1].data["file"] == "ok.image"
    assert message_payload.media_unavailable(bot_id, cached)
    valid = build_message(20022, "allowed-content[CQ:face,id=476,large=false,resultId=]", "allowed", 10)
    messages = [build_message(20001 + i, f"牛牛-warmup-{i}", f"warmup-{i}", i + 1) for i in range(8)]
    monkeypatch.setattr(message_scrub, "is_message_scrub_enabled", lambda: True)
    monkeypatch.setattr(group_extra, "_snapshot", {group_id: ("blocked",), 99: ("allowed",)})
    messages.extend([
        invalid,
        build_message(20023, "old-BLOCKED-text", "old", 9),
        build_message(20024, expired, "image", 9),
        valid,
    ])
    monkeypatch.setattr(MessageStore, "_message_dict", defaultdict(list, {group_id: messages}))
    monkeypatch.setattr(Speaker, "_recent_speak", defaultdict(lambda: deque(maxlen=Speaker.DUPLICATE_REPLY)))
    reply_dict = defaultdict(lambda: defaultdict(list))
    reply_dict[group_id][bot_id] = [{"time": 1, "reply": "previous", "reply_keywords": "previous"}]

    def choose_valid(_persona, candidate_pool, *_args, **_kwargs):
        assert [message.raw_message for message in candidate_pool] == [valid.raw_message]
        return candidate_pool[0]

    async def resolve_persona(*_args, **_kwargs):
        from pallas.product.persona.model import ResolvedPersona

        return ResolvedPersona(speak_bias=2.0, chaos_bias=0.1, length_pref="short")

    monkeypatch.setattr("packages.repeater.speaker.blocks_proactive_speak", lambda _group_id: False)
    monkeypatch.setattr("packages.repeater.speaker.resolve_persona", resolve_persona)
    monkeypatch.setattr("packages.repeater.speaker.Speaker._pick_speak_message", choose_valid)
    from packages.repeater.ban_manager import BanManager

    monkeypatch.setattr(BanManager, "_blacklist_answer", defaultdict(set))
    monkeypatch.setattr(BanManager, "_blacklist_answer_reserve", defaultdict(set))
    monkeypatch.setattr("packages.repeater.speaker.BotConfig.taken_name", AsyncMock(return_value=-1))
    monkeypatch.setattr(
        "pallas.core.platform.multi_bot.platform_utils.pick_connected_bot_id", lambda *_args, **_kwargs: bot_id
    )
    monkeypatch.setattr("pallas.product.llm.proactive_emitter.emit_proactive", AsyncMock())
    monkeypatch.setattr("packages.repeater.speaker.time.time", lambda: 10000)
    monkeypatch.setattr("packages.repeater.speaker.random.random", lambda: 1.0)

    result = await Speaker.speak(reply_dict, asyncio.Lock(), defaultdict(lambda: deque(maxlen=16)), asyncio.Lock())

    assert result is not None
    assert result[2][0][1].data == {"id": "476", "large": False}
    assert not Speaker._recent_speak[group_id]
    await Speaker.confirm_speech(group_id, bot_id, result[2][0], reply_dict, asyncio.Lock(), message_id=42)
    assert await BanManager.ban(group_id, bot_id, "", "admin", reply_dict, 42)
    assert await BanManager.find_ban_keywords(None, group_id) == {valid.keywords}
    assert list(Speaker._recent_speak[group_id]) == [str(result[2][0])]
    assert all(record["reply"] != "[CQ:markdown]" for record in reply_dict[group_id][bot_id])

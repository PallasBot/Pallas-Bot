from __future__ import annotations

import asyncio
from collections import defaultdict, deque
from types import SimpleNamespace

import pytest
from nonebot.adapters.onebot.v11 import GroupMessageEvent, Message, MessageSegment


def _event() -> GroupMessageEvent:
    return GroupMessageEvent.model_validate({
        "time": 1,
        "self_id": 10,
        "post_type": "message",
        "message_type": "group",
        "sub_type": "normal",
        "user_id": 20,
        "message_id": 30,
        "group_id": 40,
        "message": [
            {"type": "text", "data": {"text": "hello"}},
            {"type": "markdown", "data": {"content": "# original"}},
            {
                "type": "mface",
                "data": {"name": "smile", "emoji_id": "0123456789abcdef0123456789abcdef"},
            },
            {"type": "at", "data": {"qq": "10"}},
            {"type": "reply", "data": {"id": "77"}},
            {"type": "custom.image", "data": {"file": "stored-image", "sub_type": 9}},
        ],
        "raw_message": "hello[CQ:markdown]",
        "font": 0,
        "sender": {"user_id": 20, "nickname": "sender", "card": ""},
    })


@pytest.mark.asyncio
async def test_history_retention_marks_local_hits_before_batch_write(monkeypatch):
    from unittest.mock import AsyncMock

    from pallas.core.platform.ingress.message_recorder import MessageRecorder
    from pallas.product.message_scrub import group_extra, reload_message_scrub_caches

    monkeypatch.setenv("PALLAS_MESSAGE_SCRUB_ENABLED", "true")
    monkeypatch.setenv("PALLAS_SCRUB_HISTORY_MARK", "true")
    monkeypatch.setattr(group_extra, "_bot_snapshot", {10: ("markdown",)})
    from pallas.product.llm import secret_guard

    monkeypatch.setattr(secret_guard, "collect_secret_values", lambda: ["hello", "original"])
    recorder = MessageRecorder()
    recorder._repo = SimpleNamespace(bulk_insert=AsyncMock())
    try:
        monkeypatch.setenv("PALLAS_SCRUB_HISTORY_RETAIN", "true")
        reload_message_scrub_caches()
        recorder.capture(_event(), SimpleNamespace(self_id=10))
        monkeypatch.setenv("PALLAS_SCRUB_HISTORY_RETAIN", "false")
        reload_message_scrub_caches()
        recorder.capture(_event(), SimpleNamespace(self_id=10))
        recorder.capture(_event(), SimpleNamespace(self_id=11))
        monkeypatch.setenv("PALLAS_SCRUB_HISTORY_MARK", "false")
        reload_message_scrub_caches()
        recorder.capture(_event(), SimpleNamespace(self_id=10))
        recorder.capture(_event(), SimpleNamespace(self_id=11))
        await recorder.start()
        await recorder.stop()
        rows = recorder._repo.bulk_insert.await_args.args[0]
        assert [(row.bot_id, row.scrub_blocked) for row in rows] == [(10, True), (11, False), (11, None)]
        assert all("hello" not in row.plain_text and "original" not in row.raw_message for row in rows)
    finally:
        reload_message_scrub_caches()


async def check_persistence_receipt(monkeypatch, saved, bot, payload):
    from unittest.mock import AsyncMock

    from packages.repeater import learn_queue
    from pallas.core.platform.ingress.message_recorder import MessageRecorder

    queue = asyncio.Queue()
    monkeypatch.setattr(learn_queue, "message_queue", lambda: queue)
    recorder = MessageRecorder(batch_size=1)
    recorder._repo = SimpleNamespace(bulk_insert=AsyncMock(side_effect=[RuntimeError(), None]))
    failed = _event()
    recorder.capture(failed, bot)
    recorder.capture(saved, bot)
    assert learn_queue.enqueue_message_persist_job(payload, saved)
    await recorder.start()
    await recorder.stop()
    assert learn_queue.enqueue_message_persist_job(payload, failed)
    assert learn_queue.enqueue_message_persist_job(dict(payload, bot_id=11), saved)
    assert learn_queue.enqueue_message_persist_job(dict(payload, time=payload["time"] + 1), saved)
    assert learn_queue.enqueue_message_persist_job(dict(payload, user_id=payload["user_id"] + 1), saved)
    assert learn_queue.enqueue_message_persist_job(payload, saved)
    assert queue.qsize() == 5


@pytest.mark.asyncio
async def test_original_message_is_used_for_chat_and_persistence(monkeypatch) -> None:
    from packages.repeater.model import Chat
    from packages.repeater.work_payload import chat_data_to_dict, chat_data_to_message_dict
    from pallas.core.platform.ingress.message_recorder import build_message

    event = _event()
    original = str(event.original_message)
    event.message.append(MessageSegment("text", {"text": " mutated"}))

    chat_data = Chat(event).chat_data
    bot = SimpleNamespace(self_id=10)

    assert event.get_message() is event.message
    assert "content=# original" in chat_data.raw_message
    assert "emoji_id=0123456789abcdef0123456789abcdef" in chat_data.raw_message
    assert "[CQ:at,qq=10]" in chat_data.raw_message
    assert "[CQ:reply,id=77]" in chat_data.raw_message
    assert "[CQ:custom.image]" in chat_data.raw_message
    assert "stored-image" not in chat_data.raw_message
    assert "mutated" not in chat_data.raw_message
    assert chat_data.reply_to_message_id == 77
    assert chat_data.plain_text == event.get_plaintext()
    assert chat_data_to_dict(chat_data)["raw_message"] == chat_data.raw_message
    assert chat_data_to_message_dict(chat_data)["raw_message"] == chat_data.raw_message
    assert build_message(event, bot).raw_message == original
    await check_persistence_receipt(monkeypatch, event, bot, chat_data_to_message_dict(chat_data))


def test_plain_text_chat_representation_is_unchanged() -> None:
    from packages.repeater.model import Chat

    event = _event()
    plain = Message([MessageSegment("text", {"text": "ordinary text"})])
    event.message = plain
    event.original_message = plain
    event.raw_message = "ordinary text"

    assert Chat(event).chat_data.raw_message == "ordinary text"


@pytest.mark.parametrize(
    ("segment", "replayable"),
    [
        (MessageSegment("markdown", {"content": "# hello, [world] & tail\n第二行"}), True),
        (MessageSegment("markdown", {}), False),
        (MessageSegment("markdown", {"content": " \n\t"}), False),
        (MessageSegment("mface", {"emoji_id": "aBcD" * 8, "key": "k,]&"}), True),
        (MessageSegment("mface", {"name": "smile"}), False),
        (MessageSegment("mface", {"emoji_id": "not-an-emoji-id"}), False),
        (MessageSegment("image", {"file": "image.png"}), True),
        (MessageSegment("image", {"file": "image.png", "emoji_id": "broken"}), False),
        (MessageSegment("custom_extension", {"metadata": "a,]&#"}), True),
    ],
)
def test_replay_validation_keeps_escaped_data_or_rejects_the_whole_message(segment, replayable) -> None:
    from packages.repeater.message_payload import parse_replayable_message
    from pallas.core.platform.ingress.message_payload import event_message_to_cq

    original = Message([MessageSegment.text("ordinary prefix"), segment])
    raw = event_message_to_cq(SimpleNamespace(original_message=original, raw_message="broken raw"))
    parsed = parse_replayable_message(raw)

    if replayable:
        assert parsed == original
    else:
        assert parsed is None


def test_face_replay_restores_boolean_and_omits_blank_result():
    from packages.repeater.message_payload import parse_replayable_message

    msg = parse_replayable_message("[CQ:face,id=476,resultId=,large=false][CQ:face,id=5,large=True,resultId=2]")
    assert msg[0].data == {"id": "476", "large": False}
    assert msg[1].data == {"id": "5", "large": True, "resultId": "2"}
    assert parse_replayable_message("prefix[CQ:face,id=]") is None


def test_event_message_conversion_keeps_legacy_fallbacks() -> None:
    from pallas.core.platform.ingress.message_payload import event_message_to_cq

    message = Message("ordinary text")
    assert event_message_to_cq(SimpleNamespace(get_message=lambda: message, raw_message="old")) == str(message)
    assert event_message_to_cq(SimpleNamespace(raw_message="legacy raw")) == "legacy raw"


def test_fanout_payload_keeps_structured_original_message() -> None:
    from packages.repeater.fanout_reply import fanout_payload_from_event
    from packages.repeater.responder import ReplyBundle

    event = _event()
    bundle = ReplyBundle(
        answer_list=["reply"],
        answer_keywords="reply",
        message_pool=["reply"],
    )

    payload = fanout_payload_from_event(event, bundle, fanout_bot_ids=[10])

    assert "content=# original" in payload["raw_message"]
    assert "emoji_id=0123456789abcdef0123456789abcdef" in payload["raw_message"]
    assert "file=stored-image" in payload["raw_message"]
    assert payload["fanout_bot_ids"] == [10]


def _answer_state():
    reply_dict = defaultdict(lambda: defaultdict(list))
    recent_topics = defaultdict(lambda: deque(maxlen=16))
    chat_data = SimpleNamespace(
        group_id=40,
        bot_id=10,
        raw_message="trigger",
        keywords="trigger",
        _keywords_list=["trigger"],
    )
    return reply_dict, recent_topics, chat_data


@pytest.mark.asyncio
async def test_answer_from_bundle_skips_bad_items_before_recording_and_keeps_valid_followups(monkeypatch) -> None:
    from packages.repeater.responder import ReplyBundle, Responder

    bad_markdown = "[CQ:markdown]"
    bad_mface = "[CQ:mface,name=smile]"
    answers = [
        bad_markdown,
        "plain answer",
        "[CQ:markdown,content=# saved]",
        bad_mface,
        "[CQ:mface,emoji_id=0123456789abcdef0123456789abcdef]",
        "[CQ:image,file=image.png,url=https://example.test/image.png]",
        "[CQ:custom_extension,id=1]",
    ]
    bundle = ReplyBundle(answer_list=answers, answer_keywords="answer", message_pool=answers)
    reply_dict, recent_topics, chat_data = _answer_state()

    result = await Responder.answer_from_bundle(
        bundle,
        chat_data,
        SimpleNamespace(),
        reply_dict,
        asyncio.Lock(),
        recent_topics,
        asyncio.Lock(),
        plan=(answers, "answer"),
    )

    assert result is not None
    sent = []
    async for message in result:
        if not sent:
            assert not reply_dict[40][10] and not recent_topics[40]
        sent.append(str(message))
        await result.confirm(message)
    assert sent == [
        "plain answer",
        "[CQ:markdown,content=# saved]",
        "[CQ:mface,emoji_id=0123456789abcdef0123456789abcdef]",
        "[CQ:image,file=image.png,url=https://example.test/image.png]",
        "[CQ:custom_extension,id=1]",
    ]
    recorded = [record["reply"] for record in reply_dict[40][10]]
    assert bad_markdown not in recorded
    assert bad_mface not in recorded
    assert recorded[1:] == sent

    async def prepare_again(text: str, *, path: str = "default"):
        candidate = ReplyBundle(answer_list=[text], answer_keywords="another", message_pool=[text], pick_path=path)
        return await Responder.answer_from_bundle(
            candidate, chat_data, SimpleNamespace(), reply_dict, asyncio.Lock(), recent_topics, asyncio.Lock()
        )

    monkeypatch.setattr(Responder, "DUPLICATE_REPLY", 1)
    assert await prepare_again("plain answer") is None
    assert [record["reply"] for record in reply_dict[40][10]] == recorded
    chat_data.bot_id = 20
    assert await prepare_again("plain answer") is not None
    chat_data.bot_id = 10
    chat_data.raw_message = "plain answer"
    assert await prepare_again("plain answer", path="continuous_repeat") is not None
    assert await prepare_again("plain answer") is None
    monkeypatch.setattr(Responder, "DUPLICATE_REPLY", 0)
    assert await prepare_again("plain answer") is not None


@pytest.mark.asyncio
async def test_answer_from_bundle_with_only_invalid_items_writes_no_reply_record(monkeypatch) -> None:
    from packages.repeater.responder import ReplyBundle, Responder

    answers = ["[CQ:markdown]", "[CQ:mface,name=smile]"]
    bundle = ReplyBundle(answer_list=answers, answer_keywords="answer", message_pool=answers)
    reply_dict, recent_topics, chat_data = _answer_state()

    result = await Responder.answer_from_bundle(
        bundle,
        chat_data,
        SimpleNamespace(),
        reply_dict,
        asyncio.Lock(),
        recent_topics,
        asyncio.Lock(),
        plan=(answers, "answer"),
    )

    assert result is None
    assert not any(records for bots in reply_dict.values() for records in bots.values())
    assert not recent_topics[40]

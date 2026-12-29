from unittest.mock import AsyncMock, Mock

import pytest
from nonebot.adapters.onebot.v11 import ActionFailed, Message

from packages.repeater import fanout_reply
from packages.repeater.responder import ReplyBundle, Responder


@pytest.mark.asyncio
async def test_dispatch_repeater_fanout_payload_schedules_local_bots(monkeypatch):
    scheduled: list[str | None] = []

    def fake_create_task(coro, *, name=None):
        scheduled.append(name)
        coro.close()
        return object()

    monkeypatch.setattr(fanout_reply.asyncio, "create_task", fake_create_task)
    monkeypatch.setattr(
        "pallas.core.platform.shard.presence.bot_has_cluster_connection",
        lambda bot_id: bot_id in {10, 20},
    )
    monkeypatch.setattr(
        "pallas.core.platform.shard.presence.bot_has_local_connection",
        lambda bot_id: bot_id == 10,
    )
    await fanout_reply.dispatch_repeater_fanout_payload(
        [10, 20],
        {"group_id": 3, "fanout_bot_ids": [10, 20]},
    )

    assert scheduled == ["repeater_fanout_10_3"]


def test_select_fanout_bot_ids_picks_non_empty_random_subset(monkeypatch):
    monkeypatch.setattr(fanout_reply.random, "randint", lambda low, high: 2)
    monkeypatch.setattr(fanout_reply.random, "sample", lambda ids, count: [33, 11])

    assert fanout_reply.select_fanout_bot_ids([11, 22, 33], max_bots=3) == [11, 33]


def test_select_fanout_bot_ids_honors_zero_as_no_cap(monkeypatch):
    monkeypatch.setattr(fanout_reply.random, "randint", lambda low, high: high)
    monkeypatch.setattr(fanout_reply.random, "sample", lambda ids, count: list(ids))

    assert fanout_reply.select_fanout_bot_ids([11, 22, 33], max_bots=0) == [11, 22, 33]


def test_pick_fanout_plan_assigns_distinct_candidates_before_reuse(monkeypatch):
    bundle = ReplyBundle(
        answer_list=["fallback"],
        answer_keywords="key",
        message_pool=["one", "one。", "two", "three"],
    )
    monkeypatch.setattr(fanout_reply.random.Random, "shuffle", lambda _self, _items: None)

    peers = [10, 20, 30, 40]
    replies = [
        (plan[0][0] if (plan := Responder.pick_fanout_plan(bundle, bot_id, peer_bot_ids=peers)) else None)
        for bot_id in peers
    ]

    assert replies == ["one", "two", "three", None]
    bundle.message_pool[:] = ["好  呀。", "好 呀", "好 呀？", "[CQ:face,id=1]", "[CQ:face,id=2]"]
    assert [Responder.pick_fanout_plan(bundle, bot, peer_bot_ids=peers)[0][0] for bot in peers[:4]] == [
        "好  呀。",
        "好 呀？",
        "[CQ:face,id=1]",
        "[CQ:face,id=2]",
    ]


def test_pick_fanout_plan_skips_excess_bots_for_single_candidate():
    bundle = ReplyBundle(answer_list=["same"], answer_keywords="key", message_pool=["same"])

    assert Responder.pick_fanout_plan(bundle, 10, peer_bot_ids=[10, 20]) == (["same"], "key")
    assert Responder.pick_fanout_plan(bundle, 20, peer_bot_ids=[10, 20]) is None


def test_pick_fanout_plan_skips_excess_bots_when_pool_is_shorter_than_peers(monkeypatch):
    bundle = ReplyBundle(answer_list=["fallback"], answer_keywords="key", message_pool=["one", "two"])
    monkeypatch.setattr(fanout_reply.random.Random, "shuffle", lambda _self, _items: None)

    assert Responder.pick_fanout_plan(bundle, 10, peer_bot_ids=[10, 20, 30])[0] == ["one"]
    assert Responder.pick_fanout_plan(bundle, 20, peer_bot_ids=[10, 20, 30])[0] == ["two"]
    assert Responder.pick_fanout_plan(bundle, 30, peer_bot_ids=[10, 20, 30]) is None


def test_pick_fanout_plan_keeps_repeat_hit_reuse(monkeypatch):
    bundle = ReplyBundle(answer_list=["same"], answer_keywords="key", message_pool=["one"], repeat_hit=True)

    assert Responder.pick_fanout_plan(bundle, 10, peer_bot_ids=[10, 20]) == (["same"], "key")
    assert Responder.pick_fanout_plan(bundle, 20, peer_bot_ids=[10, 20]) == (["same"], "key")


@pytest.mark.asyncio
async def test_run_repeater_reply_for_bot_skips_send_when_plan_is_duplicate(monkeypatch):
    class Config:
        async def is_cooldown(self, _name):
            return True

    payload = {
        "group_id": 3,
        "user_id": 4,
        "message_id": 5,
        "raw_message": "原句",
        "plain_text": "原句",
        "time": 6,
        "fanout_bot_ids": [10, 20],
        "reply_bundle": {
            "answer_list": ["same"],
            "answer_keywords": "key",
            "message_pool": ["same"],
        },
    }
    answer = AsyncMock()
    send = AsyncMock()
    monkeypatch.setattr(fanout_reply, "bot_may_repeater_reply", AsyncMock(return_value=True))
    monkeypatch.setattr(fanout_reply, "BotConfig", lambda *_args, **_kwargs: Config())
    monkeypatch.setattr(fanout_reply.Responder, "pick_fanout_plan", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(fanout_reply.Chat, "answer_from_bundle", answer)
    monkeypatch.setattr(fanout_reply, "send_repeater_answers", send)

    await fanout_reply.run_repeater_reply_for_bot(20, payload)

    answer.assert_not_awaited()
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_list_fanout_bot_ids_keeps_all_eligible_bots_for_random_selection(monkeypatch):
    fanout_reply._FANOUT_BOT_IDS_CACHE.clear()
    monkeypatch.setattr(fanout_reply, "get_repeater_config", lambda: type("C", (), {"fanout_max_bots": 2})())

    async def online_bot_ids(_group_id: int) -> list[int]:
        return [11, 22, 33]

    async def may_reply(_bot_id: int, _group_id: int) -> bool:
        return True

    monkeypatch.setattr(
        "pallas.core.platform.multi_bot.group_fleet_probe.list_group_online_bot_ids",
        online_bot_ids,
    )
    monkeypatch.setattr(fanout_reply, "bot_may_repeater_reply", may_reply)

    assert await fanout_reply.list_fanout_bot_ids(1) == [11, 22, 33]


@pytest.mark.asyncio
async def test_send_repeater_answers_forgets_bot_removed_from_group(monkeypatch):
    import packages.repeater as repeater
    from pallas.core.platform.multi_bot import group_online_cache

    group_id = 626266906
    bot_id = 111

    class FakeConfig:
        async def refresh_cooldown(self, _key: str) -> None:
            return None

        async def security(self) -> bool:
            pytest.fail("媒体故障和退群不应触发语料禁用判断")

    class FakeBot:
        async def send_group_msg(self, **_kwargs):
            if _kwargs["message"] == "limited":
                raise ActionFailed(retcode=1201, wording="too frequently")
            if _kwargs["message"] in ("400", "503"):
                raise ActionFailed(retcode=100, wording=f"HTTP download failed: {_kwargs['message']}")
            raise ActionFailed(retcode=100, message="发送失败，你已被移出该群，请重新加群。")

    async def answers():
        yield "400"
        yield "503"
        yield "reply"

    async def limited_answers():
        yield "limited"
        pytest.fail("限流后应停止发送本轮后续消息")

    async def post_proc(item, *_args):
        return item

    async def no_sleep(_delay):
        return None

    group_online_cache.clear_group_online_cache()
    group_online_cache.remember_local_group_bot(group_id, bot_id)
    fanout_reply._FANOUT_BOT_IDS_CACHE[group_id] = (float("inf"), [bot_id, 222])
    monkeypatch.setattr(fanout_reply, "BotConfig", lambda *_args, **_kwargs: FakeConfig())
    monkeypatch.setattr(fanout_reply, "get_bot", lambda _bot_id: FakeBot())
    monkeypatch.setattr(fanout_reply.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(repeater, "post_proc", post_proc)

    try:
        await fanout_reply.send_repeater_answers(bot_id, group_id, limited_answers())
        assert group_online_cache.recent_local_group_bot_ids(group_id) == [bot_id]
        await fanout_reply.send_repeater_answers(bot_id, group_id, answers(), fanout=True)

        assert group_online_cache.recent_local_group_bot_ids(group_id) == []
        assert group_id not in fanout_reply._FANOUT_BOT_IDS_CACHE
    finally:
        group_online_cache.clear_group_online_cache()
        fanout_reply._FANOUT_BOT_IDS_CACHE.clear()


@pytest.mark.asyncio
async def test_send_repeater_answers_skips_empty_post_processed_message(monkeypatch):
    import packages.repeater as repeater

    class FakeConfig:
        async def refresh_cooldown(self, _key: str) -> None:
            return None

    class FakeBot:
        calls = 0

        async def send_group_msg(self, **_kwargs):
            self.calls += 1

    async def answers():
        yield "expired image"

    async def empty_post_proc(*_args):
        return Message()

    async def no_sleep(_delay):
        return None

    bot = FakeBot()
    monkeypatch.setattr(fanout_reply, "BotConfig", lambda *_args, **_kwargs: FakeConfig())
    monkeypatch.setattr(fanout_reply, "get_bot", lambda _bot_id: bot)
    monkeypatch.setattr(fanout_reply.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(repeater, "post_proc", empty_post_proc)

    await fanout_reply.send_repeater_answers(111, 222, answers())

    assert bot.calls == 0


@pytest.mark.asyncio
async def test_send_repeater_answers_records_corpus_route_once(monkeypatch):
    from pallas.core.platform.ingress import send_queue
    from pallas.product import message_scrub
    from pallas.product.message_scrub import group_extra

    monkeypatch.setattr(message_scrub, "is_message_scrub_enabled", lambda: True)
    monkeypatch.setattr(group_extra, "_bot_snapshot", {111: ("blocked",), 333: ("first",)})
    import packages.repeater as repeater
    from packages.repeater import sticker_followup
    from pallas.product.llm.task_metrics import clear_llm_task_metrics_for_tests, llm_task_metrics_snapshot

    class FakeConfig:
        async def refresh_cooldown(self, _key: str) -> None:
            return None

    class FakeBot:
        calls = 0

        async def send_group_msg(self, **_kwargs):
            self.calls += 1

    async def answers():
        yield "first"
        yield "old-blocked-text"
        group_extra.apply_bot_scrub_extra_local(111, [])
        yield "old-blocked-text"
        yield "second"

    async def pass_proc(item, *_args):
        return Message(item)

    async def no_sticker_followup(*_args, **_kwargs):
        return False

    clock = Mock()
    clock.monotonic.return_value = 0
    monkeypatch.setattr(fanout_reply, "time", clock)
    monkeypatch.setattr(fanout_reply, "_fanout_slots", {})
    monkeypatch.setattr(send_queue, "time", clock)
    elapsed = 5

    async def advance(_delay):
        clock.monotonic.return_value += elapsed

    bot = FakeBot()
    monkeypatch.setattr(fanout_reply, "BotConfig", lambda *_args, **_kwargs: FakeConfig())
    monkeypatch.setattr(fanout_reply, "get_bot", lambda _bot_id: bot)
    monkeypatch.setattr(fanout_reply.asyncio, "sleep", advance)
    monkeypatch.setattr(repeater, "post_proc", pass_proc)
    monkeypatch.setattr(sticker_followup, "maybe_send_repeater_sticker_followup", no_sticker_followup)

    clear_llm_task_metrics_for_tests()
    try:
        await fanout_reply.send_repeater_answers(111, 222, answers())
        assert bot.calls == 3
        elapsed = 9
        await fanout_reply.send_repeater_answers(111, 222, answers(), fanout=True)
        assert bot.calls == 3
        snap = llm_task_metrics_snapshot()
        assert snap["by_task"]["other"]["route_counts"] == {"corpus_select": 1}
        elapsed = 0
        for account in (111, 112, 113):
            await fanout_reply.send_repeater_answers(account, 222, answers(), fanout=True)
        assert bot.calls == 7
        clock.monotonic.return_value += 10
        await fanout_reply.send_repeater_answers(111, 222, answers(), fanout=True)
        assert bot.calls == 11
    finally:
        clear_llm_task_metrics_for_tests()


@pytest.mark.asyncio
async def test_send_repeater_answers_registers_sent_message_for_reply_context(monkeypatch):
    import packages.repeater as repeater
    from packages.repeater import message_payload

    monkeypatch.setattr(message_payload, "_invalid_media", {})
    expired = Message("[CQ:image,file=expired]")
    attempts = []

    class FakeConfig:
        async def refresh_cooldown(self, _key: str) -> None:
            return None

    class FakeBot:
        async def send_group_msg(self, **_kwargs):
            if _kwargs["message"] == expired:
                attempts.append(1)
                raise ActionFailed(retcode=100, message="HTTP download failed: 400")
            return {"message_id": 70001}

    from collections import OrderedDict
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from packages.repeater.responder import PreparedReplies
    from pallas.core.platform.ingress import repeater_timeline as timeline

    monkeypatch.setattr(timeline, "_preview_enabled", True)
    monkeypatch.setattr(timeline, "_previews", {})
    monkeypatch.setattr(timeline, "records", OrderedDict())
    source = SimpleNamespace(group_id=20002, self_id=10001, message_id=-700)
    timeline.begin(source)
    timeline.capture_source(source, "群友原话")

    confirm = AsyncMock()
    prepared = PreparedReplies(
        [Message("原句"), expired, expired], confirm, "trigger", "answer", source_message_id=-700
    )

    async def pass_proc(item, *_args):
        return Message("复读回复") if str(item) == "原句" else item

    async def no_sleep(_delay):
        return None

    recorder = Mock()
    monkeypatch.setattr(fanout_reply, "BotConfig", lambda *_args, **_kwargs: FakeConfig())
    monkeypatch.setattr(fanout_reply, "get_bot", lambda _bot_id: FakeBot())
    monkeypatch.setattr(fanout_reply.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(repeater, "post_proc", pass_proc)
    monkeypatch.setattr("pallas.product.llm.bot_reply_context.record_bot_reply_context", recorder)

    await fanout_reply.send_repeater_answers(10001, 20002, prepared)
    assert attempts == [1]
    confirm.assert_awaited_once_with(Message("复读回复"), 70001)
    preview = timeline.snapshot_message_preview((20002, -700, 10001))
    assert preview is not None
    assert preview["source"] == "群友原话"
    assert preview["delivered"] == ["复读回复"]
    timeline.configure_message_preview(False)

    recorder.assert_called_once_with(
        group_id=20002,
        bot_id=10001,
        message_id=70001,
        text="复读回复",
    )
    from packages.repeater import responder
    from pallas.core.platform.ingress import reply_coordination
    from pallas.core.platform.ingress.reply_coordination import claim_reply

    monkeypatch.setattr(reply_coordination, "_claims", OrderedDict())
    monkeypatch.setattr(reply_coordination, "_traces", OrderedDict())
    blocked = PreparedReplies([Message("原句")], confirm, "trigger", "answer", source_message_id=-701)
    assert claim_reply(20002, -701, 10002, "agent")
    await fanout_reply.send_repeater_answers(10001, 20002, blocked)
    confirm.assert_awaited_once()
    assert claim_reply(20003, -701, 10001, "fanout")
    assert claim_reply(20003, -701, 10002, "fanout")
    assert not claim_reply(20003, -701, 10002, "fanout")
    assert not claim_reply(20003, -701, 10003, "agent")
    assert reply_coordination.decision_trace(20002, -701)[10001]["claim"] == "yield_repeater"
    with monkeypatch.context() as clock:
        later = reply_coordination.time.monotonic() + 121
        clock.setattr(reply_coordination, "time", Mock(monotonic=lambda: later))
        assert not reply_coordination.decision_trace(20002, -701)
        assert claim_reply(20002, -701, 10001, "repeater")

    async def restrict_scope(_delay):
        monkeypatch.setattr(responder.plugin_config, "corpus_share_mode", "sharing_groups")

    monkeypatch.setattr("pallas.product.sharing_groups.resolve_shared_group_ids", lambda *_: {20002})
    monkeypatch.setattr(fanout_reply.asyncio, "sleep", restrict_scope)
    await fanout_reply.send_repeater_answers(10001, 20002, prepared, fanout=True)
    confirm.assert_awaited_once()

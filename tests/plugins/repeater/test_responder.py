import asyncio
from collections import defaultdict, deque
from operator import itemgetter
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest

from pallas.core.platform.shard.repeater_ingress_metrics import (
    clear_repeater_ingress_metrics_for_tests,
    repeater_ingress_metrics_snapshot,
)


class _Config:
    def __init__(self, value: int):
        self._value = value

    async def drunkenness(self) -> int:
        return self._value


def _pick_weighted_max(seq, weights):
    return [seq[weights.index(max(weights))]]


@pytest.mark.asyncio
async def test_expansion_survives_cancelled_waiter_without_reusing_finished_snapshot(monkeypatch):
    from pallas.core.foundation.db.repository_pg.context_repo import PgContextRepository

    repo = PgContextRepository()
    started = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def load(word, *, expand):
        calls.append(word)
        started.set()
        await release.wait()
        return len(calls)

    monkeypatch.setattr(repo, "_find_by_keywords_for_reply_snapshot", load)
    first = asyncio.create_task(repo.expand_reply_snapshot("短词"))
    await started.wait()
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    release.set()
    assert await repo.expand_reply_snapshot("短词") == 1
    assert await repo.expand_reply_snapshot("短词") == 2


def test_reply_cache_isolates_account_group_and_disabled_entries(monkeypatch):
    from packages.repeater import bundle_cache as cache

    monkeypatch.setattr(cache, "_CACHE", {})
    monkeypatch.setattr(cache, "repeater_bundle_cache_ttl_sec", lambda: 8)
    monkeypatch.setattr(cache, "repeater_bundle_negative_cache_ttl_sec", lambda: 20)
    key = (11, 22, "原话", "关键词")
    miss = (False, False, None)
    cache.store_cached_reply_miss(*key)
    assert cache.lookup_cached_reply_bundle(*key) == (True, True, None)
    assert cache.lookup_cached_reply_bundle(11, 33, *key[2:]) == miss
    assert cache.lookup_cached_reply_bundle(12, 22, *key[2:]) == miss
    monkeypatch.setattr(cache, "repeater_bundle_negative_cache_ttl_sec", lambda: 0)
    assert cache.lookup_cached_reply_bundle(*key) == miss
    cache.store_cached_reply_bundle(*key, "回复")
    assert cache.lookup_cached_reply_bundle(*key) == (True, False, "回复")
    monkeypatch.setattr(cache, "repeater_bundle_negative_cache_ttl_sec", lambda: 20)
    monkeypatch.setattr(cache, "repeater_bundle_cache_ttl_sec", lambda: 0)
    assert cache.lookup_cached_reply_bundle(*key) == miss


@pytest.mark.asyncio
async def test_bundle_lookup_tracks_corpus_scope(monkeypatch):
    from packages.repeater import bundle_cache, bundle_lookup, responder

    monkeypatch.setattr(bundle_cache, "_CACHE", {})
    monkeypatch.setattr(bundle_cache, "repeater_bundle_cache_ttl_sec", lambda: 8)
    monkeypatch.setattr(bundle_cache, "repeater_bundle_negative_cache_ttl_sec", lambda: 20)
    monkeypatch.setattr(responder.plugin_config, "corpus_share_mode", "global")
    members = {11}
    monkeypatch.setattr("pallas.product.sharing_groups.resolve_shared_group_ids", lambda *_: members.copy())
    data = SimpleNamespace(group_id=11, bot_id=22, raw_message="原话", keywords="关键词")
    chat = SimpleNamespace(chat_data=data, find_reply_bundle=AsyncMock(side_effect=["全局", None, "互通"]))
    lookup = bundle_lookup.find_reply_bundle_bounded
    assert await lookup(chat) == "全局"
    with patch.object(responder.plugin_config, "repeater_group_overrides", {"11": {"repeater_answer_enabled": False}}):
        assert await lookup(chat) is None
        assert responder.plugin_config.for_group(12).repeater_answer_enabled
    with pytest.raises(ValueError):
        type(responder.plugin_config)(repeater_group_overrides={"11": {"corpus_share_mode": "global"}})
    with patch.object(responder.plugin_config, "repeater_answer_enabled", False):
        assert await lookup(chat) is None
    monkeypatch.setattr(responder.plugin_config, "corpus_share_mode", "sharing_groups")
    assert await lookup(chat) is None
    assert await lookup(chat) is None
    members.add(33)
    assert await lookup(chat) == "互通"
    members.remove(33)
    assert await lookup(chat) is None

    async def revoke():
        members.remove(44)
        return "过期"

    members.add(44)
    chat.find_reply_bundle = revoke
    assert await lookup(chat) is None
    assert await lookup(chat) is None

    chat.find_reply_bundle = AsyncMock(side_effect=[TimeoutError(), "恢复"])
    data.raw_message = "超时重试"
    assert await lookup(chat) is None
    assert await lookup(chat) == "恢复"


@pytest.mark.asyncio
@pytest.mark.parametrize("layer", ["composite", "snapshot"])
async def test_invalidated_corpus_query_cannot_replace_new_result(layer, monkeypatch):
    from pallas.core.foundation.db.repository_pg import lifecycle
    from pallas.product.corpus import find_cache

    monkeypatch.setattr("pallas.core.foundation.db.pool_budget.pg_pool_under_pressure", lambda **_: False)
    if layer == "snapshot":
        lookup = lifecycle.cached_reply_query_snapshot
        invalidate = lifecycle.clear_reply_query_snapshot_cache
    else:
        lookup = find_cache.cached_find_by_keywords_for_reply
        invalidate = find_cache.invalidate_find_cache
    key = "查询期间更新语料"
    started = asyncio.Event()
    release = asyncio.Event()

    async def old_read(_):
        started.set()
        await release.wait()
        return "旧"

    fresh = AsyncMock(return_value="新")
    await invalidate(key)
    pending = asyncio.create_task(lookup(key, old_read))
    try:
        await asyncio.wait_for(started.wait(), 1)
        await invalidate(key)
        assert await asyncio.wait_for(lookup(key, fresh), 1) == "新"
        release.set()
        await pending
        assert await lookup(key, fresh) == "新"
        fresh.assert_awaited_once()
    finally:
        release.set()
        await pending
        await invalidate(key)

    inflight = lifecycle._reply_query_snapshot_inflight if layer == "snapshot" else find_cache._reply_find_inflight
    started.clear()
    release.clear()
    pending = asyncio.create_task(lookup(key, old_read))
    await asyncio.wait_for(started.wait(), 1)
    shared = inflight[key]
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    release.set()
    await asyncio.wait_for(asyncio.shield(shared), 1)
    await asyncio.sleep(0)
    assert key not in inflight
    assert await lookup(key, fresh) == "旧"
    await invalidate(key)

    started.clear()
    release.clear()
    pending = asyncio.create_task(lookup(key, old_read))
    await asyncio.wait_for(started.wait(), 1)
    survivor = asyncio.create_task(lookup(key, fresh))
    await asyncio.sleep(0)
    pending.cancel()
    release.set()
    await asyncio.gather(pending, return_exceptions=True)
    assert await survivor == "旧"
    await invalidate(key)
    with pytest.raises(ValueError):
        await lookup(key, AsyncMock(side_effect=ValueError("失败")))
    assert key not in inflight
    assert await lookup(key, fresh) == "新"
    await invalidate(key)

    if layer == "composite":
        from pallas.core.platform.ingress.hotpath_metrics import hotpath_metrics_snapshot

        before = hotpath_metrics_snapshot()
        empty = AsyncMock(return_value=None)
        assert await lookup(key, empty) is None
        assert await lookup(key, empty) is None
        empty.assert_awaited_once()
        await invalidate(key, reason="prefetch")
        after = hotpath_metrics_snapshot()
        for counter in ("corpus_miss", "corpus_negative_hit", "corpus_invalidated_prefetch"):
            assert after[counter] == before[counter] + 1
        assert after["corpus_inflight"] == before["corpus_inflight"]
    else:
        monkeypatch.setattr("pallas.product.corpus.reply_perf_config.reply_snapshot_query_timeout_sec", lambda: 0.01)
        assert await lookup(key, lambda _: asyncio.sleep(10)) is None
        assert key not in inflight
        assert find_cache.reply_db_fail_active(key)
        await find_cache.invalidate_find_cache(key)
        assert await lookup(key, fresh) == "新"
        await invalidate(key)


@pytest.mark.asyncio
async def test_context_find_repeat_detection():
    from packages.repeater.responder import Responder

    group_id = 111
    bot_id = 222
    raw_message = "repeat_me"
    keywords = "repeat_kw"
    chat_data = SimpleNamespace(
        group_id=group_id,
        raw_message=raw_message,
        keywords=keywords,
        bot_id=bot_id,
        keywords_len=2,
        to_me=False,
        is_image=False,
    )
    config = _Config(0)
    reply_dict = defaultdict(lambda: defaultdict(list))
    reply_dict[group_id][bot_id] = [{"reply": "other", "reply_keywords": "other"}]
    message_dict = defaultdict(list)
    human = 90001
    message_dict[group_id] = [
        SimpleNamespace(raw_message="x", user_id=human),
        SimpleNamespace(raw_message=raw_message, user_id=human),
        SimpleNamespace(raw_message=raw_message, user_id=human),
    ]
    recent_topics = defaultdict(lambda: deque(maxlen=16))

    try:
        with (
            patch("packages.repeater.responder.get_bots", return_value={}),
            patch("packages.repeater.responder.context_repo.find_by_keywords", new_callable=AsyncMock) as mock_find_one,
        ):
            result = await Responder._context_find(
                cast("Any", chat_data),
                cast("Any", config),
                reply_dict,
                message_dict,
                recent_topics,
            )
            assert result == ([raw_message], keywords)
            mock_find_one.assert_not_called()

            # 群内还没有任何 Bot 回复记录时也应允许首次复读
            reply_dict[group_id][bot_id] = []
            result = await Responder._context_find(
                cast("Any", chat_data),
                cast("Any", config),
                reply_dict,
                message_dict,
                recent_topics,
            )
            assert result == ([raw_message], keywords)
            mock_find_one.assert_not_called()

            # 复读判定必须先于候选缓存/负缓存
            from packages.repeater import bundle_lookup
            from packages.pb_webui.ingress_metrics_history import _sample
            from pallas.core.platform.ingress import hotpath_metrics

            hotpath_metrics.clear_hotpath_metrics_for_tests()
            from packages.repeater import reply_preparation

            with patch.object(reply_preparation, "repeater_can_attempt_reply") as ready:
                event = SimpleNamespace(self_id=bot_id, group_id=group_id)
                result = await reply_preparation.prepare_repeater_reply(event, None, plain_body="？")
                assert result.bundle is None
                ready.assert_not_awaited()

            class _FakeChat:
                def __init__(self) -> None:
                    self.chat_data = chat_data

                def repeat_decision(self):
                    return Responder.repeat_bundle(chat_data, reply_dict, message_dict)

                async def find_reply_bundle(self):
                    raise AssertionError("repeat decision must run before bundle cache/lookup")

            with (
                patch.object(
                    bundle_lookup,
                    "lookup_cached_reply_bundle",
                    side_effect=AssertionError("cache must not short-circuit repeat"),
                ),
            ):
                with patch("packages.repeater.responder.plugin_config.repeater_answer_enabled", False):
                    bundle = await bundle_lookup.find_reply_bundle_bounded(cast("Any", _FakeChat()))
                with patch("packages.repeater.responder.plugin_config.repeater_repeat_enabled", False):
                    assert Responder.repeat_bundle(chat_data, reply_dict, message_dict) == (False, None)
                assert bundle is not None
                assert bundle.repeat_hit is True
                assert bundle.pick_path == "continuous_repeat"
                assert bundle.answer_list == [raw_message]
                sample = _sample({"hotpath": hotpath_metrics.hotpath_metrics_snapshot()}, ts=1)
                assert sample["bundle_repeat_bypass"] == 1
                assert sample["bundle_cache_miss"] == 0
            chat_data.user_id = 999
            with patch.object(Responder, "_repeat_ignore_user_ids", return_value={999}):
                assert Responder.repeat_bundle(chat_data, reply_dict, message_dict) == (False, None)
                chat_data.user_id = human
                message_dict[group_id].insert(-1, SimpleNamespace(user_id=999, raw_message="noise"))
                assert Responder.repeat_bundle(chat_data, reply_dict, message_dict)[0]
                message_dict[group_id].append(SimpleNamespace(user_id=human, raw_message="noise"))
                assert Responder.repeat_bundle(chat_data, reply_dict, message_dict) == (False, None)
    finally:
        reply_dict.clear()
        message_dict.clear()
        recent_topics.clear()


@pytest.mark.asyncio
async def test_context_find_repeat_not_triggered_when_tail_is_only_bots():
    """尾部相同句来自本进程其它 Bot QQ 时不应判为复读。"""
    from packages.repeater.responder import Responder

    group_id = 201
    bot_id = 202
    other_bot_qq = 203
    raw_message = "same_line"
    keywords = "kw"
    chat_data = SimpleNamespace(
        group_id=group_id,
        raw_message=raw_message,
        plain_text=raw_message,
        keywords=keywords,
        bot_id=bot_id,
        keywords_len=1,
        to_me=False,
        is_image=False,
        is_plain_text=True,
    )
    config = _Config(0)
    reply_dict = defaultdict(lambda: defaultdict(list))
    reply_dict[group_id][bot_id] = [{"reply": "other", "reply_keywords": "other"}]
    human = 90002
    message_dict = defaultdict(list)
    message_dict[group_id] = [
        SimpleNamespace(raw_message="noise", user_id=human),
        SimpleNamespace(raw_message=raw_message, user_id=other_bot_qq),
        SimpleNamespace(raw_message=raw_message, user_id=other_bot_qq),
    ]
    recent_topics = defaultdict(lambda: deque(maxlen=16))
    fake_bot = SimpleNamespace(self_id=other_bot_qq)

    try:
        with (
            patch("packages.repeater.responder.get_bots", return_value={"b1": fake_bot}),
            patch(
                "packages.repeater.responder.context_repo.find_by_keywords_for_reply",
                new_callable=AsyncMock,
                return_value=None,
                create=True,
            ) as mock_find,
        ):
            result = await Responder._context_find(
                cast("Any", chat_data),
                cast("Any", config),
                reply_dict,
                message_dict,
                recent_topics,
            )
            assert result is None
            mock_find.assert_called_once()
    finally:
        reply_dict.clear()
        message_dict.clear()
        recent_topics.clear()


@pytest.mark.asyncio
async def test_context_find_repeat_skips_repeat_ignore_user_ids_config():
    """配置 repeat_ignore_user_ids 中的 QQ 不计入复读条数。"""
    from packages.repeater import responder as responder_mod
    from packages.repeater.responder import Responder

    group_id = 301
    bot_id = 302
    external_bot = 303303
    raw_message = "line"
    keywords = "kw2"
    chat_data = SimpleNamespace(
        group_id=group_id,
        raw_message=raw_message,
        plain_text=raw_message,
        keywords=keywords,
        bot_id=bot_id,
        keywords_len=1,
        to_me=False,
        is_image=False,
        is_plain_text=True,
    )
    config = _Config(0)
    reply_dict = defaultdict(lambda: defaultdict(list))
    reply_dict[group_id][bot_id] = [{"reply": "other", "reply_keywords": "other"}]
    human = 90003
    message_dict = defaultdict(list)
    message_dict[group_id] = [
        SimpleNamespace(raw_message="noise", user_id=human),
        SimpleNamespace(raw_message=raw_message, user_id=external_bot),
        SimpleNamespace(raw_message=raw_message, user_id=external_bot),
    ]
    recent_topics = defaultdict(lambda: deque(maxlen=16))

    try:
        with (
            patch.object(responder_mod.plugin_config, "repeat_ignore_user_ids", [external_bot]),
            patch("packages.repeater.responder.get_bots", return_value={}),
            patch(
                "packages.repeater.responder.context_repo.find_by_keywords_for_reply",
                new_callable=AsyncMock,
                return_value=None,
                create=True,
            ) as mock_find,
        ):
            result = await Responder._context_find(
                cast("Any", chat_data),
                cast("Any", config),
                reply_dict,
                message_dict,
                recent_topics,
            )
            assert result is None
            mock_find.assert_called_once()
    finally:
        reply_dict.clear()
        message_dict.clear()
        recent_topics.clear()


@pytest.mark.asyncio
async def test_context_find_returns_none_no_context():
    from packages.repeater.responder import Responder

    group_id = 123
    bot_id = 456
    chat_data = SimpleNamespace(
        group_id=group_id,
        raw_message="hello",
        keywords="hello_kw",
        bot_id=bot_id,
        keywords_len=1,
        to_me=False,
        is_image=False,
    )
    config = _Config(0)
    reply_dict = defaultdict(lambda: defaultdict(list))
    message_dict = defaultdict(list)
    recent_topics = defaultdict(lambda: deque(maxlen=16))

    try:
        with patch(
            "packages.repeater.responder.context_repo.find_by_keywords_for_reply",
            new_callable=AsyncMock,
            return_value=None,
            create=True,
        ):
            result = await Responder._context_find(
                cast("Any", chat_data),
                cast("Any", config),
                reply_dict,
                message_dict,
                recent_topics,
            )
            assert result is None
    finally:
        reply_dict.clear()
        message_dict.clear()
        recent_topics.clear()


@pytest.mark.asyncio
async def test_context_find_skips_repo_lookup_when_keywords_empty():
    from packages.repeater.responder import Responder

    group_id = 124
    bot_id = 457
    chat_data = SimpleNamespace(
        group_id=group_id,
        raw_message="[CQ:image,url=x]",
        keywords="",
        bot_id=bot_id,
        keywords_len=0,
        to_me=False,
        is_image=False,
    )
    config = _Config(0)
    reply_dict = defaultdict(lambda: defaultdict(list))
    message_dict = defaultdict(list)
    recent_topics = defaultdict(lambda: deque(maxlen=16))

    try:
        with patch(
            "packages.repeater.responder.context_repo.find_by_keywords_for_reply",
            new_callable=AsyncMock,
            create=True,
        ) as mock_find_reply:
            result = await Responder._context_find(
                cast("Any", chat_data),
                cast("Any", config),
                reply_dict,
                message_dict,
                recent_topics,
            )
            assert result is None
            mock_find_reply.assert_not_called()
    finally:
        reply_dict.clear()
        message_dict.clear()
        recent_topics.clear()


@pytest.mark.asyncio
async def test_context_find_skips_repo_lookup_for_long_non_plain_raw_keywords():
    from packages.repeater.responder import Responder

    group_id = 125
    bot_id = 458
    raw_message = "[CQ:json,data=" + ("x" * 320) + "]"
    chat_data = SimpleNamespace(
        group_id=group_id,
        raw_message=raw_message,
        keywords=raw_message,
        bot_id=bot_id,
        keywords_len=0,
        to_me=False,
        is_image=False,
        is_plain_text=False,
    )
    config = _Config(0)
    reply_dict = defaultdict(lambda: defaultdict(list))
    message_dict = defaultdict(list)
    recent_topics = defaultdict(lambda: deque(maxlen=16))

    try:
        with patch(
            "packages.repeater.responder.context_repo.find_by_keywords_for_reply",
            new_callable=AsyncMock,
            create=True,
        ) as mock_find_reply:
            result = await Responder._context_find(
                cast("Any", chat_data),
                cast("Any", config),
                reply_dict,
                message_dict,
                recent_topics,
            )
            assert result is None
            mock_find_reply.assert_not_called()
    finally:
        reply_dict.clear()
        message_dict.clear()
        recent_topics.clear()


@pytest.mark.asyncio
async def test_context_find_skips_repo_lookup_for_short_plain_text_noise():
    from packages.repeater.responder import Responder

    group_id = 126
    bot_id = 459
    chat_data = SimpleNamespace(
        group_id=group_id,
        raw_message="草",
        plain_text="草",
        keywords="草",
        bot_id=bot_id,
        keywords_len=1,
        to_me=False,
        is_image=False,
        is_plain_text=True,
    )
    config = _Config(0)
    reply_dict = defaultdict(lambda: defaultdict(list))
    message_dict = defaultdict(list)
    recent_topics = defaultdict(lambda: deque(maxlen=16))

    try:
        with patch(
            "packages.repeater.responder.context_repo.find_by_keywords_for_reply",
            new_callable=AsyncMock,
            create=True,
        ) as mock_find_reply:
            result = await Responder._context_find(
                cast("Any", chat_data),
                cast("Any", config),
                reply_dict,
                message_dict,
                recent_topics,
            )
            assert result is None
            mock_find_reply.assert_not_called()
    finally:
        reply_dict.clear()
        message_dict.clear()
        recent_topics.clear()


@pytest.mark.asyncio
async def test_context_find_keeps_to_me_short_plain_text_lookup():
    from packages.repeater.responder import Responder

    group_id = 127
    bot_id = 460
    chat_data = SimpleNamespace(
        group_id=group_id,
        raw_message="牛牛",
        plain_text="牛牛",
        keywords="牛牛",
        bot_id=bot_id,
        keywords_len=1,
        to_me=True,
        is_image=False,
        is_plain_text=True,
    )
    config = _Config(0)
    reply_dict = defaultdict(lambda: defaultdict(list))
    message_dict = defaultdict(list)
    recent_topics = defaultdict(lambda: deque(maxlen=16))

    try:
        with patch(
            "packages.repeater.responder.context_repo.find_by_keywords_for_reply",
            new_callable=AsyncMock,
            return_value=None,
            create=True,
        ) as mock_find_reply:
            result = await Responder._context_find(
                cast("Any", chat_data),
                cast("Any", config),
                reply_dict,
                message_dict,
                recent_topics,
            )
            assert result is None
            mock_find_reply.assert_called_once_with("牛牛")
    finally:
        reply_dict.clear()
        message_dict.clear()
        recent_topics.clear()


@pytest.mark.asyncio
async def test_context_find_threshold_filtering():
    from packages.repeater.responder import Responder
    from pallas.core.foundation.db import Answer, Context

    group_id = 789
    bot_id = 321
    chat_data = SimpleNamespace(
        group_id=group_id,
        raw_message="ctx_input",
        plain_text="ctx_input",
        keywords="ctx_kw",
        bot_id=bot_id,
        keywords_len=1,
        to_me=False,
        is_image=False,
        is_plain_text=True,
    )
    config = _Config(0)
    low_answer = Answer(keywords="ans_low", group_id=group_id, count=1, time=1, messages=["low_msg"])
    high_answer = Answer(keywords="ans_high", group_id=group_id, count=3, time=1, messages=["high_msg"])
    context = Context.model_construct(
        keywords="ctx_kw", time=1, trigger_count=1, answers=[low_answer, high_answer], ban=[], clear_time=0
    )
    reply_dict = defaultdict(lambda: defaultdict(list))
    message_dict = defaultdict(list)
    message_dict[group_id] = []
    recent_topics = defaultdict(lambda: deque(maxlen=16))
    recent_topics[group_id] = deque(maxlen=16)

    try:
        with (
            patch(
                "packages.repeater.responder.context_repo.find_by_keywords_for_reply",
                new_callable=AsyncMock,
                return_value=context,
                create=True,
            ),
            patch(
                "packages.repeater.responder.BanManager.find_ban_keywords",
                new_callable=AsyncMock,
                return_value=set(),
            ),
            patch(
                "pallas.product.persona.resolve_persona_for_message",
                new_callable=AsyncMock,
                return_value=SimpleNamespace(
                    reply_bias=1.0,
                    speak_bias=1.0,
                    chaos_bias=0.0,
                    warmth=0.0,
                    assertiveness=0.0,
                    bluntness=0.0,
                    harsh_msg_ratio=0.0,
                    polite_msg_ratio=0.0,
                    tone="neutral",
                    length_pref="any",
                ),
            ),
            patch(
                "pallas.product.persona.loader.load_affect_triggers",
                new_callable=AsyncMock,
                return_value=[],
            ),
            patch("packages.repeater.activity_gate.group_has_hosted_activity", return_value=False),
            patch("packages.repeater.responder.random.choices", side_effect=lambda seq, **kw: [seq[-1]]),
            patch("packages.repeater.responder.random.choice", side_effect=lambda seq: seq[0]),
            patch.object(Responder, "CROSS_GROUP_THRESHOLD", 2),
            patch("packages.repeater.responder.plugin_config.corpus_share_mode", "global"),
            patch("packages.repeater.responder.random.random", return_value=1.0),
        ):
            result = await Responder._context_find(
                cast("Any", chat_data),
                cast("Any", config),
                reply_dict,
                message_dict,
                recent_topics,
            )
            assert result == (["high_msg"], "ans_high")
            from packages.repeater.candidates import CandidatePolicy
            from packages.repeater.decision import DecisionSnapshot
            from packages.repeater.ranking import RankingContext
            from pallas.product.persona.model import ResolvedPersona

            policy = CandidatePolicy(group_id, "ctx_kw", 2, 2, False, None, set(), set())
            ranking = RankingContext(ResolvedPersona(), "normal", 0, [], [])
            snapshot = DecisionSnapshot(context.answers, policy, [], ranking)
            candidates, selection = Responder.replay_snapshot(snapshot, lambda a: a.messages, seed=17)
            assert selection and selection.plan == result
            assert candidates.reasons == ["count", None]
            assert candidates.answers == {"ans_high": high_answer}
            foreign = high_answer.model_copy(update={"group_id": 80, "messages": ["好呀", "[CQ:at,qq=123]"]})
            context.answers = [foreign, foreign.model_copy()]
            args = (chat_data, config, reply_dict, message_dict, recent_topics)
            from pallas.core.platform.ingress.hotpath_metrics import hotpath_metrics_snapshot

            before = hotpath_metrics_snapshot().get("bundle_reject_sources", 0)
            assert await Responder.find_reply_bundle(*args) is None
            assert hotpath_metrics_snapshot()["bundle_reject_sources"] == before + 1
            context.answers[1] = foreign.model_copy(update={"group_id": 81, "messages": ["[CQ:mface,emoji_id=bad]"]})
            assert await Responder.find_reply_bundle(*args) is None
            context.answers[1] = foreign.model_copy(update={
                "group_id": 81,
                "messages": ["[CQ:at,qq=all]", "[CQ:mface,emoji_id=bad]", "另一句", "多行\n内容", "刚说过", "刚说过。", "好呀。"],
            })
            reply_dict[group_id][bot_id].append({"reply": "刚说过", "reply_keywords": "other"})
            bundle = await Responder.find_reply_bundle(*args)
            assert bundle is not None
            assert bundle.message_pool == ["好呀", "另一句"]
            assert bundle.answer_list == ["好呀"]
            assert bundle.reply_source == "cross_group"
            import random

            state = random.getstate()
            first = await Responder.find_reply_bundle(*args, seed=17)
            assert first == await Responder.find_reply_bundle(*args, seed=17)
            assert first and first.message_pool == bundle.message_pool
            assert random.getstate() == state
            expanded = context.model_copy()
            context.answers = [foreign]
            with (
                patch("pallas.product.corpus.reply_perf_config.reply_query_caps", return_value=(6, 1)),
                patch("packages.repeater.responder.context_repo.expand_reply_snapshot", create=True,
                      new=AsyncMock(return_value=expanded)) as expand,
                patch("packages.repeater.responder.pg_pool_under_pressure", side_effect=lambda threshold: threshold < .5) as pressure,
            ):
                assert await Responder.find_reply_bundle(*args) is None
                expand.assert_not_awaited()
                pressure.side_effect = None
                pressure.return_value = False
                with patch("pallas.product.persona.scorer.scaled_answer_threshold", return_value=3):
                    context.answers = [low_answer]
                    assert await Responder.find_reply_bundle(*args) is None
                    expand.assert_not_awaited()
                    context.answers = [foreign]
                    result = await Responder.find_reply_bundle(*args)
                assert result and result.message_pool == ["好呀", "另一句"]
                expand.assert_awaited_once()
                with patch("pallas.product.persona.scorer.scaled_answer_threshold", return_value=4):
                    assert await Responder.find_reply_bundle(chat_data, _Config(1), *args[2:]) is not None
                with (
                    patch("packages.repeater.responder.plugin_config.corpus_share_mode", "sharing_groups"),
                    patch("pallas.product.sharing_groups.resolve_shared_group_ids", return_value={group_id, 80}),
                ):
                    assert await Responder.find_reply_bundle(*args) is None
                chat_data.reply_query_unavailable = False
                expand.side_effect = TimeoutError
                assert await Responder.find_reply_bundle(*args) is None
                assert chat_data.reply_query_unavailable
            context.answers = expanded.answers
            with patch("packages.repeater.responder.plugin_config.corpus_share_mode", "group_only"):
                assert await Responder.find_reply_bundle(*args) is None
                context.answers.append(high_answer)
                assert (await Responder.find_reply_bundle(*args)).message_pool == ["high_msg"]
                context.answers.pop()
            with (
                patch("packages.repeater.responder.plugin_config.corpus_share_mode", "sharing_groups"),
                patch("pallas.product.sharing_groups.resolve_shared_group_ids", return_value={group_id, 80}),
            ):
                assert await Responder.find_reply_bundle(*args) is None
    finally:
        reply_dict.clear()
        message_dict.clear()
        recent_topics.clear()


@pytest.mark.asyncio
async def test_reply_post_proc_via_responder():
    from packages.repeater.responder import Responder

    group_id = 555
    bot_id = 666
    reply_dict = defaultdict(lambda: defaultdict(list))
    reply_lock = asyncio.Lock()
    reply_dict[group_id][bot_id] = [
        {
            "time": 1,
            "pre_raw_message": "a",
            "pre_keywords": "a",
            "reply": "old",
            "reply_keywords": "a",
        }
    ]

    try:
        ok = await Responder.reply_post_proc("old", "new", bot_id, group_id, reply_dict, reply_lock)
        assert ok is True
        assert reply_dict[group_id][bot_id][0]["reply"] == "new"
    finally:
        reply_dict.clear()


def test_reload_updates_existing_group_windows_and_learning(monkeypatch):
    from packages.repeater import config, responder
    from packages.repeater.ban_manager import BanManager
    from packages.repeater.message_store import MessageStore
    from packages.repeater.model import Chat
    from packages.repeater.speaker import Speaker

    old = responder.plugin_config
    monkeypatch.setattr(Chat, "_recent_topics", {1: deque("abc", maxlen=3)})
    monkeypatch.setattr(Speaker, "_recent_speak", {1: deque("abc", maxlen=3)})
    try:
        config.sync_repeater_runtime_constants(old.model_copy(update={
            "topics_size": 2, "duplicate_reply": 1, "save_count_threshold": 345, "cross_group_threshold": 17,
        }))
        assert list(Chat._recent_topics[1]) == ["b", "c"]
        assert list(Speaker._recent_speak[1]) == ["c"]
        assert MessageStore.SAVE_COUNT_THRESHOLD == 345
        assert BanManager.CROSS_GROUP_THRESHOLD == 17
    finally:
        config.sync_repeater_runtime_constants(old)


def test_choose_reply_mode_prefers_ghost_when_chaos_bias_is_high():
    from packages.repeater.responder import Responder
    from pallas.product.persona.model import ResolvedPersona

    persona = ResolvedPersona(chaos_bias=0.85)
    assert Responder._choose_reply_mode(persona, group_activity=0.95, to_me=False) == "ghost"


def test_choose_reply_mode_prefers_god_for_low_chaos_active_group():
    from packages.repeater.responder import Responder
    from pallas.product.persona.model import ResolvedPersona

    persona = ResolvedPersona(chaos_bias=0.05, reply_bias=1.15, warmth=0.1)
    assert Responder._choose_reply_mode(persona, group_activity=0.9, to_me=False) == "god"


def test_choose_reply_mode_keeps_normal_when_called_to_me():
    from packages.repeater.responder import Responder
    from pallas.product.persona.model import ResolvedPersona

    persona = ResolvedPersona(chaos_bias=0.9, reply_bias=1.2)
    assert Responder._choose_reply_mode(persona, group_activity=1.0, to_me=True) == "normal"


def test_roll_active_mode_is_occasional():
    from unittest.mock import patch

    from packages.repeater.responder import Responder

    with patch("packages.repeater.responder.random.random", return_value=0.99):
        assert Responder._roll_active_mode("god") == "normal"
        assert Responder._roll_active_mode("ghost") == "normal"
    with patch("packages.repeater.responder.random.random", return_value=0.0):
        assert Responder._roll_active_mode("god") == "god"
        assert Responder._roll_active_mode("ghost") == "ghost"
    # normal 永远不掷骰子
    assert Responder._roll_active_mode("normal") == "normal"


def test_answer_weight_prefers_god_style_for_popular_recent_human_reply():
    from packages.repeater.responder import Responder
    from pallas.core.foundation.db import Answer
    from pallas.product.persona.model import ResolvedPersona

    persona = ResolvedPersona(chaos_bias=0.05, warmth=0.15, assertiveness=0.1)
    answer = Answer(
        keywords="kw",
        group_id=1,
        count=6,
        time=1,
        messages=["懂了这波真行", "也不是不行"],
    )
    recent_sent = ["别的句子"]
    recent_message = ["懂了这波真行", "路过"]

    god_weight = Responder._answer_weight_for_mode(
        answer,
        persona,
        recent_sent=recent_sent,
        recent_message=recent_message,
        affect_triggers=[],
        mode="god",
    )
    normal_weight = Responder._answer_weight_for_mode(
        answer,
        persona,
        recent_sent=recent_sent,
        recent_message=recent_message,
        affect_triggers=[],
        mode="normal",
    )

    assert god_weight > normal_weight


def test_answer_weight_prefers_ghost_style_for_short_odd_reply():
    from packages.repeater.responder import Responder
    from pallas.core.foundation.db import Answer
    from pallas.product.persona.model import ResolvedPersona

    persona = ResolvedPersona(chaos_bias=0.8, bluntness=0.3, length_pref="short", tone="terse")
    answer = Answer(
        keywords="kw",
        group_id=1,
        count=2,
        time=1,
        messages=["寄", "有点那个"],
    )

    ghost_weight = Responder._answer_weight_for_mode(
        answer,
        persona,
        recent_sent=[],
        recent_message=["路过"],
        affect_triggers=[],
        mode="ghost",
    )
    normal_weight = Responder._answer_weight_for_mode(
        answer,
        persona,
        recent_sent=[],
        recent_message=["路过"],
        affect_triggers=[],
        mode="normal",
    )

    assert ghost_weight > normal_weight


def test_answer_weight_boosts_pure_image_candidate_by_configured_weight():
    from packages.repeater.responder import Responder
    from pallas.core.foundation.db import Answer
    from pallas.product.persona.model import ResolvedPersona

    persona = ResolvedPersona()
    image_answer = Answer(
        keywords="image",
        group_id=1,
        count=3,
        time=1,
        messages=["[CQ:image,file=sticker.image]"],
    )
    text_answer = Answer(
        keywords="text",
        group_id=1,
        count=3,
        time=1,
        messages=["这句是普通回复"],
    )
    original_weight = Responder.IMAGE_CANDIDATE_WEIGHT
    Responder.IMAGE_CANDIDATE_WEIGHT = 1.2
    try:
        image_weight = Responder._answer_weight_for_mode(
            image_answer,
            persona,
            recent_sent=[],
            recent_message=[],
            affect_triggers=[],
            mode="normal",
        )
        text_weight = Responder._answer_weight_for_mode(
            text_answer,
            persona,
            recent_sent=[],
            recent_message=[],
            affect_triggers=[],
            mode="normal",
        )
    finally:
        Responder.IMAGE_CANDIDATE_WEIGHT = original_weight

    assert image_weight > text_weight


def test_collect_god_candidate_pool_excludes_recent_live_texts():
    from packages.repeater.responder import Responder
    from pallas.core.foundation.db import Answer

    answer = Answer(
        keywords="kw",
        group_id=1,
        count=5,
        time=1,
        messages=["存量句子", "懂了这波真行"],
    )
    recent_message = ["懂了这波真行", "路过", "懂了这波真行", "来个补刀"]

    pool = Responder._collect_mode_candidate_pool(
        answer,
        mode="god",
        recent_message=recent_message,
    )

    # 神模式不跟读群里此刻在刷的原话
    assert "懂了这波真行" not in pool
    assert pool == ["存量句子"]


def test_collect_ghost_candidate_pool_prefers_short_odd_texts():
    from packages.repeater.responder import Responder
    from pallas.core.foundation.db import Answer

    answer = Answer(
        keywords="kw",
        group_id=1,
        count=4,
        time=1,
        messages=["这也太正常了吧", "寄", "有点那个"],
    )

    pool = Responder._collect_mode_candidate_pool(
        answer,
        mode="ghost",
        recent_message=["路过"],
    )

    assert pool[0] == "寄"
    assert "有点那个" in pool


@pytest.mark.asyncio
async def test_context_find_records_reply_mode_metrics():
    from packages.repeater.responder import Responder
    from pallas.core.foundation.db import Answer, Context

    clear_repeater_ingress_metrics_for_tests()
    group_id = 901
    bot_id = 902
    chat_data = SimpleNamespace(
        group_id=group_id,
        raw_message="来点接话",
        plain_text="来点接话",
        keywords="接话",
        bot_id=bot_id,
        keywords_len=1,
        to_me=False,
        is_image=False,
        is_plain_text=True,
    )
    config = _Config(0)
    god_answer = Answer(keywords="ans_god", group_id=group_id, count=6, time=1, messages=["懂了这波真行"])
    context = Context.model_construct(
        keywords="接话", time=1, trigger_count=1, answers=[god_answer], ban=[], clear_time=0
    )
    reply_dict = defaultdict(lambda: defaultdict(list))
    message_dict = defaultdict(list)
    message_dict[group_id] = [
        SimpleNamespace(raw_message="懂了这波真行", user_id=10001),
        SimpleNamespace(raw_message="路过", user_id=10002),
        SimpleNamespace(raw_message="懂了这波真行", user_id=10003),
        SimpleNamespace(raw_message="确实", user_id=10005),
        SimpleNamespace(raw_message="这下对了", user_id=10006),
        SimpleNamespace(raw_message="继续", user_id=10007),
        SimpleNamespace(raw_message="有道理", user_id=10008),
        SimpleNamespace(raw_message="笑死", user_id=10009),
        SimpleNamespace(raw_message="来点接话", user_id=10004),
    ]
    recent_topics = defaultdict(lambda: deque(maxlen=16))
    recent_topics[group_id] = deque(maxlen=16)
    trace_rows: list[dict[str, object]] = []

    try:
        with (
            patch(
                "packages.repeater.responder.context_repo.find_by_keywords_for_reply",
                new_callable=AsyncMock,
                return_value=context,
                create=True,
            ),
            patch(
                "packages.repeater.responder.BanManager.find_ban_keywords",
                new_callable=AsyncMock,
                return_value=set(),
            ),
            patch(
                "pallas.product.persona.resolve_persona_for_message",
                new_callable=AsyncMock,
                return_value=SimpleNamespace(
                    reply_bias=1.1,
                    speak_bias=1.0,
                    chaos_bias=0.05,
                    warmth=0.1,
                    assertiveness=0.1,
                    bluntness=0.0,
                    harsh_msg_ratio=0.0,
                    polite_msg_ratio=0.0,
                    tone="neutral",
                    length_pref="any",
                ),
            ),
            patch(
                "pallas.product.persona.loader.load_affect_triggers",
                new_callable=AsyncMock,
                return_value=[],
            ),
            patch("packages.repeater.activity_gate.group_has_hosted_activity", return_value=False),
            patch("packages.repeater.responder.random.choices", side_effect=[[3], [god_answer]]),
            patch("packages.repeater.responder.random.choice", return_value="懂了这波真行"),
            patch("packages.repeater.responder.random.random", return_value=0.0),
            patch(
                "packages.repeater.responder.append_repeater_opportunity_trace",
                side_effect=lambda row: trace_rows.append(dict(row)) or True,
            ),
        ):
            bundle = await Responder.find_reply_bundle(
                cast("Any", chat_data),
                cast("Any", config),
                reply_dict,
                message_dict,
                recent_topics,
            )
            assert bundle is not None
            assert bundle.reply_mode == "god"
            assert bundle.reply_source == "same_group"
            snap = repeater_ingress_metrics_snapshot()
            assert snap["reply_total"] == 1
            assert snap["reply_mode_god"] == 1
            assert snap["reply_source_same_group"] == 1
            assert snap["reply_pick_god_pool"] == 1
            assert trace_rows
            assert trace_rows[0]["kind"] == "repeater_reply_bundle"
            assert trace_rows[0]["reply_mode"] == "god"
            assert trace_rows[0]["pick_path"] == "god_pool"
    finally:
        reply_dict.clear()
        message_dict.clear()
        recent_topics.clear()

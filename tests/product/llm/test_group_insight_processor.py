from types import SimpleNamespace

import pytest

from pallas.product.llm.group_insight_processor import (
    GROUP_INSIGHT_KIND,
    _rebuild_pairs_from_messages,
    _resolve_semantic_bot,
    _sweep_semantic_groups,
    _text,
    build_semantic_insight_job,
    handle_group_insight,
)


async def recent_groups_for_bots(bot_ids, *, since_time, limit):
    import sqlite3
    from pallas.core.foundation.db.repository_pg.message_repo import recent_groups_query

    db = sqlite3.connect(":memory:")
    try:
        db.execute("create table message(bot_id int, group_id int, time int)")
        db.executemany(
            "insert into message values(?,?,?)",
            [
                (100, 42, since_time), (100, 7, since_time), (100, 7, since_time), (100, 43, since_time),
                (200, 7, since_time), (200, 8, since_time + 7 * 86400), (200, 1, since_time - 1), (300, 6, since_time),
                (100, 7, since_time + 86400), (100, 42, since_time + 2 * 86400 - 1),
            ],
        )
        for days in (1, 7):
            stmt = recent_groups_query(bot_ids, since_time=since_time, limit=min(limit, 2), days=days)
            rows = db.execute(str(stmt.compile(compile_kwargs={"literal_binds": True}))).fetchall()
            assert rows == [(100, 7), (100, 42), (200, 7), (200, 8)]
        return {group for _, group in rows}
    finally:
        db.close()


def _msg(message_id, user_id, plain_text, *, time=1000, bot_id=0, reply_to_message_id=0):
    return SimpleNamespace(
        message_id=message_id,
        user_id=user_id,
        bot_id=bot_id,
        plain_text=plain_text,
        raw_message=plain_text,
        time=time,
        reply_to_message_id=reply_to_message_id,
    )


async def _async_set():
    return set()


class _DummyMessageRepo:
    def __init__(self, messages):
        self._messages = messages

    async def find_recent_in_group(self, group_id, *, before_time=None, before_message_id=None, user_id=None, limit=8):
        # 模拟真实契约：(time, message_id) 复合边界 + 复合排序 + 单页上限 32。
        items = []
        for message in self._messages:
            if before_time is None:
                keep = True
            elif int(message.time) < int(before_time):
                keep = True
            elif before_message_id is not None and int(message.time) == int(before_time):
                keep = int(message.message_id) < int(before_message_id)
            else:
                keep = False
            if keep:
                items.append(message)
        items.sort(key=lambda m: (int(m.time), int(m.message_id)), reverse=True)
        cap = max(1, min(int(limit), 32))
        return list(reversed(items[:cap]))


@pytest.mark.asyncio
async def test_rebuild_pairs_picks_quoted_pair_and_human_adjacent(monkeypatch) -> None:
    from pallas.product.llm import group_insight_processor as mod

    def fake_is_peer_bot(user_id):
        return user_id == 99 or user_id == 501

    monkeypatch.setattr("pallas.product.llm.sender_identity.is_peer_bot", fake_is_peer_bot)
    repo = _DummyMessageRepo([
        _msg(1, 11, "今天好热", time=1000),  # human
        _msg(2, 11, "热死我了", time=1010, reply_to_message_id=1),  # quoted reply
        _msg(3, 99, "bot插话", time=1020),  # peer_bot
        _msg(4, 22, "真的吗", time=1030, reply_to_message_id=3),  # reply to peer_bot -> 引用对里trigger非human
        _msg(5, 22, "我也这么觉得", time=1040),  # adjacent human (predecessor=4 human)
    ])
    monkeypatch.setattr(mod, "make_message_repository", lambda: repo)

    pairs = await _rebuild_pairs_from_messages(bot_id=100, group_id=42)

    quoted = [p for p in pairs if p[2] == "quoted"]
    adjacent = [p for p in pairs if p[2] == "adjacent"]
    assert quoted == [("今天好热", "热死我了", "quoted", 11, 11, 2, 1010, False)]
    # bot 自我接话（peer_bot=99 回 real human 的 msg2）作为 self_reflection 候选，is_bot_reply=True。
    assert ("热死我了", "bot插话", "adjacent", 11, 99, 3, 1020, True) in adjacent
    assert ("真的吗", "我也这么觉得", "adjacent", 22, 22, 5, 1040, False) in adjacent


@pytest.mark.asyncio
async def test_rebuild_pairs_marks_bot_self_reply(monkeypatch) -> None:
    from pallas.product.llm import group_insight_processor as mod

    monkeypatch.setattr("pallas.product.llm.sender_identity.is_peer_bot", lambda user_id: user_id in (99, 501))
    repo = _DummyMessageRepo([
        _msg(1, 11, "今天好热", time=1000),  # human
        _msg(2, 100, "是挺热的", time=1010),  # self bot 接话 (self_bot_id=100)
    ])
    monkeypatch.setattr(mod, "make_message_repository", lambda: repo)

    pairs = await _rebuild_pairs_from_messages(bot_id=100, group_id=42)

    adjacent = [p for p in pairs if p[2] == "adjacent"]
    assert ("今天好热", "是挺热的", "adjacent", 11, 100, 2, 1010, True) in adjacent


@pytest.mark.asyncio
async def test_rebuild_pairs_known_bots_covers_peer_detection_gap(monkeypatch) -> None:
    """work aux 进程不连接 QQ，is_peer_bot 恒 False；known_bots（message 表推导）
    必须仍能把协作 bot 消息标记为 bot 回复，而不是混入真人接话参考。"""
    from pallas.product.llm import group_insight_processor as mod

    monkeypatch.setattr("pallas.product.llm.sender_identity.is_peer_bot", lambda user_id: False)
    repo = _DummyMessageRepo([
        _msg(1, 11, "今天好热", time=1000),  # human
        _msg(2, 99, "bot插话", time=1010),  # 协作 bot（不在 peer 列表，但 known_bots 里有）
        _msg(3, 22, "真的吗", time=1020),  # human
    ])
    monkeypatch.setattr(mod, "make_message_repository", lambda: repo)

    pairs = await _rebuild_pairs_from_messages(bot_id=100, group_id=42, known_bots={99})

    adjacent = [p for p in pairs if p[2] == "adjacent"]
    # bot 接话标记 is_bot_reply=True（self_reflection 候选），不进入真人 direct_pairs
    assert ("今天好热", "bot插话", "adjacent", 11, 99, 2, 1010, True) in adjacent
    # 真人接话仍正常：bot 消息不在真人序列，msg3 的前驱是 msg1
    assert ("今天好热", "真的吗", "adjacent", 11, 22, 3, 1020, False) in adjacent


@pytest.mark.asyncio
async def test_known_bots_in_group_includes_catalog_bots(monkeypatch) -> None:
    from pallas.product.llm import group_insight_processor as mod

    class Repo:
        async def list_recent_bot_ids_for_group(self, group_id, *, since_time, limit):
            assert group_id == 42
            return [100]

    monkeypatch.setattr(mod, "make_message_repository", lambda: Repo())
    monkeypatch.setattr(
        "pallas.core.platform.multi_bot.fleet.get_catalog_bot_ids",
        lambda: {99, 100},
    )

    assert await mod._known_bots_in_group(42) == {99, 100}


@pytest.mark.asyncio
async def test_rebuild_pairs_keeps_candidates_after_persistent_cursor(monkeypatch) -> None:
    from pallas.product.llm import group_insight_processor as mod

    monkeypatch.setattr("pallas.product.llm.sender_identity.is_peer_bot", lambda user_id: False)
    monkeypatch.setattr(
        mod,
        "make_message_repository",
        lambda: _DummyMessageRepo([
            _msg(1, 11, "旧前句", time=1000),
            _msg(2, 12, "旧接话", time=1010),
            _msg(3, 13, "新接话", time=1020),
        ]),
    )

    pairs = await _rebuild_pairs_from_messages(bot_id=100, group_id=42, after_time=1010)

    assert [pair[5] for pair in pairs] == [3]


@pytest.mark.asyncio
async def test_rebuild_pairs_same_second_pagination_does_not_skip(monkeypatch) -> None:
    """同秒超单页（40 条 > 32）：复合游标翻页应覆盖全部消息，不再漏同秒候选。"""
    from pallas.product.llm import group_insight_processor as mod

    monkeypatch.setattr("pallas.product.llm.sender_identity.is_peer_bot", lambda user_id: False)
    messages = [_msg(mid, 11, f"消息{mid}", time=1000) for mid in range(1, 41)]
    monkeypatch.setattr(mod, "make_message_repository", lambda: _DummyMessageRepo(messages))

    pairs = await _rebuild_pairs_from_messages(bot_id=100, group_id=42, limit=64)

    assert {pair[5] for pair in pairs} == set(range(2, 41))


@pytest.mark.asyncio
async def test_rebuild_pairs_same_second_cursor_only_skips_processed_prefix(monkeypatch) -> None:
    """增量游标带 message_id：同秒内已处理前缀之后的候选仍可进入重建。"""
    from pallas.product.llm import group_insight_processor as mod

    monkeypatch.setattr("pallas.product.llm.sender_identity.is_peer_bot", lambda user_id: False)
    monkeypatch.setattr(
        mod,
        "make_message_repository",
        lambda: _DummyMessageRepo([
            _msg(1, 11, "前句", time=1000),
            _msg(2, 12, "接话甲", time=1010),
            _msg(3, 12, "接话乙", time=1010),
            _msg(4, 12, "接话丙", time=1010),
        ]),
    )

    pairs = await _rebuild_pairs_from_messages(bot_id=100, group_id=42, after_time=1010, after_message_id=2)

    assert [pair[5] for pair in pairs] == [3, 4]


@pytest.mark.asyncio
async def test_rebuild_pairs_prefers_quoted_over_adjacent(monkeypatch) -> None:
    """quoted 样本可接受率远高于 adjacent，limit 不足时不得被时间靠前的 adjacent 挤出。"""
    from pallas.product.llm import group_insight_processor as mod

    monkeypatch.setattr("pallas.product.llm.sender_identity.is_peer_bot", lambda user_id: False)
    monkeypatch.setattr(
        mod,
        "make_message_repository",
        lambda: _DummyMessageRepo([
            _msg(1, 11, "相邻前句一", time=1000),
            _msg(2, 12, "相邻接话一", time=1005),
            _msg(3, 11, "相邻前句二", time=1010),
            _msg(4, 12, "相邻接话二", time=1015),
            _msg(5, 11, "引用前句", time=1020),
            _msg(6, 12, "引用接话", time=1025, reply_to_message_id=5),
        ]),
    )

    pairs = await _rebuild_pairs_from_messages(bot_id=100, group_id=42, limit=2)

    assert [pair[2] for pair in pairs] == ["quoted", "adjacent"]
    assert [pair[5] for pair in pairs] == [6, 2]


@pytest.mark.asyncio
async def test_rebuild_pairs_skips_pure_media_reply_keeps_face(monkeypatch) -> None:
    """接话端只剩图片/媒体占位（无文字）不送标注；表情回复是真实接话，保留。"""
    from pallas.product.llm import group_insight_processor as mod

    monkeypatch.setattr("pallas.product.llm.sender_identity.is_peer_bot", lambda user_id: False)
    monkeypatch.setattr(
        mod,
        "make_message_repository",
        lambda: _DummyMessageRepo([
            _msg(1, 11, "看图", time=1000),
            _msg(2, 12, "[CQ:image,file=abc.jpg]", time=1005, reply_to_message_id=1),
            _msg(3, 12, "哈这个词好怪", time=1010, reply_to_message_id=1),
            _msg(4, 12, "[CQ:face,id=6]", time=1015),
            _msg(5, 12, "[CQ:image,file=a.png][CQ:record,url=b]", time=1020),
        ]),
    )

    pairs = await _rebuild_pairs_from_messages(bot_id=100, group_id=42)

    reply_ids = [pair[5] for pair in pairs]
    assert 2 not in reply_ids
    assert 3 in reply_ids
    assert 4 in reply_ids


@pytest.mark.asyncio
async def test_rebuild_pairs_rejects_punctuation_adjacent_without_heat(monkeypatch) -> None:
    """无复读热度的纯标点 adjacent 不应进入 LLM 候选。"""
    from pallas.product.llm import group_insight_processor as mod

    monkeypatch.setattr("pallas.product.llm.sender_identity.is_peer_bot", lambda user_id: False)

    async def fake_heat(**kwargs):
        return {}

    monkeypatch.setattr(mod, "_repeater_answer_heat", fake_heat)
    monkeypatch.setattr(
        mod,
        "make_message_repository",
        lambda: _DummyMessageRepo([
            _msg(1, 11, "今天的部署状态", time=1000),
            _msg(2, 12, "...", time=1005),
        ]),
    )

    pairs = await _rebuild_pairs_from_messages(bot_id=100, group_id=42)

    assert pairs == []


@pytest.mark.asyncio
async def test_rebuild_pairs_keeps_unrelated_adjacent_with_repeater_heat(monkeypatch) -> None:
    """已有复读热度的 adjacent 即使字面无关，也应保留给语义层复核。"""
    from pallas.product.llm import group_insight_processor as mod

    monkeypatch.setattr("pallas.product.llm.sender_identity.is_peer_bot", lambda user_id: False)

    async def fake_heat(**kwargs):
        return {("今天的部署状态", "我在吃饭呢"): 3}

    monkeypatch.setattr(mod, "_repeater_answer_heat", fake_heat)
    monkeypatch.setattr(
        mod,
        "make_message_repository",
        lambda: _DummyMessageRepo([
            _msg(1, 11, "今天的部署状态", time=1000),
            _msg(2, 12, "我在吃饭呢", time=1005),
        ]),
    )

    pairs = await _rebuild_pairs_from_messages(bot_id=100, group_id=42)

    assert [pair[5] for pair in pairs] == [2]


@pytest.mark.asyncio
async def test_rebuild_pairs_ranks_adjacent_by_similarity_then_repeater_heat(monkeypatch) -> None:
    """adjacent 排序：先按复读 answer 真人接话热度（C），再按文本相似度（A），均零 LLM。"""
    from pallas.product.llm import group_insight_processor as mod

    monkeypatch.setattr("pallas.product.llm.sender_identity.is_peer_bot", lambda user_id: user_id == 99)

    async def fake_heat(*, bot_id, group_id):
        return {
            ("牛牛今天好可爱", "确实可爱"): 2,
            ("再换个话题随便聊", "也是无关回复"): 1,
        }

    monkeypatch.setattr(mod, "_repeater_answer_heat", fake_heat)
    monkeypatch.setattr(
        mod,
        "make_message_repository",
        lambda: _DummyMessageRepo([
            _msg(1, 11, "牛牛今天好可爱", time=1000),
            _msg(2, 11, "牛牛今天好可爱", time=1001),
            _msg(3, 12, "确实可爱", time=1005),  # 热度 2（trigger=时间线上前一条真人 msg2）
            _msg(4, 99, "系统状态正常", time=1010),  # bot/peer 消息：作 bot 接话 pair，但相似度 0 且无热度
            _msg(5, 12, "完全无关的一句话", time=1015),
            _msg(6, 11, "再换个话题随便聊", time=1020),
            _msg(7, 12, "也是无关回复", time=1025),
        ]),
    )

    pairs = await _rebuild_pairs_from_messages(bot_id=100, group_id=42, limit=2)

    # pair3 热度 2、pair7 热度 1 均排前；无热度的 pair4/pair5 被挤出 limit=2。
    assert [pair[5] for pair in pairs] == [3, 7]


@pytest.mark.asyncio
async def test_rebuild_pairs_prefers_similarity_within_same_heat(monkeypatch) -> None:
    """同为无热度时，trigger/reply 文本相似度高的 adjacent 排前（quoted 仍在最前）。"""
    from pallas.product.llm import group_insight_processor as mod

    monkeypatch.setattr("pallas.product.llm.sender_identity.is_peer_bot", lambda user_id: False)
    monkeypatch.setattr("pallas.core.foundation.db.make_local_context_repository", lambda: None)
    monkeypatch.setattr(
        mod,
        "make_message_repository",
        lambda: _DummyMessageRepo([
            # 真人序列 msg1/msg3/msg5 交错接话 msg2/msg4/msg6；每个 adjacent 的 trigger 是
            # 时间线上前一条真人消息，故用成对近义文本控制相似度差异。
            _msg(1, 11, "低相关的开头白", time=1000),
            _msg(2, 12, " [*] 完全无关", time=1010),
            _msg(3, 11, "这个副本机制太复杂了", time=1020),
            _msg(4, 12, "这个机制好难懂啊", time=1030),  # 与 msg3 相似度高
            _msg(5, 11, "引用源", time=1040),
            _msg(6, 12, "引用接话", time=1050, reply_to_message_id=5),
        ]),
    )

    pairs = await _rebuild_pairs_from_messages(bot_id=100, group_id=42, limit=3)

    assert [pair[2] for pair in pairs] == ["quoted", "adjacent", "adjacent"]
    assert [pair[5] for pair in pairs] == [6, 4, 2]


@pytest.mark.asyncio
async def test_repeater_answer_heat_builds_pair_counts_from_context_repository(monkeypatch) -> None:
    """C 链路：answer 热度表从 context 仓库读取（零 LLM），按 (trigger, reply) 聚合最大 count。"""
    from pallas.product.llm import group_insight_processor as mod

    class _DummyContextRepo:
        async def list_answers_for_group_since(self, group_id, cutoff_time):
            assert int(group_id) == 42
            assert int(cutoff_time) > 0
            return [
                SimpleNamespace(keywords="牛牛今天好可爱", count=3, messages=["确实可爱", ""]),
                SimpleNamespace(keywords="", count=2, messages=["空触发忽略"]),
                SimpleNamespace(keywords="换个前句", count=1, messages=["低热度回复"]),
            ]

    monkeypatch.setattr("pallas.core.foundation.db.make_local_context_repository", lambda: _DummyContextRepo())

    heat = await mod._repeater_answer_heat(bot_id=100, group_id=42)

    # 空触发忽略；每条 answer 以最大 count 记一次「trigger→reply」热度。
    assert heat[("牛牛今天好可爱", "确实可爱")] == 3
    assert heat[("换个前句", "低热度回复")] == 1
    assert all(reply != "空触发忽略" for _, reply in heat)


@pytest.mark.asyncio
async def test_handle_group_insight_dispatches_semantic_task(monkeypatch) -> None:
    from pallas.product.llm import group_insight_processor as mod

    async def fake_semantic(payload):
        assert payload["task"] == "semantic"
        assert payload["bot_id"] == 100
        assert payload["group_id"] == 42

    async def fake_style(payload):
        raise AssertionError("style_profile should not be invoked for semantic task")

    monkeypatch.setattr(mod, "_produce_semantic_profile", fake_semantic)
    monkeypatch.setattr(mod, "_compute_group_style_profile", fake_style)

    result = await handle_group_insight({"task": "semantic", "bot_id": 100, "group_id": 42})
    assert result is None


@pytest.mark.asyncio
async def test_handle_group_insight_dispatch_style_profile_task(monkeypatch) -> None:
    from pallas.product.llm import group_insight_processor as mod

    async def fake_style(payload):
        assert payload["task"] == "style_profile"
        assert payload["group_id"] == 42

    async def fake_semantic(payload):
        raise AssertionError("semantic should not be invoked for style_profile task")

    monkeypatch.setattr(mod, "_produce_semantic_profile", fake_semantic)
    monkeypatch.setattr(mod, "_compute_group_style_profile", fake_style)

    result = await handle_group_insight({"task": "style_profile", "group_id": 42})
    assert result is None


@pytest.mark.asyncio
async def test_handle_group_insight_ignores_unknown_task(monkeypatch) -> None:
    from pallas.product.llm import group_insight_processor as mod

    async def fake_style(payload):
        raise AssertionError("should not dispatch unknown task")

    monkeypatch.setattr(mod, "_produce_semantic_profile", fake_style)
    monkeypatch.setattr(mod, "_compute_group_style_profile", fake_style)

    result = await handle_group_insight({"task": "unknown"})
    assert result is None


def test_build_semantic_insight_job_uses_stable_idempotency_key() -> None:
    job = build_semantic_insight_job(bot_id=100, group_id=42, day=20000)
    assert job.kind == GROUP_INSIGHT_KIND
    assert job.payload["task"] == "semantic"
    assert job.idempotency_key == "group.insight:semantic:100:42:20000"


@pytest.mark.asyncio
async def test_resolve_semantic_bot_prefers_configured_bot(monkeypatch) -> None:
    from pallas.product.llm import group_insight_processor as mod

    class _FakeStorage:
        async def get(self, key):
            assert key == "semantic_style_bot_id"
            return "777"

    async def fake_list(self, group_id, *, since_time, limit=32):
        return []

    repo = type("R", (), {"list_recent_bot_ids_for_group": fake_list})()
    monkeypatch.setattr(mod, "make_message_repository", lambda: repo)
    monkeypatch.setattr("pallas.core.storage.store.GroupPluginStorage", lambda plugin, gid: _FakeStorage())

    assert await _resolve_semantic_bot(42) == 777


@pytest.mark.asyncio
async def test_resolve_semantic_bot_falls_back_to_min_catalog_bot(monkeypatch) -> None:
    from pallas.product.llm import group_insight_processor as mod

    class _FakeStorage:
        async def get(self, key):
            return None

    async def fake_list(self, group_id, *, since_time, limit=32):
        return [333, 100, 222]

    repo = type("R", (), {"list_recent_bot_ids_for_group": fake_list})()
    monkeypatch.setattr(mod, "make_message_repository", lambda: repo)
    monkeypatch.setattr("pallas.core.storage.store.GroupPluginStorage", lambda plugin, gid: _FakeStorage())
    monkeypatch.setattr("pallas.core.platform.multi_bot.fleet.get_catalog_bot_ids", lambda: {222, 333, 999})

    assert await _resolve_semantic_bot(42) == 222


@pytest.mark.asyncio
async def test_resolve_semantic_bot_returns_zero_without_catalog_bot(monkeypatch) -> None:
    from pallas.product.llm import group_insight_processor as mod

    class _FakeStorage:
        async def get(self, key):
            return None

    async def fake_list(self, group_id, *, since_time, limit=32):
        return [333, 100]

    repo = type("R", (), {"list_recent_bot_ids_for_group": fake_list})()
    monkeypatch.setattr(mod, "make_message_repository", lambda: repo)
    monkeypatch.setattr("pallas.core.storage.store.GroupPluginStorage", lambda plugin, gid: _FakeStorage())
    monkeypatch.setattr("pallas.core.platform.multi_bot.fleet.get_catalog_bot_ids", lambda: {999})

    assert await _resolve_semantic_bot(42) == 0


@pytest.mark.asyncio
async def test_insight_scan_yields_between_groups_and_stops_at_slot_boundary(monkeypatch):
    from pallas.product.llm import group_insight_processor as mod

    now = 0
    seen = []

    async def pause(seconds):
        nonlocal now
        assert seconds > 0 and 0 < len(seen) < 40
        now = mod._SWEEP_INTERVAL_SEC

    monkeypatch.setattr(mod, "time", SimpleNamespace(time=lambda: now))
    monkeypatch.setattr(mod.asyncio, "sleep", pause)
    async for group in mod.paced_scan(list(range(40)), slot=0):
        seen.append(group)
    assert seen == list(range(16))


@pytest.mark.asyncio
async def test_insight_batches_resume_after_pressure_and_stop_at_slot_boundary(monkeypatch, tmp_path):
    from pallas.product.llm import group_insight_processor as mod

    monkeypatch.setattr("pallas.product.llm.repeater_semantic_style.semantic_style_base_dir", lambda: tmp_path)
    slot = 5
    now = slot * mod._SWEEP_INTERVAL_SEC
    monkeypatch.setattr(mod, "time", SimpleNamespace(time=lambda: now))
    jobs = [build_semantic_insight_job(bot_id=1, group_id=i, day=slot) for i in range(1, 34)]
    batches = []
    waits = []

    class Store:
        async def stats(self):
            if not waits:
                return {"pending": 3, "queue_by_kind": {"repeater.learn": {"oldest_pending_age_sec": 15}}}
            return {"pending": 1000 if len(waits) == 1 else 0}

        async def enqueue_many(self, batch):
            batches.append((len(waits), len(batch)))

    async def pause(seconds):
        nonlocal now
        assert seconds > 0
        waits.append(seconds)
        if len(waits) == 4:
            now += mod._SWEEP_INTERVAL_SEC

    monkeypatch.setattr(mod.asyncio, "sleep", pause)
    assert await mod.enqueue_insights(Store(), jobs, task="semantic", slot=slot) == 32
    assert batches == [(2, 16), (3, 16)]
    now -= mod._SWEEP_INTERVAL_SEC
    assert await mod.enqueue_insights(Store(), jobs, task="semantic", slot=slot) == 1
    assert batches[-1] == (4, 1)


@pytest.mark.asyncio
async def test_sweep_semantic_groups_dedups_groups_and_skips_needed_check(monkeypatch, tmp_path) -> None:
    from pallas.product.llm import group_insight_processor as mod

    monkeypatch.setattr("pallas.product.llm.repeater_semantic_style.semantic_style_base_dir", lambda: tmp_path)

    enqueued = []

    class _FakeStore:
        async def stats(self):
            return {"pending": 0}

        async def enqueue_many(self, jobs):
            raise OSError("batch unavailable")

        async def enqueue(self, job):
            enqueued.append(job)

    repo = SimpleNamespace(recent_groups_for_bots=recent_groups_for_bots)
    monkeypatch.setattr(mod, "make_message_repository", lambda: repo)

    async def fake_local_bot_ids():
        return {100, 200}

    monkeypatch.setattr(mod, "_local_bot_ids", fake_local_bot_ids)

    async def fake_resolve(group_id):
        return {42: 100, 7: 200, 8: 300}.get(group_id, 0)

    async def fake_needs(bot_id, group_id):
        return group_id in (42, 7, 8) and bot_id > 0

    monkeypatch.setattr(mod, "_resolve_semantic_bot", fake_resolve)
    monkeypatch.setattr(mod, "_group_needs_semantic", fake_needs)
    monkeypatch.setattr(mod, "build_work_job_store", lambda: _FakeStore())
    monkeypatch.setattr(mod, "_sweep_cursor", 0)
    monkeypatch.setattr(
        "pallas.product.llm.repeater_semantic_style.semantic_label_budget_ok",
        lambda: True,
    )

    await _sweep_semantic_groups()

    await _sweep_semantic_groups()
    assert len(enqueued) == 3
    assert {b.payload["group_id"] for b in enqueued} == {42, 7, 8}


@pytest.mark.asyncio
async def test_sweep_semantic_groups_prioritizes_low_sample_count(monkeypatch, tmp_path) -> None:
    from pallas.product.llm import group_insight_processor as mod

    monkeypatch.setattr("pallas.product.llm.repeater_semantic_style.semantic_style_base_dir", lambda: tmp_path)

    enqueued = []

    class _FakeStore:
        async def stats(self):
            return {"pending": 0}

        async def enqueue_many(self, jobs):
            enqueued.extend(jobs)

    async def fake_list_group_ids(self, bot_id, *, since_time, limit=32):
        return [42, 7, 8] if bot_id == 100 else []

    repo = type("R", (), {"list_recent_group_ids_for_bot": fake_list_group_ids})()
    monkeypatch.setattr(mod, "make_message_repository", lambda: repo)

    async def fake_local_bot_ids():
        return {100}

    monkeypatch.setattr(mod, "_local_bot_ids", fake_local_bot_ids)

    async def fake_resolve(group_id):
        return 1 if group_id > 0 else 0

    async def fake_needs(bot_id, group_id):
        return group_id in (42, 7, 8)

    monkeypatch.setattr(mod, "_resolve_semantic_bot", fake_resolve)
    monkeypatch.setattr(mod, "_group_needs_semantic", fake_needs)
    monkeypatch.setattr(mod, "build_work_job_store", lambda: _FakeStore())
    monkeypatch.setattr(mod, "_sweep_cursor", 0)
    monkeypatch.setattr(
        "pallas.product.llm.repeater_semantic_style.semantic_label_budget_ok",
        lambda: True,
    )

    await _sweep_semantic_groups()

    assert sorted(b.payload["group_id"] for b in enqueued) == [7, 8, 42]


@pytest.mark.asyncio
async def test_sweep_semantic_groups_rotates_cursor_across_rounds(monkeypatch, tmp_path) -> None:
    from pallas.product.llm import group_insight_processor as mod

    monkeypatch.setattr("pallas.product.llm.repeater_semantic_style.semantic_style_base_dir", lambda: tmp_path)

    enqueued = []

    class _FakeStore:
        async def stats(self):
            return {"pending": 0}

        async def enqueue_many(self, jobs):
            assert len(jobs) == 2
            enqueued.extend(jobs)

    async def fake_list_group_ids(self, bot_id, *, since_time, limit=32):
        if since_time == now - mod._JARGON_LOOKBACK_SEC:
            return [1, 2, 3]
        return [1, 2, 3, 4, 5, 6]

    now = 1_800_000_000
    monkeypatch.setattr(mod, "time", SimpleNamespace(time=lambda: now))
    repo = type("R", (), {"list_recent_group_ids_for_bot": fake_list_group_ids})()
    monkeypatch.setattr(mod, "make_message_repository", lambda: repo)

    async def fake_local_bot_ids():
        return {100}

    monkeypatch.setattr(mod, "_local_bot_ids", fake_local_bot_ids)

    async def fake_resolve(gid):
        return 100

    async def fake_needs(*, bot_id, group_id):
        return True

    monkeypatch.setattr(mod, "_resolve_semantic_bot", fake_resolve)
    monkeypatch.setattr(mod, "_group_needs_semantic", fake_needs)
    monkeypatch.setattr(mod, "build_work_job_store", lambda: _FakeStore())
    monkeypatch.setattr(
        "pallas.product.llm.repeater_semantic_style.cached_semantic_style_profile",
        lambda bot_id, group_id, scene: None,
    )
    monkeypatch.setattr(mod, "_SWEEP_BATCH_SIZE", 2)
    monkeypatch.setattr(mod, "_sweep_cursor", 0)
    monkeypatch.setattr(
        "pallas.product.llm.repeater_semantic_style.semantic_label_budget_ok",
        lambda: True,
    )

    await _sweep_semantic_groups()
    first_round = [b.payload["group_id"] for b in enqueued]
    assert first_round == [1, 2]

    enqueued.clear()
    monkeypatch.setattr(mod, "_sweep_cursor", 2)
    await _sweep_semantic_groups()
    second_round = [b.payload["group_id"] for b in enqueued]
    assert second_round == [3, 4]

    enqueued.clear()
    monkeypatch.setattr(mod, "_sweep_cursor", 6)
    now += mod._SWEEP_INTERVAL_SEC
    await _sweep_semantic_groups()
    third_round = [b.payload["group_id"] for b in enqueued]
    assert third_round == [1, 2]
    monkeypatch.setattr("pallas.product.llm.availability.llm_calls_enabled", lambda: True)
    monkeypatch.setattr("pallas.product.jargon.daily_jargon_budget_ok", lambda: True)
    monkeypatch.setattr(mod, "_jargon_cursor", 0, raising=False)
    enqueued.clear()
    await mod._sweep_jargon_groups()
    now += mod._SWEEP_INTERVAL_SEC
    await mod._sweep_jargon_groups()
    assert [job.payload["group_id"] for job in enqueued] == [1, 2, 3, 1]
    monkeypatch.setattr("pallas.product.jargon.daily_jargon_budget_ok", lambda: False)
    monkeypatch.setattr(mod, "make_message_repository", lambda: pytest.fail("预算用完后不应再读取消息"))
    await mod._produce_jargon_profile(enqueued[0].payload)
    from pallas.product.llm.daily_budget import insight_limit, natural_day_start

    midnight = natural_day_start(now)
    assert [insight_limit(100, midnight + h * 3600) for h in (0, 2, 8, 14, 20, 23)] == [25, 25, 50, 75, 100, 100]
    assert insight_limit(0, midnight) == 0
    assert insight_limit(1, midnight) == 1
    monkeypatch.setattr(mod, "_SWEEP_BATCH_SIZE", 1024)
    assert len({mod.rotate_groups(list(range(12)), 0, slot=i)[0][0] for i in range(3, 7)}) == 4


def test_text_replaces_cq_media_with_placeholder() -> None:
    # 图 → [图片]，表情 → [表情]，其它媒体 → [媒体]，并折叠空白、截断到 240。
    assert _text("看看这个  啊 [CQ:image,file=abc.jpg]") == "看看这个 啊 [图片]"
    assert _text("哈哈 [CQ:face,id=6]") == "哈哈 [表情]"
    assert _text("[CQ:flash,id=1] 来了") == "[媒体] 来了"
    assert _text("  多  个   空格  ") == "多 个 空格"
    assert _text("x" * 500) == "x" * 240


@pytest.mark.asyncio
async def test_produce_semantic_profile_partial_failure_persists_without_advancing(monkeypatch) -> None:
    import threading

    loop_thread = threading.get_ident()
    from pallas.product.llm import group_insight_processor as mod
    from pallas.product.llm import repeater_semantic_style as sem

    pairs = [
        ("前句1", "接话1", "adjacent", 11, 12, 101, 1000, False),
        ("前句2", "接话2", "adjacent", 13, 14, 102, 1100, False),
        ("前句3", "接话3", "adjacent", 15, 16, 103, 1200, False),
        ("前句1", "接话1", "adjacent", 17, 18, 104, 1300, False),
        ("前句1", "接话1", "quoted", 19, 20, 105, 1400, False),
    ]
    good_label = sem.SemanticStyleLabel(is_reply_pair=True, transferable=True)
    persisted: list[sem.SemanticStyleExample] = []
    marked: list[tuple[int, int, int, int]] = []
    timing: list[tuple[str, tuple]] = []

    async def fake_rebuild(**kwargs):
        return pairs

    async def fake_known_bots(group_id):
        return set()

    class _EmptyRepo:
        async def find_recent_in_group(self, *args, **kwargs):
            return []

    monkeypatch.setattr(mod, "_known_bots_in_group", fake_known_bots)
    monkeypatch.setattr(mod, "_rebuild_pairs_from_messages", fake_rebuild)
    monkeypatch.setattr(mod, "make_message_repository", lambda: _EmptyRepo())
    monkeypatch.setattr(
        mod,
        "log_rate_limited",
        lambda _logger, _level, _key, message, *args: timing.append((message, args)),
    )
    monkeypatch.setattr(sem, "semantic_style_collection_enabled", lambda *, bot_id, group_id: True)
    monkeypatch.setattr(sem, "semantic_label_budget_ok", lambda: True)
    monkeypatch.setattr(sem, "get_semantic_style_group_cursor", lambda *, bot_id, group_id: (0, 0))
    monkeypatch.setattr(sem, "labeled_semantic_style_reply_ids", lambda bot_id, group_id: set())

    async def fake_batch(items):
        assert len(items) == 4 and items[-1][2] == "quoted"
        return [(good_label, None), None, (good_label, None), None]

    monkeypatch.setattr(sem, "label_semantic_style_batch_with_llm", fake_batch)
    monkeypatch.setattr(sem, "is_human_semantic_style_pair", lambda **kwargs: True)

    def persist(examples):
        assert threading.get_ident() != loop_thread
        persisted.extend(examples)

    monkeypatch.setattr(sem, "persist_semantic_style_examples", persist)

    def fake_mark(*, bot_id, group_id, processed_at, processed_message_id=0):
        marked.append((bot_id, group_id, processed_at, processed_message_id))

    monkeypatch.setattr(sem, "mark_semantic_style_group_processed", fake_mark)

    await mod._produce_semantic_profile({"bot_id": 1, "group_id": 7})

    # 部分失败（第 2 对 None）仍落盘成功子集，但因存在未判项不推进游标，避免跨过未判候选。
    assert [item.example_id for item in persisted] == ["7:101:1", "7:103:1", "7:104:1"]
    assert marked == []
    assert len(timing) == 1
    assert "preparation" in timing[0][0].lower()
    assert len(timing[0][1]) == 1
    assert isinstance(timing[0][1][0], int)


@pytest.mark.asyncio
async def test_produce_semantic_profile_all_failed_keeps_cursor(monkeypatch) -> None:
    from pallas.product.llm import group_insight_processor as mod
    from pallas.product.llm import repeater_semantic_style as sem

    pairs = [("前句1", "接话1", "adjacent", 11, 12, 101, 1000, False)]
    persisted: list[sem.SemanticStyleExample] = []
    marked: list[tuple[int, int, int, int]] = []

    async def fake_rebuild(**kwargs):
        return pairs

    async def fake_known_bots(group_id):
        return set()

    class _EmptyRepo:
        async def find_recent_in_group(self, *args, **kwargs):
            return []

    monkeypatch.setattr(mod, "_known_bots_in_group", fake_known_bots)
    monkeypatch.setattr(mod, "_rebuild_pairs_from_messages", fake_rebuild)
    monkeypatch.setattr(mod, "make_message_repository", lambda: _EmptyRepo())
    monkeypatch.setattr(sem, "semantic_style_collection_enabled", lambda *, bot_id, group_id: True)
    monkeypatch.setattr(sem, "semantic_label_budget_ok", lambda: True)
    monkeypatch.setattr(sem, "get_semantic_style_group_cursor", lambda *, bot_id, group_id: (0, 0))
    monkeypatch.setattr(sem, "labeled_semantic_style_reply_ids", lambda bot_id, group_id: set())

    async def fake_batch(items):
        return [None]

    monkeypatch.setattr(sem, "label_semantic_style_batch_with_llm", fake_batch)
    monkeypatch.setattr(sem, "persist_semantic_style_examples", persisted.extend)

    def fake_mark(*, bot_id, group_id, processed_at, processed_message_id=0):
        marked.append((bot_id, group_id, processed_at, processed_message_id))

    monkeypatch.setattr(sem, "mark_semantic_style_group_processed", fake_mark)

    await mod._produce_semantic_profile({"bot_id": 1, "group_id": 7})

    assert persisted == []
    assert marked == []


@pytest.mark.asyncio
async def test_produce_semantic_profile_short_return_persists_prefix_without_advance(monkeypatch) -> None:
    from pallas.product.llm import group_insight_processor as mod
    from pallas.product.llm import repeater_semantic_style as sem

    pairs = [
        ("前句1", "接话1", "adjacent", 11, 12, 101, 1000, False),
        ("前句2", "接话2", "adjacent", 13, 14, 102, 1100, False),
        ("前句3", "接话3", "adjacent", 15, 16, 103, 1200, False),
    ]
    good_label = sem.SemanticStyleLabel(is_reply_pair=True, transferable=True)
    persisted: list[sem.SemanticStyleExample] = []
    marked: list[tuple[int, int, int, int]] = []

    async def fake_rebuild(**kwargs):
        return pairs

    class _EmptyRepo:
        async def find_recent_in_group(self, *args, **kwargs):
            return []

    monkeypatch.setattr(mod, "_known_bots_in_group", lambda group_id: _async_set())
    monkeypatch.setattr(mod, "_rebuild_pairs_from_messages", fake_rebuild)
    monkeypatch.setattr(mod, "make_message_repository", lambda: _EmptyRepo())
    monkeypatch.setattr(sem, "semantic_style_collection_enabled", lambda *, bot_id, group_id: True)
    monkeypatch.setattr(sem, "semantic_label_budget_ok", lambda: True)
    monkeypatch.setattr(sem, "get_semantic_style_group_cursor", lambda *, bot_id, group_id: (0, 0))
    monkeypatch.setattr(sem, "labeled_semantic_style_reply_ids", lambda bot_id, group_id: set())
    monkeypatch.setattr(sem, "is_human_semantic_style_pair", lambda **kwargs: True)
    monkeypatch.setattr(sem, "persist_semantic_style_examples", persisted.extend)

    # 预算中途耗尽：只尝试 1 项（短返回）
    async def fake_batch(items):
        return [(good_label, None)]

    monkeypatch.setattr(sem, "label_semantic_style_batch_with_llm", fake_batch)

    def fake_mark(*, bot_id, group_id, processed_at, processed_message_id=0):
        marked.append((bot_id, group_id, processed_at, processed_message_id))

    monkeypatch.setattr(sem, "mark_semantic_style_group_processed", fake_mark)

    await mod._produce_semantic_profile({"bot_id": 1, "group_id": 7})

    # 短返回：只落盘已尝试前缀，未判候选不跨过，不推进游标。
    assert [item.example_id for item in persisted] == ["7:101:1"]
    assert marked == []


@pytest.mark.asyncio
async def test_produce_semantic_profile_complete_negative_advances_without_persist(monkeypatch) -> None:
    from pallas.product.llm import group_insight_processor as mod
    from pallas.product.llm import repeater_semantic_style as sem

    pairs = [
        ("前句1", "接话1", "adjacent", 11, 12, 101, 1000, False),
        ("前句2", "接话2", "adjacent", 13, 14, 102, 1100, False),
    ]
    negative = sem.SemanticStyleLabel(is_reply_pair=False, transferable=False)
    persisted: list[sem.SemanticStyleExample] = []
    marked: list[tuple[int, int, int, int]] = []

    async def fake_rebuild(**kwargs):
        return pairs

    class _EmptyRepo:
        async def find_recent_in_group(self, *args, **kwargs):
            return []

    monkeypatch.setattr(mod, "_known_bots_in_group", lambda group_id: _async_set())
    monkeypatch.setattr(mod, "_rebuild_pairs_from_messages", fake_rebuild)
    monkeypatch.setattr(mod, "make_message_repository", lambda: _EmptyRepo())
    monkeypatch.setattr(sem, "semantic_style_collection_enabled", lambda *, bot_id, group_id: True)
    monkeypatch.setattr(sem, "semantic_label_budget_ok", lambda: True)
    monkeypatch.setattr(sem, "get_semantic_style_group_cursor", lambda *, bot_id, group_id: (0, 0))
    monkeypatch.setattr(sem, "labeled_semantic_style_reply_ids", lambda bot_id, group_id: set())
    monkeypatch.setattr(sem, "persist_semantic_style_examples", persisted.extend)

    # 完整、无 None，但全部为明确负标签：不落盘但可推进游标。
    async def fake_batch(items):
        return [(negative, None), (negative, None)]

    monkeypatch.setattr(sem, "label_semantic_style_batch_with_llm", fake_batch)

    def fake_mark(*, bot_id, group_id, processed_at, processed_message_id=0):
        marked.append((bot_id, group_id, processed_at, processed_message_id))

    monkeypatch.setattr(sem, "mark_semantic_style_group_processed", fake_mark)

    await mod._produce_semantic_profile({"bot_id": 1, "group_id": 7})

    assert persisted == []
    assert marked == [(1, 7, 1100, 102)]


@pytest.mark.asyncio
async def test_produce_semantic_profile_backfills_past_labeled_head_window(monkeypatch) -> None:
    """首窗 24 条接话已落库时，仍能在 cap 之前剔除并回填后续候选；不按 trigger 误排。"""
    from pallas.product.llm import group_insight_processor as mod
    from pallas.product.llm import repeater_semantic_style as sem

    def text(index: int) -> str:
        # 两字互不包含、bigram 不重叠 → adjacent 相似度恒 0，排序稳定保持时间序
        return f"{chr(0x4E00 + index)}{chr(0x5100 + index)}"

    repo = _DummyMessageRepo([_msg(i, 11, text(i), time=1000 + i) for i in range(1, 61)])
    accepted_head = set(range(2, 26))  # 首窗 reply2..25 已落盘
    good_label = sem.SemanticStyleLabel(is_reply_pair=True, transferable=True)
    received: list[tuple[str, str, str]] = []

    async def fake_known_bots(group_id):
        return set()

    from unittest.mock import AsyncMock

    reads = AsyncMock(wraps=repo.find_recent_in_group)
    monkeypatch.setattr(repo, "find_recent_in_group", reads)

    async def fake_heat(**kwargs):
        return {}

    async def fake_batch(items):
        received.extend(items)
        return [(good_label, None) for _ in items]

    monkeypatch.setattr(mod, "_known_bots_in_group", fake_known_bots)
    monkeypatch.setattr(mod, "make_message_repository", lambda: repo)
    monkeypatch.setattr(mod, "_repeater_answer_heat", fake_heat)
    monkeypatch.setattr(sem, "semantic_style_collection_enabled", lambda *, bot_id, group_id: True)

    async def fake_collection_allowed(*, bot_id, group_id):
        return True

    monkeypatch.setattr(sem, "semantic_style_collection_allowed", fake_collection_allowed)
    monkeypatch.setattr(sem, "semantic_label_budget_ok", lambda: True)
    monkeypatch.setattr(sem, "get_semantic_style_group_cursor", lambda *, bot_id, group_id: (0, 0))
    monkeypatch.setattr(sem, "labeled_semantic_style_reply_ids", lambda bot_id, group_id: set(accepted_head))
    monkeypatch.setattr(sem, "label_semantic_style_batch_with_llm", fake_batch)
    monkeypatch.setattr(sem, "is_human_semantic_style_pair", lambda **kwargs: True)
    monkeypatch.setattr(sem, "persist_semantic_style_examples", lambda examples: None)

    def fake_mark(*, bot_id, group_id, processed_at, processed_message_id=0):
        return None

    monkeypatch.setattr(sem, "mark_semantic_style_group_processed", fake_mark)

    await mod._produce_semantic_profile({"bot_id": 1, "group_id": 7})

    replies = [reply for _trigger, reply, _relation in received]
    assert reads.await_count == 3  # 两页消息和一次空页，协议观察与接话共用
    assert len(received) == 24
    assert text(26) in replies
    assert text(25) not in replies
    # reply26 的 trigger 是 msg25（其接话端已被标注），只按 reply_id 过滤，不误排
    reply26 = next(item for item in received if item[1] == text(26))
    assert reply26[0] == text(25)

    def fail_write(examples):
        raise OSError("disk full")

    monkeypatch.setattr(sem, "persist_semantic_style_examples", fail_write)
    monkeypatch.setattr(sem, "mark_semantic_style_group_processed", lambda **kw: pytest.fail("写入失败仍推进游标"))
    with pytest.raises(OSError, match="disk full"):
        await mod._produce_semantic_profile({"bot_id": 1, "group_id": 7})


@pytest.mark.asyncio
async def test_collect_protocol_observations_requires_bot_trigger(monkeypatch) -> None:
    """真人 A 发「请回复「X」」、真人 B 引用回复，不得积累为 Bot 协议证据。"""
    from pallas.product.llm import group_insight_processor as mod
    from pallas.product.llm import repeater_semantic_style as sem
    from pallas.product.llm import semantic_protocol as proto

    messages = [
        _msg(1, 11, "请在 60 秒内发送「签到」", time=1000),  # 真人 trigger
        _msg(2, 12, "签到", time=1010, reply_to_message_id=1),  # 真人引用回复
    ]
    repo = _DummyMessageRepo(messages)
    monkeypatch.setattr(mod, "make_message_repository", lambda: repo)
    monkeypatch.setattr(mod, "_known_bots_in_group", lambda group_id: _async_set())
    monkeypatch.setattr(sem, "get_semantic_style_group_cursor", lambda *, bot_id, group_id: (0, 0))

    recorded: list[tuple] = []
    monkeypatch.setattr(proto, "record_protocol_observation", lambda **kw: recorded.append(kw) or True)

    await mod._collect_protocol_observations(bot_id=100, group_id=42)
    assert recorded == []


@pytest.mark.asyncio
async def test_collect_protocol_observations_records_bot_trigger(monkeypatch) -> None:
    """Bot 发提示、真人引用回复显式命令：记录观察。"""
    from pallas.product.llm import group_insight_processor as mod
    from pallas.product.llm import repeater_semantic_style as sem
    from pallas.product.llm import semantic_protocol as proto

    messages = [
        _msg(1, 100, "请在 60 秒内发送「签到」", time=1000, bot_id=100),  # 本机 Bot trigger
        _msg(2, 12, "签到", time=1010, reply_to_message_id=1),  # 真人引用回复
    ]
    repo = _DummyMessageRepo(messages)
    monkeypatch.setattr(mod, "make_message_repository", lambda: repo)
    monkeypatch.setattr(mod, "_known_bots_in_group", lambda group_id: _async_set())
    monkeypatch.setattr(sem, "get_semantic_style_group_cursor", lambda *, bot_id, group_id: (0, 0))

    recorded: list[tuple] = []
    monkeypatch.setattr(proto, "record_protocol_observation", lambda **kw: recorded.append(kw) or True)

    await mod._collect_protocol_observations(bot_id=100, group_id=42)
    assert len(recorded) == 1
    assert recorded[0]["bot_id"] == 100
    assert recorded[0]["group_id"] == 42
    assert recorded[0]["responder_id"] == 12


@pytest.mark.asyncio
async def test_collect_protocol_observations_matches_recent_prompt_without_quote(monkeypatch) -> None:
    """Bot 提示在前、真人非 quoted 直接发命令：按最近提示配对记录。"""
    from pallas.product.llm import group_insight_processor as mod
    from pallas.product.llm import repeater_semantic_style as sem
    from pallas.product.llm import semantic_protocol as proto

    messages = [
        _msg(1, 100, "请在 60 秒内发送「签到」", time=1000, bot_id=100),  # 本机 Bot 提示
        _msg(2, 12, "签到", time=1010),  # 真人非 quoted 直接回复命令
    ]
    repo = _DummyMessageRepo(messages)
    monkeypatch.setattr(mod, "make_message_repository", lambda: repo)
    monkeypatch.setattr(mod, "_known_bots_in_group", lambda group_id: _async_set())
    monkeypatch.setattr(sem, "get_semantic_style_group_cursor", lambda *, bot_id, group_id: (0, 0))

    recorded: list[tuple] = []
    monkeypatch.setattr(proto, "record_protocol_observation", lambda **kw: recorded.append(kw) or True)

    await mod._collect_protocol_observations(bot_id=100, group_id=42)
    assert len(recorded) == 1
    assert recorded[0]["trigger_text"] == "请在 60 秒内发送「签到」"
    assert recorded[0]["reply_text"] == "签到"
    assert recorded[0]["responder_id"] == 12
    assert recorded[0]["source_message_id"] == 2
    assert recorded[0]["created_at"] == 1010


@pytest.mark.asyncio
async def test_collect_protocol_observations_skips_non_bot_prompt_without_quote(monkeypatch) -> None:
    """真人提示在前、真人非 quoted 回复命令在后：trigger 非 Bot，不记录。"""
    from pallas.product.llm import group_insight_processor as mod
    from pallas.product.llm import repeater_semantic_style as sem
    from pallas.product.llm import semantic_protocol as proto

    messages = [
        _msg(1, 11, "请在 60 秒内发送「签到」", time=1000),  # 真人提示
        _msg(2, 12, "签到", time=1010),  # 真人非 quoted 回复
    ]
    repo = _DummyMessageRepo(messages)
    monkeypatch.setattr(mod, "make_message_repository", lambda: repo)
    monkeypatch.setattr(mod, "_known_bots_in_group", lambda group_id: _async_set())
    monkeypatch.setattr(sem, "get_semantic_style_group_cursor", lambda *, bot_id, group_id: (0, 0))

    recorded: list[tuple] = []
    monkeypatch.setattr(proto, "record_protocol_observation", lambda **kw: recorded.append(kw) or True)

    await mod._collect_protocol_observations(bot_id=100, group_id=42)
    assert recorded == []


@pytest.mark.asyncio
async def test_collect_protocol_observations_picks_most_recent_matching_prompt(monkeypatch) -> None:
    """两条 Bot 提示、真人命令只匹配第二条：配最近一条。"""
    from pallas.product.llm import group_insight_processor as mod
    from pallas.product.llm import repeater_semantic_style as sem
    from pallas.product.llm import semantic_protocol as proto

    messages = [
        _msg(1, 100, "请发送「接受老婆赠送」", time=1000, bot_id=100),
        _msg(2, 100, "请发送「拒绝老婆赠送」", time=1010, bot_id=100),
        _msg(3, 12, "拒绝老婆赠送", time=1020),  # 只命中第二条提示
    ]
    repo = _DummyMessageRepo(messages)
    monkeypatch.setattr(mod, "make_message_repository", lambda: repo)
    monkeypatch.setattr(mod, "_known_bots_in_group", lambda group_id: _async_set())
    monkeypatch.setattr(sem, "get_semantic_style_group_cursor", lambda *, bot_id, group_id: (0, 0))

    recorded: list[tuple] = []
    monkeypatch.setattr(proto, "record_protocol_observation", lambda **kw: recorded.append(kw) or True)

    await mod._collect_protocol_observations(bot_id=100, group_id=42)
    assert len(recorded) == 1
    assert recorded[0]["trigger_text"] == "请发送「拒绝老婆赠送」"
    assert recorded[0]["source_message_id"] == 3


@pytest.mark.asyncio
async def test_collect_protocol_observations_ignores_non_command_reply(monkeypatch) -> None:
    """真人回复不命中任何 Bot 提示的候选命令：不记录。"""
    from pallas.product.llm import group_insight_processor as mod
    from pallas.product.llm import repeater_semantic_style as sem
    from pallas.product.llm import semantic_protocol as proto

    messages = [
        _msg(1, 100, "请在 60 秒内发送「签到」", time=1000, bot_id=100),
        _msg(2, 12, "随便回一句", time=1010),
    ]
    repo = _DummyMessageRepo(messages)
    monkeypatch.setattr(mod, "make_message_repository", lambda: repo)
    monkeypatch.setattr(mod, "_known_bots_in_group", lambda group_id: _async_set())
    monkeypatch.setattr(sem, "get_semantic_style_group_cursor", lambda *, bot_id, group_id: (0, 0))

    recorded: list[tuple] = []
    monkeypatch.setattr(proto, "record_protocol_observation", lambda **kw: recorded.append(kw) or True)

    await mod._collect_protocol_observations(bot_id=100, group_id=42)
    assert recorded == []


@pytest.mark.asyncio
async def test_collect_protocol_observations_quoted_human_trigger_no_fallback(monkeypatch) -> None:
    """真人引用回复真人提示时，即使窗口内有可配对的 Bot 提示也不回退。"""
    from pallas.product.llm import group_insight_processor as mod
    from pallas.product.llm import repeater_semantic_style as sem
    from pallas.product.llm import semantic_protocol as proto

    messages = [
        _msg(1, 11, "请在 60 秒内发送「签到」", time=1000),  # 真人提示
        _msg(2, 100, "请在 60 秒内发送「签到」", time=1005, bot_id=100),  # 更近的 Bot 提示
        _msg(3, 12, "签到", time=1010, reply_to_message_id=1),  # 真人引用真人提示
    ]
    repo = _DummyMessageRepo(messages)
    monkeypatch.setattr(mod, "make_message_repository", lambda: repo)
    monkeypatch.setattr(mod, "_known_bots_in_group", lambda group_id: _async_set())
    monkeypatch.setattr(sem, "get_semantic_style_group_cursor", lambda *, bot_id, group_id: (0, 0))

    recorded: list[tuple] = []
    monkeypatch.setattr(proto, "record_protocol_observation", lambda **kw: recorded.append(kw) or True)

    await mod._collect_protocol_observations(bot_id=100, group_id=42)
    assert recorded == []


@pytest.mark.asyncio
async def test_sweep_semantic_groups_skips_enqueue_when_budget_exhausted(monkeypatch) -> None:
    """预算耗尽时本轮扫描直接返回，不再入队空转 job。"""
    from pallas.product.llm import group_insight_processor as mod

    enqueued = []

    class _FakeStore:
        async def enqueue(self, job):
            enqueued.append(job)

    async def fake_list_group_ids(self, bot_id, *, since_time, limit=32):
        return [42, 7]

    repo = type("R", (), {"list_recent_group_ids_for_bot": fake_list_group_ids})()
    monkeypatch.setattr(mod, "make_message_repository", lambda: repo)

    async def fake_local_bot_ids():
        return {100}

    monkeypatch.setattr(mod, "_local_bot_ids", fake_local_bot_ids)
    monkeypatch.setattr(mod, "build_work_job_store", lambda: _FakeStore())
    monkeypatch.setattr(
        "pallas.product.llm.repeater_semantic_style.semantic_label_budget_ok",
        lambda: False,
    )

    await _sweep_semantic_groups()

    assert enqueued == []


def test_sweep_wake_delay_aligns_to_next_slot_boundary(monkeypatch) -> None:
    from pallas.product.llm import group_insight_processor as mod

    interval = mod._SWEEP_INTERVAL_SEC
    slot = 1787875200  # a UTC slot boundary (multiple of 21600)
    assert slot % interval == 0

    # 1h before the next slot boundary -> wake there. Since a UTC-day boundary is
    # also a slot boundary (86400 % 21600 == 0), this covers the budget flip too.
    now = slot + interval - 3600
    assert mod._sweep_wake_delay(now) == 3600

    # Exactly on a slot boundary -> full cadence to the next one.
    assert mod._sweep_wake_delay(slot) == interval

from types import SimpleNamespace

import pytest

from pallas.product.llm.group_insight_processor import (
    resolve_insight_bot,
    _text,
    build_jargon_insight_job,
    handle_group_insight,
)


def test_recent_groups_deduplicates_each_bot_before_limit():
    bot_ids, since_time, limit = {100, 200}, 1000, 2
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
async def test_retired_semantic_jobs_do_not_read_messages(monkeypatch) -> None:
    from pallas.product.llm import group_insight_processor as mod

    def unexpected_read():
        raise AssertionError("retired job read group messages")

    monkeypatch.setattr(mod, "make_message_repository", unexpected_read)

    result = await handle_group_insight({"task": "semantic", "bot_id": 100, "group_id": 42})
    assert result is None


@pytest.mark.asyncio
async def test_handle_group_insight_dispatch_style_profile_task(monkeypatch) -> None:
    from pallas.product.llm import group_insight_processor as mod

    async def fake_style(payload):
        assert payload["task"] == "style_profile"
        assert payload["group_id"] == 42

    monkeypatch.setattr(mod, "_compute_group_style_profile", fake_style)

    result = await handle_group_insight({"task": "style_profile", "group_id": 42})
    assert result is None


@pytest.mark.asyncio
async def test_handle_group_insight_ignores_unknown_task(monkeypatch) -> None:
    from pallas.product.llm import group_insight_processor as mod

    async def fake_style(payload):
        raise AssertionError("should not dispatch unknown task")

    monkeypatch.setattr(mod, "_compute_group_style_profile", fake_style)

    result = await handle_group_insight({"task": "unknown"})
    assert result is None


@pytest.mark.asyncio
async def test_resolve_insight_bot_prefers_configured_bot(monkeypatch) -> None:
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

    assert await resolve_insight_bot(42) == 777


@pytest.mark.asyncio
async def test_resolve_insight_bot_falls_back_to_min_catalog_bot(monkeypatch) -> None:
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

    assert await resolve_insight_bot(42) == 222


@pytest.mark.asyncio
async def test_resolve_insight_bot_returns_zero_without_catalog_bot(monkeypatch) -> None:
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

    assert await resolve_insight_bot(42) == 0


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

    monkeypatch.setattr(mod, "protocol_base_dir", lambda: tmp_path)
    slot = 5
    now = slot * mod._SWEEP_INTERVAL_SEC
    monkeypatch.setattr(mod, "time", SimpleNamespace(time=lambda: now))
    jobs = [build_jargon_insight_job(bot_id=1, group_id=i, day=slot) for i in range(1, 34)]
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
    assert await mod.enqueue_insights(Store(), jobs, task="jargon", slot=slot) == 32
    assert batches == [(2, 16), (3, 16)]
    now -= mod._SWEEP_INTERVAL_SEC
    assert await mod.enqueue_insights(Store(), jobs, task="jargon", slot=slot) == 1
    assert batches[-1] == (4, 1)


@pytest.mark.asyncio
async def test_sweep_jargon_groups_rotates_cursor_across_rounds(monkeypatch, tmp_path) -> None:
    from pallas.product.llm import group_insight_processor as mod

    monkeypatch.setattr(mod, "protocol_base_dir", lambda: tmp_path)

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

    monkeypatch.setattr(mod, "resolve_insight_bot", fake_resolve)
    monkeypatch.setattr(mod, "build_work_job_store", lambda: _FakeStore())
    monkeypatch.setattr(mod, "_SWEEP_BATCH_SIZE", 2)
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


def test_protocol_respects_legacy_collection_and_circuit_settings(tmp_path, monkeypatch) -> None:
    from pallas.product.llm import semantic_protocol as proto

    monkeypatch.setattr(proto, "protocol_base_dir", lambda: tmp_path)
    monkeypatch.setattr("pallas.product.persona.style_governance.group_style_collection_enabled", lambda **kw: True)
    settings = tmp_path / "settings" / "100" / "42.json"
    settings.parent.mkdir(parents=True)
    settings.write_text('{"collection_enabled": false}')
    assert not proto.protocol_collection_enabled(100, 42)
    assert proto.protocol_collection_enabled(101, 42)

    state = tmp_path / "experiment_state.json"
    assert not proto.protocol_disabled()
    state.write_text('{"channel_circuits":{"protocol_direct":{"disabled":true}}}')
    assert proto.protocol_disabled()
    state.write_text('{"channel_circuits":null}')
    assert proto.protocol_disabled()


def test_collect_protocol_observations_requires_bot_trigger(monkeypatch) -> None:
    """真人 A 发「请回复「X」」、真人 B 引用回复，不得积累为 Bot 协议证据。"""
    from pallas.product.llm import group_insight_processor as mod
    from pallas.product.llm import semantic_protocol as proto

    messages = [
        _msg(1, 11, "请在 60 秒内发送「签到」", time=1000),  # 真人 trigger
        _msg(2, 12, "签到", time=1010, reply_to_message_id=1),  # 真人引用回复
    ]

    recorded: list[tuple] = []
    monkeypatch.setattr(proto, "record_protocol_observation", lambda **kw: recorded.append(kw) or True)

    mod.collect_protocol_observations(bot_id=100, group_id=42, known_bots=set(), unique_map={m.message_id:m for m in messages})
    assert recorded == []


def test_collect_protocol_observations_records_bot_trigger(monkeypatch) -> None:
    """Bot 发提示、真人引用回复显式命令：记录观察。"""
    from pallas.product.llm import group_insight_processor as mod
    from pallas.product.llm import semantic_protocol as proto

    messages = [
        _msg(1, 100, "请在 60 秒内发送「签到」", time=1000, bot_id=100),  # 本机 Bot trigger
        _msg(2, 12, "签到", time=1010, reply_to_message_id=1),  # 真人引用回复
    ]

    recorded: list[tuple] = []
    monkeypatch.setattr(proto, "record_protocol_observation", lambda **kw: recorded.append(kw) or True)

    mod.collect_protocol_observations(bot_id=100, group_id=42, known_bots=set(), unique_map={m.message_id:m for m in messages})
    assert len(recorded) == 1
    assert recorded[0]["bot_id"] == 100
    assert recorded[0]["group_id"] == 42
    assert recorded[0]["responder_id"] == 12


def test_collect_protocol_observations_matches_recent_prompt_without_quote(monkeypatch) -> None:
    """Bot 提示在前、真人非 quoted 直接发命令：按最近提示配对记录。"""
    from pallas.product.llm import group_insight_processor as mod
    from pallas.product.llm import semantic_protocol as proto

    messages = [
        _msg(1, 100, "请在 60 秒内发送「签到」", time=1000, bot_id=100),  # 本机 Bot 提示
        _msg(2, 12, "签到", time=1010),  # 真人非 quoted 直接回复命令
    ]

    recorded: list[tuple] = []
    monkeypatch.setattr(proto, "record_protocol_observation", lambda **kw: recorded.append(kw) or True)

    mod.collect_protocol_observations(bot_id=100, group_id=42, known_bots=set(), unique_map={m.message_id:m for m in messages})
    assert len(recorded) == 1
    assert recorded[0]["trigger_text"] == "请在 60 秒内发送「签到」"
    assert recorded[0]["reply_text"] == "签到"
    assert recorded[0]["responder_id"] == 12
    assert recorded[0]["source_message_id"] == 2
    assert recorded[0]["created_at"] == 1010


def test_collect_protocol_observations_skips_non_bot_prompt_without_quote(monkeypatch) -> None:
    """真人提示在前、真人非 quoted 回复命令在后：trigger 非 Bot，不记录。"""
    from pallas.product.llm import group_insight_processor as mod
    from pallas.product.llm import semantic_protocol as proto

    messages = [
        _msg(1, 11, "请在 60 秒内发送「签到」", time=1000),  # 真人提示
        _msg(2, 12, "签到", time=1010),  # 真人非 quoted 回复
    ]

    recorded: list[tuple] = []
    monkeypatch.setattr(proto, "record_protocol_observation", lambda **kw: recorded.append(kw) or True)

    mod.collect_protocol_observations(bot_id=100, group_id=42, known_bots=set(), unique_map={m.message_id:m for m in messages})
    assert recorded == []


def test_collect_protocol_observations_picks_most_recent_matching_prompt(monkeypatch) -> None:
    """两条 Bot 提示、真人命令只匹配第二条：配最近一条。"""
    from pallas.product.llm import group_insight_processor as mod
    from pallas.product.llm import semantic_protocol as proto

    messages = [
        _msg(1, 100, "请发送「接受老婆赠送」", time=1000, bot_id=100),
        _msg(2, 100, "请发送「拒绝老婆赠送」", time=1010, bot_id=100),
        _msg(3, 12, "拒绝老婆赠送", time=1020),  # 只命中第二条提示
    ]

    recorded: list[tuple] = []
    monkeypatch.setattr(proto, "record_protocol_observation", lambda **kw: recorded.append(kw) or True)

    mod.collect_protocol_observations(bot_id=100, group_id=42, known_bots=set(), unique_map={m.message_id:m for m in messages})
    assert len(recorded) == 1
    assert recorded[0]["trigger_text"] == "请发送「拒绝老婆赠送」"
    assert recorded[0]["source_message_id"] == 3


def test_collect_protocol_observations_ignores_non_command_reply(monkeypatch) -> None:
    """真人回复不命中任何 Bot 提示的候选命令：不记录。"""
    from pallas.product.llm import group_insight_processor as mod
    from pallas.product.llm import semantic_protocol as proto

    messages = [
        _msg(1, 100, "请在 60 秒内发送「签到」", time=1000, bot_id=100),
        _msg(2, 12, "随便回一句", time=1010),
    ]

    recorded: list[tuple] = []
    monkeypatch.setattr(proto, "record_protocol_observation", lambda **kw: recorded.append(kw) or True)

    mod.collect_protocol_observations(bot_id=100, group_id=42, known_bots=set(), unique_map={m.message_id:m for m in messages})
    assert recorded == []


def test_collect_protocol_observations_quoted_human_trigger_no_fallback(monkeypatch) -> None:
    """真人引用回复真人提示时，即使窗口内有可配对的 Bot 提示也不回退。"""
    from pallas.product.llm import group_insight_processor as mod
    from pallas.product.llm import semantic_protocol as proto

    messages = [
        _msg(1, 11, "请在 60 秒内发送「签到」", time=1000),  # 真人提示
        _msg(2, 100, "请在 60 秒内发送「签到」", time=1005, bot_id=100),  # 更近的 Bot 提示
        _msg(3, 12, "签到", time=1010, reply_to_message_id=1),  # 真人引用真人提示
    ]

    recorded: list[tuple] = []
    monkeypatch.setattr(proto, "record_protocol_observation", lambda **kw: recorded.append(kw) or True)

    mod.collect_protocol_observations(bot_id=100, group_id=42, known_bots=set(), unique_map={m.message_id:m for m in messages})
    assert recorded == []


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


def test_protocol_pairs_only_unambiguous_earlier_events(tmp_path, monkeypatch):
    from pallas.product.llm import group_insight_processor as mod, semantic_protocol as proto

    monkeypatch.setattr(proto, "protocol_base_dir", lambda: tmp_path)
    events = [
        _msg(1, 100, "请发送「签到」", time=10),
        _msg(2, 11, "签到", time=9, reply_to_message_id=1),
        _msg(2, 11, "签到", time=11, reply_to_message_id=1),
        _msg(2, 12, "签到", time=12, reply_to_message_id=1),
        _msg(1, 13, "其他", time=13),
        _msg(2, 11, "签到", time=14, reply_to_message_id=1),
        _msg(1, 100, "请发送「签到」", time=15),
        _msg(1, 14, "其他", time=15),
        _msg(2, 11, "签到", time=16, reply_to_message_id=1),
        _msg(2, 11, "签到", time=17, reply_to_message_id=99),
    ]
    for _ in range(2):
        mod.collect_protocol_observations(bot_id=100, group_id=42, known_bots=set(),
                                          unique_map={(m.message_id, m.time, m.user_id): m for m in events})
    assert [(o.created_at, o.responder_id) for o in proto._load_observations()] == [(11, 11), (12, 12)]

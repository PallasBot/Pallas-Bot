import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from pallas.product.llm import availability, daily_budget, task_metrics
from pallas.product.llm.config import LlmConfig
from pallas.product.llm.memory import auto_episode as episode
from pallas.product.llm.memory import auto_ip_knowledge as ip
from pallas.product.llm.memory import auto_person_facts as person
from pallas.product.llm.memory import extraction, observation, ops


def test_memory_ranking_uses_one_fresh_lifecycle_snapshot(monkeypatch):
    from pallas.product.llm.memory import store

    states = iter([{"1": {"frozen": True}, "2": {"weight": 2}}, {}])
    monkeypatch.setattr(ops, "_lifecycle_state", lambda: next(states))
    rows = [{"id": 1, "score": 5}, {"id": 2, "score": 3}]
    cfg = SimpleNamespace(llm_memory_decay_half_life_days=0)
    assert store.apply_memory_lifecycle_overlay(rows, cfg=cfg) == [{"id": 2, "score": 6}]
    assert store.apply_memory_lifecycle_overlay(rows, cfg=cfg) == rows


def turns(*texts, users=(7,)):
    return [
        SimpleNamespace(role="user", user_id=users[i % len(users)], content=text, created_at=i)
        for i, text in enumerate(texts)
    ]


@pytest.fixture
def cfg(monkeypatch, tmp_path):
    person.clear_auto_person_facts_cooldown_for_tests()
    ip.clear_auto_ip_cooldown_for_tests()
    monkeypatch.setenv("PALLAS_MEMORY_AUTO_STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.setattr(daily_budget, "plugin_data_dir", lambda *a, **kw: tmp_path)
    monkeypatch.setattr(task_metrics, "stats_file_path", lambda: tmp_path / "stats.json")
    monkeypatch.setattr(task_metrics, "_counters", {})
    monkeypatch.setattr(availability, "llm_plugin_disabled_for_scope", AsyncMock(return_value=False))
    for module in (episode, ip):
        monkeypatch.setattr(module, "is_llm_memory_store_available", lambda: True)
    return LlmConfig(llm_chat_enabled=True, llm_memory_auto_ip_enabled=True)


@pytest.mark.asyncio
async def test_person_requires_history_and_persists_empty_result(monkeypatch, cfg):
    history = turns("我喜欢打网球", "每周都去球场")
    model = AsyncMock(return_value={"content": '{"facts":[]}'})
    monkeypatch.setattr(person, "list_user_llm_messages", AsyncMock(return_value=history))
    monkeypatch.setattr(extraction, "complete_chat_message", model)
    cfg.llm_memory_auto_person_facts_cooldown_sec = 0
    args = {"bot_id": 1, "group_id": 2, "user_id": 7, "cfg": cfg}
    await person.maybe_auto_save_person_facts(**args)
    model.assert_not_awaited()
    history.append(turns("周末也会练发球")[0])
    await person.maybe_auto_save_person_facts(**args)
    person.clear_auto_person_facts_cooldown_for_tests()
    history.append(turns("你好")[0])
    await person.maybe_auto_save_person_facts(**args)
    model.assert_awaited_once()
    assert person.auto_person_facts_status_snapshot()["daily_budget_used"] == 1
    stats = task_metrics.llm_task_metrics_snapshot()["by_task"]["memory_person_facts"]
    assert stats["extract_empty"] == stats["extract_duplicate"] == stats["extract_prefilter"] == 1
    monkeypatch.setattr(ops, "is_llm_memory_store_available", lambda: False)
    assert (await ops.build_memory_stats())["extraction_today"]["memory_person_facts"]["empty_rate"] == 1
    assert "extraction_today" not in await ops.build_memory_stats(group_id=2)
    history.append(turns("换球拍以后我更喜欢练截击")[0])
    await person.maybe_auto_save_person_facts(**args)
    assert model.await_count == 2


@pytest.mark.asyncio
async def test_ip_prefilter_keeps_evidence_and_reserves_last_slot(monkeypatch, cfg):
    history = turns("晚上吃什么", "今天吃面条", "我想吃米饭", users=(7, 8))
    model = AsyncMock(return_value={"content": '[{"ip":"星港","fact":"主角能隐身","evidence":[1,3]}]'})
    monkeypatch.setattr(ip, "list_group_ambient_messages", AsyncMock(return_value=history))
    monkeypatch.setattr(extraction, "complete_chat_message", model)
    observed = []
    monkeypatch.setattr(observation, "observe", lambda *args: observed.append(args[-1]) or True)
    cfg.llm_memory_auto_ip_daily_budget = 1

    async def run(group):
        return await ip.maybe_auto_save_ip_knowledge(bot_id=1, group_id=group, cfg=cfg)

    await run(2)
    model.assert_not_awaited()
    history[:] = turns("《星港》主角会隐身", "解锁条件是什么", "主角在第二章解锁隐身技能", users=(7, 8))
    assert sum(await asyncio.gather(run(2), run(3))) == 1
    ip.clear_auto_ip_cooldown_for_tests()
    assert not await run(4)
    model.assert_awaited_once()
    assert [e["text"] for e in observed[0]] == [history[0].content, history[2].content]
    assert ip.auto_ip_status_snapshot()["success_rate"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("limit", "status", "attempts"), [(1, None, 1), (2, None, 2), (2, 429, 1)])
async def test_extraction_retries_only_within_daily_limit(monkeypatch, cfg, limit, status, attempts):
    from pallas.product.llm.provider_client import LlmProviderError

    truncated = LlmProviderError("incomplete", status=status, failure_class="incomplete_token_limit")
    model = AsyncMock(side_effect=[truncated, {"content": '{"facts":[]}'}])
    monkeypatch.setattr(extraction, "complete_chat_message", model)
    job = extraction.Extraction("memory_person_facts", (1, 2, 7), 600, limit)
    apply = AsyncMock()
    await job.run(cfg, "提取", "我喜欢网球", apply)
    assert model.await_count == daily_budget.used_today(job.task)["calls"] == attempts
    if attempts == 2:
        first, retry = model.await_args_list
        assert retry.kwargs["options"]["max_tokens"] > first.kwargs["options"]["max_tokens"]
    apply.assert_not_awaited()


@pytest.mark.asyncio
async def test_person_failure_cools_down_but_can_retry(monkeypatch, cfg):
    history = turns("我爱好网球", "每周都去球场", "我喜欢练发球")
    model = AsyncMock(side_effect=[TimeoutError(), {"content": '{"facts":[]}'}])
    monkeypatch.setattr(person, "list_user_llm_messages", AsyncMock(return_value=history))
    monkeypatch.setattr(extraction, "complete_chat_message", model)
    args = {"bot_id": 1, "group_id": 2, "user_id": 7, "cfg": cfg}
    await person.maybe_auto_save_person_facts(**args)
    person.clear_auto_person_facts_cooldown_for_tests()
    await person.maybe_auto_save_person_facts(**args)
    model.assert_awaited_once()
    cfg.llm_memory_auto_person_facts_cooldown_sec = 0
    await person.maybe_auto_save_person_facts(**args)
    assert model.await_count == 2
    assert person.auto_person_facts_status_snapshot()["daily_budget_used"] == 2


@pytest.mark.asyncio
async def test_episode_stages_budget_and_deduplicates_negative_result(monkeypatch, cfg):
    history = turns("周日大家一起聚餐", "晚上六点见", "约好了在南门集合", users=(7, 8))
    repo = SimpleNamespace(find_recent_in_group=AsyncMock(return_value=history))
    model = AsyncMock(return_value={"content": "无。"})
    monkeypatch.setattr(episode, "make_message_repository", lambda: repo)
    monkeypatch.setattr(episode, "complete_chat_message", model)
    monkeypatch.setattr("pallas.product.llm.sender_identity.is_peer_bot", lambda uid: False)
    start = daily_budget.natural_day_start()
    monkeypatch.setattr(daily_budget, "time", SimpleNamespace(time=lambda: start + 60))
    cfg.llm_memory_auto_episode_daily_budget = 4
    cfg.llm_memory_auto_episode_cooldown_sec = 0

    async def run(group):
        await episode.maybe_auto_save_group_episode(bot_id=1, group_id=group, cfg=cfg)

    await run(2)
    await run(3)
    model.assert_awaited_once()
    daily_budget.time.time = lambda: start + 8 * 3600
    await run(2)
    model.assert_awaited_once()
    await run(3)
    assert model.await_count == 2


@pytest.mark.asyncio
async def test_ip_rechecks_quota_after_waiting_and_retries_invalid_response(monkeypatch, cfg):
    history = turns("《星港》主角会隐身", "解锁条件是什么", "第二章解锁技能", users=(7, 8))
    model = AsyncMock(side_effect=[{"content": "格式错误"}, {"content": "[]"}])
    monkeypatch.setattr(ip, "list_group_ambient_messages", AsyncMock(return_value=history))
    monkeypatch.setattr(extraction, "complete_chat_message", model)
    paused = True
    monkeypatch.setattr(extraction, "task_quota_paused", lambda *args: paused)
    cfg.llm_memory_auto_ip_cooldown_sec = 0
    cfg.llm_memory_auto_ip_daily_budget = 2
    args = {"bot_id": 1, "group_id": 2, "cfg": cfg}
    await ip.maybe_auto_save_ip_knowledge(**args)
    assert ip.auto_ip_status_snapshot()["daily_budget_used"] == 0
    paused = False
    await ip.maybe_auto_save_ip_knowledge(**args)
    await ip.maybe_auto_save_ip_knowledge(**args)
    assert model.await_count == 2
    assert ip.auto_ip_status_snapshot()["empty_rate"] == 0.5


def test_auto_state_extraction_ready_uses_mtime_cache_and_invalidates_on_change(tmp_path, monkeypatch):
    import json
    import time

    from pallas.product.llm.memory import auto_state

    state_file = tmp_path / "memory_auto_state.json"
    monkeypatch.setenv("PALLAS_MEMORY_AUTO_STATE_PATH", str(state_file))
    auto_state._STATE_CACHE.clear()
    task_file = auto_state.extraction_path("person_facts")
    now = time.time()
    task_file.write_text(json.dumps({"version": 1, "cooldown": {"k1": now}, "inflight": {}}), encoding="utf-8")

    reads = 0
    real_read = auto_state.Path.read_text

    def counting_read(path, **kwargs):
        nonlocal reads
        if path == task_file:
            reads += 1
        return real_read(path, **kwargs)

    monkeypatch.setattr(auto_state.Path, "read_text", counting_read)
    assert auto_state.extraction_ready("person_facts", "k1", 3600) is False
    assert auto_state.extraction_ready("person_facts", "k1", 3600) is False
    assert reads == 1

    # 外部进程原子替换文件后，缓存自动失效并重新读取。
    auto_state.atomic_write_text(task_file, json.dumps({"version": 1, "cooldown": {"k1": now - 7200}, "inflight": {}}))
    assert auto_state.extraction_ready("person_facts", "k1", 3600) is True
    assert reads == 2


@pytest.mark.parametrize("failure", [OSError("busy"), "{"])
def test_auto_state_retries_failed_read_without_file_change(tmp_path, monkeypatch, failure):
    from pathlib import Path

    from pallas.product.llm.memory import auto_state

    path = tmp_path / "state.json"
    path.write_text('{"cooldown":{"user":42}}')
    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", Mock(side_effect=[failure]))
        assert not auto_state._read_state_cached(path)["cooldown"]
    assert auto_state._read_state_cached(path)["cooldown"] == {"user": 42}

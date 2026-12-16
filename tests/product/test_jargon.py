from __future__ import annotations

import pytest

from pallas.product.jargon import (
    JargonConflictError,
    JargonNotFoundError,
    JargonStoreError,
    clear_jargon_cache_for_tests,
    create_jargon_entry,
    delete_jargon_entry,
    get_jargon_entry,
    list_jargon_entries,
    normalize_jargon_term,
    parse_jargon_response,
    resolve_jargon_prompt_block,
    save_jargon_observation,
    update_jargon_entry,
)
from pallas.product.sharing_groups import clear_sharing_groups_cache, create_sharing_group


@pytest.fixture(autouse=True)
def _jargon_tmp_store(monkeypatch, tmp_path):
    monkeypatch.setenv("PALLAS_JARGON_PATH", str(tmp_path / "jargon.json"))
    monkeypatch.setenv("PALLAS_SHARING_GROUPS_PATH", str(tmp_path / "sharing_groups.json"))
    clear_jargon_cache_for_tests()
    clear_sharing_groups_cache()
    yield
    clear_jargon_cache_for_tests()
    clear_sharing_groups_cache()


def test_jargon_crud_revision_conflict() -> None:
    created = create_jargon_entry(group_id=100, term="xswl", meaning="笑死我了")
    assert created.status == "active"
    assert created.revision == 1
    assert get_jargon_entry(created.entry_id) == created

    updated = update_jargon_entry(
        created.entry_id,
        revision=1,
        meaning="笑死我了（升级版）",
        status="pending",
        confidence=0.5,
    )
    assert updated.revision == 2
    assert updated.status == "pending"
    assert updated.meaning == "笑死我了（升级版）"

    with pytest.raises(JargonConflictError):
        update_jargon_entry(created.entry_id, revision=1, meaning="旧版本")
    with pytest.raises(JargonConflictError):
        create_jargon_entry(group_id=100, term="XSWL", meaning="重复")
    with pytest.raises(JargonNotFoundError):
        update_jargon_entry("missing", revision=1, meaning="不存在")

    delete_jargon_entry(created.entry_id, revision=2)
    assert list_jargon_entries() == []
    with pytest.raises(JargonNotFoundError):
        delete_jargon_entry(created.entry_id)


def test_jargon_observation_activation_and_update_pause() -> None:
    pending = save_jargon_observation(
        group_id=100,
        term="典",
        meaning="经典",
        confidence=0.5,
        evidence_message_id=1,
        evidence_text="这也太典了",
    )
    assert pending is not None
    assert pending.status == "pending"
    assert pending.count == 1

    # 同一条证据重复学习不增加次数
    again = save_jargon_observation(
        group_id=100,
        term="典",
        meaning="经典",
        confidence=0.5,
        evidence_message_id=1,
        evidence_text="这也太典了",
    )
    assert again is not None
    assert again.count == 1

    active = save_jargon_observation(
        group_id=100,
        term="典",
        meaning="经典场面",
        confidence=0.8,
        evidence_message_id=2,
        evidence_text="又来典了",
    )
    assert active is not None
    assert active.status == "active"
    assert active.count == 2
    assert active.meaning == "经典场面"

    paused = update_jargon_entry(active.entry_id, revision=active.revision, allow_update=False)
    unchanged = save_jargon_observation(
        group_id=100,
        term="典",
        meaning="不应覆盖",
        confidence=1.0,
        evidence_message_id=3,
        evidence_text="第三条",
    )
    assert paused.allow_update is False
    assert unchanged == paused


def test_jargon_resolution_respects_sharing_scope_and_non_transitive() -> None:
    create_sharing_group(name="AB", member_group_ids=[100, 200], capabilities={"jargon": True, "corpus": False})
    create_sharing_group(name="BC", member_group_ids=[200, 400], capabilities={"jargon": True, "corpus": False})
    create_jargon_entry(group_id=200, term="小巴", meaning="小巴老师")
    create_jargon_entry(group_id=400, term="大雷", meaning="大雷老师")
    pending = save_jargon_observation(
        group_id=200,
        term="待定词",
        meaning="待定",
        confidence=0.2,
        evidence_message_id=10,
        evidence_text="待定词",
    )
    assert pending is not None
    assert pending.status == "pending"

    block_100, matched_100 = resolve_jargon_prompt_block(100, ["今天小巴来了，大雷呢，待定词"])
    assert "小巴：小巴老师" in block_100
    assert "大雷" not in block_100
    assert "待定词" not in block_100
    assert matched_100 == [("小巴", "小巴老师")]

    block_200, matched_200 = resolve_jargon_prompt_block(200, ["小巴和大雷，还有待定词"])
    assert {term for term, _ in matched_200} == {"小巴", "大雷"}
    assert "大雷：大雷老师" in block_200

    block_300, matched_300 = resolve_jargon_prompt_block(300, ["小巴大雷"])
    assert block_300 == ""
    assert matched_300 == []


@pytest.mark.asyncio
async def test_jargon_parse_and_daily_learning(monkeypatch) -> None:
    parsed = parse_jargon_response(
        '```json\n[{"term":"xswl","meaning":"笑死我了","confidence":0.9,"message_id":12},'
        '{"term":"无效","meaning":"来源不存在","confidence":0.9,"message_id":99}]\n```',
        valid_message_ids={12},
    )
    assert parsed == [{"term": "xswl", "meaning": "笑死我了", "confidence": 0.9, "message_id": 12}]

    from unittest.mock import AsyncMock

    from pallas.product import jargon as mod

    monkeypatch.setattr(mod, "extract_jargon_candidates", AsyncMock(return_value=parsed))
    monkeypatch.setattr("pallas.product.llm.daily_budget.reserve_today", lambda *args, **kwargs: True)
    stats = await mod.learn_jargon_from_messages(
        100,
        [{"message_id": 12, "text": "笑死我了 xswl"}],
    )
    assert stats == {"extracted": 1, "saved": 1, "activated": 1}
    entries = list_jargon_entries(group_id=100)
    assert len(entries) == 1
    assert entries[0].term == "xswl"
    assert entries[0].evidence[0].message_id == 12
    assert normalize_jargon_term("  XSWL ") == "xswl"


def test_jargon_corrupt_store_degrades(monkeypatch, tmp_path) -> None:
    import os
    from pathlib import Path

    Path(os.environ["PALLAS_JARGON_PATH"]).write_text("{bad-json", encoding="utf-8")
    clear_jargon_cache_for_tests()
    assert resolve_jargon_prompt_block(100, ["xswl"]) == ("", [])
    with pytest.raises(JargonStoreError):
        list_jargon_entries()


@pytest.mark.asyncio
async def test_group_insight_jargon_handler_filters_bots_and_learns(monkeypatch) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from pallas.product.llm import group_insight_processor as gip

    rows = [
        SimpleNamespace(message_id=1, user_id=11, plain_text="今天好典", raw_message="今天好典", bot_id=99),
        SimpleNamespace(message_id=2, user_id=99, plain_text="bot 发言", raw_message="bot 发言", bot_id=99),
        SimpleNamespace(message_id=3, user_id=22, plain_text="确实典", raw_message="确实典", bot_id=99),
        SimpleNamespace(message_id=4, user_id=33, plain_text="太典了", raw_message="太典了", bot_id=99),
    ]

    class Repo:
        async def list_group_messages_after(self, group_id, *, after_time, limit):
            assert group_id == 42
            return rows

    learn = AsyncMock(return_value={"extracted": 1, "saved": 1, "activated": 1})
    monkeypatch.setattr(gip, "make_message_repository", lambda: Repo())
    monkeypatch.setattr(gip, "_known_bots_in_group", AsyncMock(return_value={99}))
    monkeypatch.setattr("pallas.product.llm.availability.llm_calls_enabled", lambda: True)
    monkeypatch.setattr("pallas.product.jargon.learn_jargon_from_messages", learn)

    await gip.handle_group_insight({"task": "jargon", "bot_id": 99, "group_id": 42})

    learn.assert_awaited_once()
    group_id, messages = learn.await_args.args
    assert group_id == 42
    assert [item["message_id"] for item in messages] == [1, 3, 4]
    job = gip.build_jargon_insight_job(bot_id=99, group_id=42, day=7)
    assert job.idempotency_key == "group.insight:jargon:99:42:7"

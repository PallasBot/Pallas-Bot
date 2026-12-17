import pytest

from pallas.product.llm.memory.auto_person_facts import (
    _parse_facts,
    _user_turns,
    person_fact_is_admissible,
)
from pallas.product.llm.memory.person_facts import save_person_fact
from pallas.product.llm.session_models import LlmChatTurn


def test_user_turns_only_keeps_user_role_until_limit() -> None:
    turns = [
        LlmChatTurn(role=u["role"], content=u["content"], user_id=u["user_id"], created_at=0)
        for u in [
            {"role": "user", "content": "a", "user_id": 1},
            {"role": "user", "content": "b", "user_id": 1},
            {"role": "user", "content": "c", "user_id": 1},
            {"role": "user", "content": "d", "user_id": 1},
            {"role": "user", "content": "e", "user_id": 1},
            {"role": "user", "content": "f", "user_id": 1},
            {"role": "user", "content": "g", "user_id": 1},
            {"role": "user", "content": "h", "user_id": 1},
            {"role": "user", "content": "i", "user_id": 1},
        ]
    ]
    out = _user_turns(turns)
    assert out.count("\n") == 7
    assert "i" not in out


def test_user_turns_rejects_empty_text() -> None:
    turns = [LlmChatTurn(role="user", content="   ", user_id=1, created_at=0)]
    assert _user_turns(turns) == ""


def test_parse_facts_handles_fenced_and_plain_json() -> None:
    assert _parse_facts('```json\n{"facts": ["爱发表情包", "喜欢夜聊"]}\n```') == ["爱发表情包", "喜欢夜聊"]
    assert _parse_facts('{"facts": []}') == []
    assert _parse_facts("not json") == []


def test_parse_facts_strips_trailing_punct_and_trims_length() -> None:
    import json

    payload = json.dumps({"facts": ["爱发表情包。", "x" * 100]}, ensure_ascii=False)
    out = _parse_facts(payload)
    assert out[0] == "爱发表情包"
    assert len(out[1]) <= 64


def test_person_fact_admission_excludes_style_and_relationship_overlap() -> None:
    assert person_fact_is_admissible("喜欢玩《明日方舟》")
    assert person_fact_is_admissible("雷点：剧透")
    assert not person_fact_is_admissible("喜欢用'牛牛'称呼群友")
    assert not person_fact_is_admissible("习惯使用粗口表达情绪")
    assert not person_fact_is_admissible("喜欢使用表情符号")
    assert not person_fact_is_admissible("习惯在群里连续发送长截图")
    assert not person_fact_is_admissible("群友称呼对方为牛牛")
    assert not person_fact_is_admissible("喜欢逗牛牛并追问回复")


def test_save_person_fact_then_list(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(
        "pallas.product.llm.memory.person_facts._store_path",
        lambda: tmp_path / "person_facts.json",
    )
    save_person_fact(bot_id=1, group_id=2, user_id=3, content="爱发表情包", source="conversation")
    from pallas.product.llm.memory.person_facts import list_person_facts

    assert [f.content for f in list_person_facts(bot_id=1, group_id=2, user_id=3)] == ["爱发表情包"]


@pytest.mark.asyncio
async def test_stale_auto_extraction_cannot_restore_corrected_fact(monkeypatch, tmp_path) -> None:
    import asyncio
    import json

    from pallas.product.llm.config import LlmConfig
    from pallas.product.llm.memory import auto_person_facts, person_facts
    from pallas.product.llm.session_models import LlmChatTurn

    store_path = tmp_path / "person_facts.json"
    monkeypatch.setattr(auto_person_facts.observation, "_data_dir", lambda: tmp_path)
    monkeypatch.setattr(person_facts, "_store_path", lambda: store_path)
    original = person_facts.save_person_fact(
        bot_id=1,
        group_id=2,
        user_id=3,
        content="likes cats",
        source="conversation",
    )
    auto_person_facts.clear_auto_person_facts_cooldown_for_tests()
    monkeypatch.setattr(auto_person_facts, "_cooldown_ok", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(auto_person_facts, "_daily_budget_ok", lambda **_kwargs: True)
    monkeypatch.setattr(auto_person_facts, "_bump_daily_budget", lambda **_kwargs: None)
    monkeypatch.setattr(auto_person_facts, "can_read_persistent_memory", lambda _cfg: True)

    from pallas.product.llm import availability

    async def enabled_for_scope(*_args):
        return False

    async def recent_turns(*_args, **_kwargs):
        return [LlmChatTurn(role="user", content="I still like cats", user_id=3, created_at=1)]

    started = asyncio.Event()
    release = asyncio.Event()

    async def stale_extract(*_args, **_kwargs):
        started.set()
        await release.wait()
        return {"content": json.dumps({"facts": [{"content": "likes cats", "evidence": [1]}]})}

    monkeypatch.setattr(availability, "llm_plugin_disabled_for_scope", enabled_for_scope)
    monkeypatch.setattr(auto_person_facts, "list_user_llm_messages", recent_turns)
    monkeypatch.setattr(auto_person_facts, "complete_chat_message", stale_extract)
    monkeypatch.setattr(auto_person_facts, "memory_llm_sem", lambda: asyncio.Semaphore(1))

    task = asyncio.create_task(
        auto_person_facts.maybe_auto_save_person_facts(
            bot_id=1,
            group_id=2,
            user_id=3,
            cfg=LlmConfig(llm_memory_auto_person_facts_enabled=True),
        )
    )
    await started.wait()
    corrected = person_facts.correct_person_fact(original.fact_id, "likes dogs")
    assert corrected is not None
    release.set()

    assert await task == 0
    assert (
        await auto_person_facts.maybe_auto_save_person_facts(
            bot_id=1,
            group_id=2,
            user_id=3,
            cfg=LlmConfig(llm_memory_auto_person_facts_enabled=True),
        )
        == 0
    )
    assert [fact.content for fact in person_facts.list_person_facts(bot_id=1, group_id=2, user_id=3)] == ["likes dogs"]
    assert "likes cats" not in store_path.read_text(encoding="utf-8")
    assert not auto_person_facts.observation.records((1, 2))

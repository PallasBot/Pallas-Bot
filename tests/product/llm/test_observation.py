from types import SimpleNamespace

import pytest

from pallas.product.llm.memory import observation as obs


def test_clean_evidence():
    turns = [
        SimpleNamespace(role="user", content=text, user_id=i, created_at=i)
        for i, text in enumerate(["", "UP主：视频", "喜欢猫", "喜欢猫", "喜欢狗"])
    ]
    assert [t.content for t in obs.clean(turns)] == ["喜欢猫", "喜欢狗"]
    assert not obs.citations(turns, [2, 99])


def test_review(tmp_path, monkeypatch):
    monkeypatch.setattr(obs, "_data_dir", lambda: tmp_path)
    monkeypatch.setattr(obs, "contains_jargon", lambda group, text: "猫猫" in text)
    scope = (1, 2)
    evidence = [{"user": 3, "text": "我喜欢猫", "time": 1}]
    obs.observe(scope, 3, "喜欢使用猫", evidence)
    obs.observe(scope, 3, "喜欢用猫", evidence)
    assert len(obs.records(scope)) == 1
    assert obs.records(scope)[0]["count"] == 1
    assert not obs.records((2, 2))
    obs.observe(scope, 3, "不喜欢用猫", evidence)
    assert obs.records(scope)[0]["status"] == "conflict"
    assert obs.observe(scope, 0, "【游戏】猫猫是主角", evidence) is None
    assert obs.observe(scope, 3, "爱用猫猫调侃群友", evidence) is None
    assert obs.observe(scope, 0, "【游戏】戏称主角为甲", evidence) is None
    assert len(obs.records(scope)) == 2
    assert obs.classify(2, 0, "大家约好周六去猫猫店", event=True) not in {"jargon", "joke"}
    assert obs.classify(2, 0, "这群里猫猫的意思是主角", event=True) == "jargon"
    assert obs.key("【游戏】主角（关键词：甲）") == obs.key("【游戏】主角（关键词：乙）")


@pytest.mark.asyncio
async def test_ip_confirm_failure_retry_and_forget(tmp_path, monkeypatch):
    from pallas.product.llm.memory import store

    monkeypatch.setattr(obs, "_data_dir", lambda: tmp_path)
    monkeypatch.setattr(obs, "contains_jargon", lambda *_: False)
    scope = (1, 2)
    evidence = [{"user": 3, "text": "证据", "time": 1}]

    async def fail(*args, **kwargs):
        return False

    async def save(*args, **kwargs):
        assert args == (1, 2, "【游戏】更正内容")
        assert kwargs["source"] == "auto_ip_knowledge"
        return True

    monkeypatch.setattr(store, "save_memory_entry", fail)
    row = obs.observe(scope, 0, "【游戏】主角", evidence)
    with pytest.raises(ValueError):
        await obs.review(scope, {**row, "action": "confirm"})
    retry = obs.records(scope)[0]
    assert retry["status"] == "pending"
    monkeypatch.setattr(store, "save_memory_entry", save)
    await obs.review(scope, {**retry, "action": "confirm", "content": "【游戏】更正内容"})
    assert obs.records(scope)[0]["status"] == "accepted"
    obs.redact(scope, 0, "【游戏】更正内容")
    assert not obs.records(scope)
    assert obs.observe(scope, 0, row["content"], evidence) is None


def test_shared_jargon(monkeypatch):
    from pallas.product import jargon

    entries = [
        SimpleNamespace(group_id=gid, term=term, status=status)
        for gid, term, status in [
            (2, "本群", "pending"),
            (3, "共享", "active"),
            (3, "私有", "pending"),
            (4, "隔离", "active"),
        ]
    ]
    monkeypatch.setattr(jargon, "_load_cached_entries", lambda: entries)
    monkeypatch.setattr(jargon, "resolve_shared_group_ids", lambda *_: {2, 3})
    assert jargon.contains_jargon(2, "本群用语")
    assert jargon.contains_jargon(2, "共享用语")
    assert not jargon.contains_jargon(2, "私有隔离")


def test_merge_and_expiry(monkeypatch, tmp_path):
    monkeypatch.setattr(obs, "_data_dir", lambda: tmp_path)
    monkeypatch.setattr(obs, "contains_jargon", lambda *_: False)
    scope = (1, 2)
    first = obs.observe(scope, 3, "喜欢猫", [{"text": "甲"}])
    second = obs.observe(scope, 3, "爱猫", [{"text": "乙"}])
    obs.change(scope, {**second, "action": "merge", "target": first["id"]})
    rows = obs.records(scope)
    assert len(rows) == 1 and rows[0]["count"] == 2
    with pytest.raises(ValueError):
        obs.change(scope, {**first, "action": "forget"})
    assert obs.maintain(rows, rows[0]["updated"] + 31 * 86400)
    assert not rows[0]["evidence"]

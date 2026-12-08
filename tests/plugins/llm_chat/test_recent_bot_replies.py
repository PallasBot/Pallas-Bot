from __future__ import annotations

from types import SimpleNamespace

import pytest


@pytest.mark.asyncio
async def test_load_recent_bot_plain_replies_returns_latest_self_echoes_in_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from packages.llm_chat.chat_message import load_recent_bot_plain_replies

    rows = [
        SimpleNamespace(user_id=10, bot_id=20, message_id=101, plain_text="positive echo"),
        SimpleNamespace(user_id=10, bot_id=21, message_id=101, plain_text="positive echo"),
        SimpleNamespace(user_id=10, bot_id=20, message_id=-202, plain_text="negative echo"),
        SimpleNamespace(user_id=10, bot_id=21, message_id=-202, plain_text="negative echo"),
        SimpleNamespace(user_id=10, bot_id=20, message_id=303, plain_text="same text"),
        SimpleNamespace(user_id=10, bot_id=20, message_id=404, plain_text="same text"),
        SimpleNamespace(user_id=10, bot_id=20, message_id=0, plain_text="no ID"),
        SimpleNamespace(user_id=10, bot_id=20, plain_text="no ID"),
        SimpleNamespace(user_id=10, bot_id=20, message_id=505, plain_text="valid after CQ"),
        SimpleNamespace(user_id=10, bot_id=21, message_id=505, plain_text="[CQ:image,file=x]"),
        SimpleNamespace(user_id=10, bot_id=20, message_id=515, plain_text="valid after empty"),
        SimpleNamespace(user_id=10, bot_id=21, message_id=515, plain_text="   "),
        SimpleNamespace(user_id=10, bot_id=20, message_id=606, plain_text="latest one"),
        SimpleNamespace(user_id=10, bot_id=21, message_id=606, plain_text="latest one"),
        SimpleNamespace(user_id=10, bot_id=20, message_id=707, plain_text="latest two"),
        SimpleNamespace(user_id=20, bot_id=10, message_id=808, plain_text="human sent through this bot"),
    ]
    repo = SimpleNamespace(find_recent_in_group=lambda *_args, **_kwargs: None)
    queries: list[dict[str, object]] = []

    async def find_recent(*_args, **kwargs):
        queries.append(kwargs)
        return rows

    repo.find_recent_in_group = find_recent
    monkeypatch.setattr("pallas.core.foundation.db.make_message_repository", lambda: repo)

    expected = [
        "positive echo",
        "negative echo",
        "same text",
        "same text",
        "no ID",
        "no ID",
        "valid after CQ",
        "valid after empty",
        "latest one",
        "latest two",
    ]
    assert await load_recent_bot_plain_replies(10, 20, limit=20) == expected
    assert await load_recent_bot_plain_replies(10, 20, limit=6) == expected[-6:]
    assert await load_recent_bot_plain_replies(10, 20, limit=0) == ["latest two"]
    assert [query.get("user_id") for query in queries] == [10, 10, 10]
    assert [query.get("limit") for query in queries] == [48, 48, 48]


@pytest.mark.asyncio
async def test_load_recent_bot_plain_replies_repo_failure_returns_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    from packages.llm_chat.chat_message import load_recent_bot_plain_replies

    async def fail(*_args, **_kwargs):
        raise RuntimeError("db unavailable")

    repo = SimpleNamespace(find_recent_in_group=fail)
    monkeypatch.setattr("pallas.core.foundation.db.make_message_repository", lambda: repo)

    assert await load_recent_bot_plain_replies(10, 20) == []

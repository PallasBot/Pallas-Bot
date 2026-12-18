import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from packages.request_handler import auto
from packages.request_handler.storage import merge_write_bot_entry, merge_write_bot_nested_entries


def test_merge_write_bot_nested_entries_preserves_other_bot_updates(tmp_path: Path) -> None:
    path = tmp_path / "pending_group_requests.json"
    path.write_text(
        ('{\n  "1001": {"g1": {"flag": "old"}},\n  "2002": {"g2": {"flag": "keep"}}\n}\n'),
        encoding="utf-8",
    )

    stale_snapshot = {
        "1001": {"g1": {"flag": "old"}},
        "2002": {"g2": {"flag": "stale"}},
    }
    stale_snapshot["1001"].pop("g1")

    merge_write_bot_nested_entries(path, stale_snapshot, "1001")

    assert json.loads(path.read_text(encoding="utf-8")) == {"2002": {"g2": {"flag": "keep"}}}


def test_merge_write_bot_entry_preserves_other_bot_updates(tmp_path: Path) -> None:
    path = tmp_path / "last_notified_request.json"
    path.write_text(
        (
            "{\n"
            '  "1001": {"kind": "group", "target_id": "1", "ts": 1},\n'
            '  "2002": {"kind": "friend", "target_id": "2", "ts": 99}\n'
            "}\n"
        ),
        encoding="utf-8",
    )

    stale_snapshot = {
        "1001": {"kind": "group", "target_id": "3", "ts": 2},
        "2002": {"kind": "friend", "target_id": "2", "ts": 1},
    }
    stale_snapshot.pop("1001")

    merge_write_bot_entry(path, stale_snapshot, "1001")

    assert json.loads(path.read_text(encoding="utf-8")) == {"2002": {"kind": "friend", "target_id": "2", "ts": 99}}


def test_group_invite_owner_bypasses_auto_switch(monkeypatch) -> None:
    monkeypatch.setattr(auto, "pending_group", {"1": {"g": {"flag": "fg", "user_id": 42}}})
    monkeypatch.setattr(
        auto,
        "BotConfig",
        lambda _bid: SimpleNamespace(
            auto_accept_group=AsyncMock(return_value=False),
            auto_accept_friend=AsyncMock(return_value=False),
        ),
    )
    monkeypatch.setattr(auto, "user_is_bot_admin", AsyncMock(return_value=True))
    assert asyncio.run(auto.enabled("1", "group", "g"))


def test_queued_owner_invite_does_not_consume_daily_limit(tmp_path, monkeypatch) -> None:
    now = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0)
    clock = [now.timestamp()]
    monkeypatch.setattr(auto, "DATA_DIR", tmp_path)
    monkeypatch.setattr(auto, "time", lambda: clock[0])
    monkeypatch.setattr(auto, "randint", lambda *_: 120)
    monkeypatch.setattr(auto, "pending_group", {"1": {"g": {"flag": "fg", "user_id": 42}}})
    monkeypatch.setattr(auto, "limit", lambda state, kind: 1)
    monkeypatch.setattr(
        auto,
        "BotConfig",
        lambda _bid: SimpleNamespace(
            auto_accept_group=AsyncMock(return_value=False),
            auto_accept_friend=AsyncMock(return_value=False),
        ),
    )
    monkeypatch.setattr(auto, "user_is_bot_admin", AsyncMock(return_value=True))
    group = AsyncMock(return_value=(True, "ok"))
    monkeypatch.setattr(auto, "approve_group_invite_by_gid", group)
    monkeypatch.setattr(auto, "clear_quick_approve_state", lambda *args: None)
    state_path = tmp_path / "auto_1.json"
    state_path.write_text(
        json.dumps({"day": now.date().isoformat(), "friend": 0, "group": 1, "queue": [], "due": 0}),
        encoding="utf-8",
    )
    assert auto.enqueue("1", "group", "g", "fg")
    clock[0] += 120
    asyncio.run(auto.process(SimpleNamespace(self_id="1")))
    assert group.await_count == 1
    assert auto.state_for("1")["group"] == 1


def test_auto_queue_waits_for_next_day_without_blocking_other_kind(tmp_path, monkeypatch) -> None:
    now = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0)
    clock = [now.timestamp()]
    monkeypatch.setattr(auto, "DATA_DIR", tmp_path)
    monkeypatch.setattr(auto, "time", lambda: clock[0])
    monkeypatch.setattr(auto, "randint", lambda *_: 120)
    monkeypatch.setattr(auto, "pending_friend", {"1": {"a": "fa", "b": "fb"}})
    monkeypatch.setattr(auto, "pending_group", {"1": {"g": {"flag": "fg"}}})
    monkeypatch.setattr(auto, "limit", lambda state, kind: 1)
    monkeypatch.setattr(auto, "enabled", AsyncMock(return_value=True))
    friend = AsyncMock(return_value=(True, "ok"))
    group = AsyncMock(return_value=(True, "ok"))
    monkeypatch.setattr(auto, "approve_friend_by_uid", friend)
    monkeypatch.setattr(auto, "approve_group_invite_by_gid", group)
    monkeypatch.setattr(auto, "clear_quick_approve_state", lambda *args: None)
    bot = SimpleNamespace(self_id="1")

    assert auto.enqueue("1", "friend", "a", "fa")
    assert auto.enqueue("1", "friend", "b", "fb")
    assert auto.enqueue("1", "group", "g", "fg")
    notice = auto.queue_notice("1", ["group", "g", "fg"])
    assert "0/1" in notice and "第 1 位" in notice and "明日" not in notice
    clock[0] += 120
    asyncio.run(auto.process(bot))
    clock[0] += 120
    asyncio.run(auto.process(bot))
    assert friend.await_count == 1
    assert group.await_count == 1
    assert auto.state_for("1")["queue"] == [["friend", "b", "fb"]]
    notice = auto.queue_notice("1", ["friend", "b", "fb"])
    assert "1/1" in notice and "第 1 位" in notice and "明日" in notice
    clock[0] = (now + timedelta(days=1)).timestamp()
    asyncio.run(auto.process(bot))
    assert friend.await_count == 2
    assert auto.state_for("1")["queue"] == []

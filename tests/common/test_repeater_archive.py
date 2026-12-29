"""Local repeater diagnostics are opt-in, bounded and searchable after restart."""

import json
from types import SimpleNamespace

import pytest

from pallas.core.foundation import repeater_archive as archive
from pallas.product.llm import secret_guard


@pytest.fixture
def configured(tmp_path, monkeypatch):
    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(archive, "_epoch", None)
    monkeypatch.setattr(archive, "_configured", None)
    now = [1000.0]
    monkeypatch.setattr(archive, "time", SimpleNamespace(time=lambda: now[0]))
    monkeypatch.setattr(secret_guard, "collect_secret_values", lambda **_: ["TEST-secret-value"])
    yield now
    archive.configure_archive(False)


def entry(now, message_id, source, *, bot=1, group=2):
    return archive.Entry(
        {
            "bot_id": bot,
            "group_id": group,
            "message_id": message_id,
            "at": now,
            "steps": [],
            "total_ms": 1,
            "outcome": "miss",
            "learn": None,
            "learn_ms": None,
            "complete_origin": True,
        },
        source,
        ("sent",),
        False,
        now,
    )


def test_offline_replay_learns_only_from_previous_messages():
    from pallas.core.platform.ingress.repeater_groups import replay_messages

    rows = [SimpleNamespace(message_id=i, raw_message=k, keywords=k, time=i) for i, k in enumerate("ABABA")]
    result = replay_messages([rows[0], *rows])
    assert result["messages"] == 5
    assert result["hits"] == 3
    assert result["replay"] == [3, 1, 0, 0]
    for row in rows:
        row.keywords = ""
        row.plain_text = row.raw_message
    assert replay_messages(rows, lambda text, topK: [text]) == result


def test_group_replay_scopes_and_deduplicates(configured):
    from pallas.core.platform.ingress.repeater_groups import summarize

    archive.configure_archive(True)
    first = entry(configured[0], 1, "private")
    first.timeline.update(outcome="sent", delivery="cross", learn="enqueued", replay=[1, 1, 0, 0], selected=[1, 0, 0, 0])
    second = entry(configured[0], 2, "hidden")
    second.timeline.update(steps=[{"stage": "select", "reason": "reject_count"}], replay=[1, 0, 0, 0])
    archive._write_batch(archive.archive_epoch(), [first, second, entry(configured[0], 3, "other", group=4)])
    rows = archive.group_timelines(2)
    result = summarize([*rows, first.timeline])
    assert result["messages"] == 2 and result["cross"] == result["answers"] == result["learned"] == 1
    assert result["reasons"] == {"reject_count": 1}
    assert result["replay"] == [2, 1, 0, 0]
    assert result["references"] == result["retained"] == [1, 0, 0, 0]
    assert "private" not in str(result)
    configured[0] += 86401
    assert not archive.group_timelines(2)


def test_opt_in_restart_search_and_disable(configured):
    assert not archive.archive_path().exists()
    assert not archive.search_records()["archive_enabled"]
    archive.configure_archive(True)
    epoch = archive.archive_epoch()
    assert epoch is not None
    sent = entry(configured[0], -10, "牛牛 100% TEST-secret-value [CQ:image,file=private]")
    sent.timeline["outcome"] = "sent"
    sent.delivered = ("实际发送 TEST-secret-value", None, "a" * 200)
    reply_only = entry(configured[0], 21, None)
    reply_only.timeline["outcome"] = "sent"
    reply_only.delivered = ("已回复",)
    archive._write_batch(
        epoch,
        [
            sent,
            entry(configured[0], -10, "牛牛 100%", bot=3),
            entry(configured[0], 20, "牛牛 1000"),
            reply_only,
        ],
    )
    archive.configure_archive(True)
    assert archive.archive_epoch() == epoch
    result = archive.search_records(keyword="100%", bot_id=1)
    assert [row["message_id"] for row in result["recent"]] == [-10]
    preview = result["recent"][0]["trigger_preview"]
    assert preview["reply_text"].startswith("实际发送 [已屏蔽]\n") and len(preview["reply_text"]) == 120
    assert preview["reply_text"].endswith("…")
    assert archive.search_records(message_id=21)["recent"][0]["trigger_preview"]["reply_text"] == "已回复"
    assert archive.search_records(message_id=21)["recent"][0]["trigger_preview"]["text"] == ""
    assert "reply_text" not in archive.search_records(message_id=20)["recent"][0]["trigger_preview"]
    assert archive.search_records(message_id=-10, limit=1)["has_more"]
    assert archive.search_records(keyword="TEST-secret-value")["recent"] == []
    assert archive.search_records(keyword="private")["recent"] == []
    assert archive.read_record(2, -10, 1)[1]["source"] == "牛牛 100% [已屏蔽] [媒体]"
    archive.configure_archive(False)
    assert archive.read_record(2, -10, 1) is None
    archive.configure_archive(True)
    archive._write_batch(epoch, [entry(configured[0], 99, "old in flight")])
    assert archive.search_records()["recent"] == []


def test_expiry_and_limits(configured, monkeypatch):
    archive.configure_archive(True)
    epoch = archive.archive_epoch()
    monkeypatch.setattr(archive, "MAX_RECORDS", 2)
    monkeypatch.setattr(archive, "MAX_BYTES", 4096)
    monkeypatch.delenv("PALLAS_REPEATER_ARCHIVE_MAX_RECORDS", raising=False)
    monkeypatch.delenv("PALLAS_REPEATER_ARCHIVE_MAX_BYTES", raising=False)
    result = archive.search_records()
    assert (result["max_records"], result["max_bytes"]) == (2, 4096)
    for i in range(3):
        configured[0] += 1
        archive._write_batch(epoch, [entry(configured[0], i + 1, "x" * 30)])
    assert [row["message_id"] for row in archive.search_records()["recent"]] == [3, 2]
    configured[0] += 24 * 3600
    assert archive.search_records()["recent"] == []
    archive.cleanup_archive()
    assert archive.read_record(2, 3, 1) is None
    monkeypatch.setattr(archive, "MAX_BYTES", 10)
    archive._write_batch(epoch, [entry(configured[0], 7, "over byte cap")])
    assert archive.search_records()["recent"] == []
    monkeypatch.setenv("PALLAS_REPEATER_ARCHIVE_MAX_RECORDS", "1")
    monkeypatch.setenv("PALLAS_REPEATER_ARCHIVE_MAX_BYTES", "1048576")
    for i in range(2):
        configured[0] += 1
        archive._write_batch(epoch, [entry(configured[0], 10 + i, "env override")])
    result = archive.search_records()
    assert [row["message_id"] for row in result["recent"]] == [11]
    assert (result["max_records"], result["max_bytes"]) == (1, 1048576)


def test_search_paginates_past_50000_records(configured, monkeypatch):
    from packages.pb_webui.console_openapi_models import RepeaterArchiveSearch

    monkeypatch.setenv("PALLAS_REPEATER_ARCHIVE_MAX_RECORDS", "70000")
    archive.configure_archive(True)
    now = configured[0]
    timeline = json.dumps(entry(now, 1, None).timeline)
    with archive._transaction(write=True) as db:
        db.execute(
            """WITH RECURSIVE ids(id) AS (
                   VALUES (1) UNION ALL SELECT id + 1 FROM ids WHERE id < 60002
               )
               INSERT INTO entries
               SELECT 2, id, 1, ?, ?, ?, json_set(?, '$.message_id', id), NULL, '[]', 0, ?
               FROM ids""",
            (now, now + 3600, now, timeline, len(timeline)),
        )
    for offset, has_more in ((60_000, True), (60_001, False)):
        request = RepeaterArchiveSearch(offset=offset, limit=1)
        result = archive.search_records(**request.model_dump())
        assert [row["message_id"] for row in result["recent"]] == [offset + 1]
        assert result["has_more"] is has_more


@pytest.mark.asyncio
async def test_async_writer_coalesces(configured):
    archive.configure_archive(True)
    epoch = archive.archive_epoch()
    record = entry(configured[0], 5, "first")
    archive.enqueue(epoch, record.timeline, record.source, (), False)
    configured[0] += 1
    archive.enqueue(epoch, record.timeline, "updated", ("reply",), False)
    await archive.flush_archive()
    assert archive.read_record(2, 5, 1)[1]["source"] == "updated"

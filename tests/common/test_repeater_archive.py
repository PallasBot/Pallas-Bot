"""Local repeater diagnostics are opt-in, bounded and searchable after restart."""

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


def test_opt_in_restart_search_and_disable(configured):
    assert not archive.archive_path().exists()
    assert not archive.search_records()["archive_enabled"]
    archive.configure_archive(True)
    epoch = archive.archive_epoch()
    assert epoch is not None
    archive._write_batch(
        epoch,
        [
            entry(configured[0], -10, "牛牛 100% TEST-secret-value [CQ:image,file=private]"),
            entry(configured[0], -10, "牛牛 100%", bot=3),
            entry(configured[0], 20, "牛牛 1000"),
        ],
    )
    archive.configure_archive(True)
    assert archive.archive_epoch() == epoch
    result = archive.search_records(keyword="100%", bot_id=1)
    assert [row["message_id"] for row in result["recent"]] == [-10]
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

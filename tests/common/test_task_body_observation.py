"""Task diagnostics collect no text without consent and expire independently."""

from types import SimpleNamespace

import pytest

from pallas.core.foundation import task_body_observation as body
from pallas.product.llm import secret_guard


@pytest.fixture
def clock(tmp_path, monkeypatch):
    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    now = [1000.0]
    monkeypatch.setattr(body, "time", SimpleNamespace(time=lambda: now[0]))
    monkeypatch.setattr(secret_guard, "collect_secret_values", lambda: ["TEST-secret-value"])
    return now


def test_default_off_and_disable_erases_all_scopes(clock):
    assert not body.get_task_body_setting()
    body.record_task_body("turn", "first", input_text="not collected")
    assert not body.task_body_path().exists()
    assert body.read_task_body_previews("turn", ["first"]) == {}
    assert not body.task_body_path().exists()
    assert body.set_task_body_enabled(True)
    body.record_task_body("turn", "first", input_text="hello", output_text="confirmed")
    body.record_task_body("media", "first", input_text="draw a dog")
    assert body.read_task_body("turn", "first")["input_text"] == "hello"
    assert body.read_task_body("media", "first")["input_text"] == "draw a dog"
    assert body.read_task_body_previews("turn", ["first", "unrecorded"]) == {
        "first": {"text": "hello", "expires_at": clock[0] + 48 * 3600}
    }
    assert body.read_task_body_previews("turn", ["first"], reply_ids={"first"}) == {
        "first": {"text": "hello", "reply_text": "confirmed", "expires_at": clock[0] + 48 * 3600}
    }
    assert not body.set_task_body_enabled(False)
    assert not body.task_body_enabled()
    assert body.read_task_body_previews("turn", ["first"]) == {}
    assert body.read_task_body("turn", "first") is None
    body.record_task_body("turn", "first", input_text="not collected again")
    body.set_task_body_enabled(True)
    assert body.read_task_body_previews("turn", ["first"]) == {}
    assert body.read_task_body("turn", "first") is None
    assert body.read_task_body("media", "first") is None
    body.record_task_body("turn", "first", output_text="old in-flight reply")
    assert body.read_task_body("turn", "first") is None


def test_text_is_redacted_bounded_and_expires_without_refresh(clock, monkeypatch):
    body.set_task_body_enabled(True)
    monkeypatch.setattr(body, "TEXT_LIMIT", 40)
    body.record_task_body("turn", "turn1", input_text="hello TEST-secret-value [CQ:image,file=private]")
    row = body.read_task_body("turn", "turn1")
    assert row["input_text"] == "hello [已屏蔽] [媒体]"
    expiry = row["expires_at"]
    monkeypatch.setattr(body, "PREVIEW_LIMIT", 10)
    assert body.read_task_body_previews("turn", ["turn1"]) == {
        "turn1": {"text": "hello [已屏…", "expires_at": expiry}
    }
    clock[0] += 10
    body.record_task_body("turn", "turn1", output_text="sent TEST-secret-value")
    body.record_task_body("turn", "turn1", output_text="a" * 200, append_output=True)
    row = body.read_task_body("turn", "turn1")
    assert row["output_text"].startswith("sent [已屏蔽]\n") and len(row["output_text"]) == 40
    assert row["expires_at"] == expiry
    assert body.read_task_body_previews("turn", ["turn1"], reply_ids={"turn1"}) == {
        "turn1": {"text": "hello [已屏…", "reply_text": "sent [已屏蔽…", "expires_at": expiry}
    }
    clock[0] = expiry
    assert body.read_task_body_previews("turn", ["turn1"], reply_ids={"turn1"}) == {}
    body.cleanup_task_bodies()
    assert body.read_task_body("turn", "turn1") is None


def test_oldest_records_evicted_when_limit_reached(clock, monkeypatch):
    body.set_task_body_enabled(True)
    monkeypatch.setattr(body, "MAX_RECORDS", 2)
    for i in range(3):
        body.record_task_body("turn", str(i), input_text=str(i))
        clock[0] += 1
    assert body.read_task_body("turn", "0") is None
    assert body.read_task_body("turn", "1")["input_text"] == "1"
    assert body.read_task_body("turn", "2")["input_text"] == "2"


def test_chat_pressure_preserves_recent_draw_bodies(clock, monkeypatch):
    body.set_task_body_enabled(True)
    monkeypatch.setattr(body, "MAX_RECORDS", 3)
    monkeypatch.setattr(body, "MEDIA_RESERVE", 1)
    body.record_task_body("media", "draw", input_text="庄方宜")
    for i in range(5):
        clock[0] += 1
        body.record_task_body("turn", str(i), input_text=str(i))
    assert body.read_task_body("media", "draw")["input_text"] == "庄方宜"
    assert body.read_task_body("turn", "2") is None
    clock[0] += body.RETENTION_HOURS * 3600
    assert body.read_task_body("media", "draw") is None


def test_draw_preview_budget_evicts_only_oldest_thumbnails(clock, monkeypatch):
    import json

    body.set_task_body_enabled(True)
    previews = [{"name": "黍", "thumbnail": "abc"}]
    monkeypatch.setattr(body, "MAX_PREVIEW_BYTES", len(json.dumps(previews).encode()) * 2)
    for key in ("a", "b", "c"):
        body.record_task_body("media", key, input_text=key)
        body.save_draw_previews(key, previews)
    assert not body.read_draw_previews("a")
    assert body.read_task_body("media", "a")["input_text"] == "a"
    assert body.read_draw_previews("b") == body.read_draw_previews("c") == previews
    body.save_draw_previews("a", previews * 4)
    assert not body.read_draw_previews("a") and body.read_draw_previews("b")

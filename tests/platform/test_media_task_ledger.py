from __future__ import annotations

import asyncio
import json
import time
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import APIRouter, FastAPI, UploadFile
from fastapi.testclient import TestClient

from packages.pb_webui.media_tasks_api import register_media_tasks_router
from pallas.core.foundation.config import TaskManager
from pallas.core.platform.ai_callback import media_task_ledger as ledger
from pallas.core.platform.ai_callback import runner as ai_callback_runner


@pytest.fixture(autouse=True)
def isolate_media_task_ledger(monkeypatch: pytest.MonkeyPatch, tmp_path):
    path = tmp_path / "media_tasks.json"
    monkeypatch.setattr(ledger, "media_task_store_path", lambda: path)
    monkeypatch.setattr("pallas.core.foundation.task_body_observation.task_body_path", lambda: tmp_path / "body.sqlite3")
    monkeypatch.delenv("PALLAS_BOT_ROLE", raising=False)
    monkeypatch.setattr("pallas.core.platform.coord.redis_settings.coord_redis_task_required", lambda: False)
    monkeypatch.setattr("pallas.core.platform.coord.redis_settings.coord_redis_enabled", lambda: False)
    monkeypatch.setattr(TaskManager, "_tasks", {})
    monkeypatch.setattr(TaskManager, "_terminal", {})
    monkeypatch.setattr(TaskManager, "_lock", asyncio.Lock())
    return path


def make_task(task_id: str, task_type: str = "sing", *, group_id: int = 2, bot_id: str = "1", **extra):
    return {
        "bot_id": bot_id,
        "group_id": group_id,
        "user_id": 3,
        "task_type": task_type,
        "start_time": 1_000.0,
        **extra,
        "request_id": task_id,
    }


def test_ledger_records_lifecycle_filters_and_derived_timings(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    clock = {"now": 1_000.0}
    monkeypatch.setattr(ledger.time, "time", lambda: clock["now"])

    ledger.record_media_task_submitted(
        "sing-1",
        make_task(
            "sing-1",
            "sing",
            start_time=1_000.0,
            song_id="42",
            speaker="pallas",
            chunk_index=0,
            key=0,
        ),
    )
    clock["now"] = 1_005.0
    ledger.record_media_task_submitted(
        "tts-1",
        make_task("tts-1", "tts", start_time=1_005.0, group_id=0, text_chars=12),
    )
    clock["now"] = 1_010.0
    ledger.record_media_task_submitted(
        "draw-1",
        make_task("draw-1", "draw", start_time=1_010.0, group_id=0, prompt_chars=20),
    )
    ledger.record_media_task_submitted("chat-1", make_task("chat-1", "llm_chat", user_text="secret"))

    clock["now"] = 1_012.0
    ledger.record_media_task_callback_received("sing-1", make_task("sing-1", "sing"))
    clock["now"] = 1_013.0
    ledger.record_media_task_delivery_started("sing-1", processing_id=None, at=1_013.0)
    clock["now"] = 1_015.0
    ledger.record_media_task_outcome(
        "sing-1",
        delivery_finished_at=1_014.0,
        succeeded=True,
        task_status=make_task("sing-1", "sing"),
        result={"file_size": 1234, "song_id": "42", "chunk_index": 0, "key": 0},
    )
    clock["now"] = 1_020.0
    ledger.record_media_task_outcome(
        "tts-1",
        succeeded=False,
        task_status=make_task("tts-1", "tts"),
        failure_class="task_failed",
    )

    result = ledger.list_media_tasks(now=1_025.0)
    assert result["counts"] == {
        "all": 3,
        "active": 1,
        "succeeded": 1,
        "failed": 1,
        "cancelled": 0,
        "timeout": 0,
        "interrupted": 0,
    }
    assert [item["request_id"] for item in result["items"]] == ["draw-1", "tts-1", "sing-1"]
    sing = ledger.get_media_task("sing-1", now=1_025.0)
    assert sing is not None
    assert sing["state"] == "succeeded"
    assert sing["queue_wait_ms"] is None
    assert sing["task_runtime_ms"] is None
    assert sing["callback_wait_ms"] == 12_000
    assert sing["delivery_started_at"] == 1_013.0
    assert sing["delivery_finished_at"] == 1_014.0
    assert sing["delivery_ms"] == 1_000
    assert sing["duration_ms"] == 15_000
    assert [stage["event"] for stage in sing["stages"]] == [
        "submitted",
        "callback_received",
        "delivery_started",
        "succeeded",
    ]
    assert sing["details"]["file_size"] == 1234
    assert "secret" not in str(result)

    assert ledger.list_media_tasks(capability="tts", now=1_025.0)["total"] == 1
    assert ledger.list_media_tasks(bot_id=1, group_id=0, now=1_025.0)["total"] == 2
    assert ledger.list_media_tasks(state="failed", now=1_025.0)["items"][0]["request_id"] == "tts-1"
    assert ledger.list_media_tasks(state="active", now=1_025.0)["items"][0]["request_id"] == "draw-1"
    assert ledger.list_media_tasks(capability="draw", offset=1, limit=5, now=1_025.0)["count"] == 0
    assert ledger.get_media_task("sing-1", group_id=0, now=1_025.0) is None

    from pallas.core.foundation.logging import task_errors
    from packages.pb_webui import console_metrics_runtime as metrics

    archived = task_errors.read_task_errors(limit=10)
    assert len(archived) == 1
    assert archived[0]["plugin"] == "task/media"
    assert "tts-1" in archived[0]["message"] and "task_failed" in archived[0]["message"]
    ledger.list_media_tasks(now=1_026.0)
    assert len(task_errors.read_task_errors(limit=10)) == 1

    monkeypatch.setattr(metrics, "pb_webui_data_dir", lambda **_: tmp_path)
    monkeypatch.setattr(metrics, "_LOG_ERROR_BUFFER", [])
    metrics._invalidate_log_error_public_cache()
    metrics._append_console_log_error({
        "at": int(time.time()),
        "plugin": "pb_test",
        "exc_type": "RuntimeError",
        "message": "persisted boom",
        "traceback": "RuntimeError: persisted boom",
    })
    monkeypatch.setattr(metrics, "_LOG_ERROR_BUFFER", [])
    metrics._invalidate_log_error_public_cache()
    rows = metrics._log_error_log_public(limit=20)
    assert any("persisted boom" in row["message"] for row in rows)
    assert any(row["plugin"] == "task/media" and "tts-1" in row["message"] for row in rows)

    from pallas.core.foundation.db.lifecycle_adapters import (
        MongoLifecycleAdapter,
        PostgresLifecycleAdapter,
        SqliteLifecycleAdapter,
    )
    from pallas.core.foundation.db.lifecycle_models import LifecyclePolicy
    from pallas.core.foundation.db.lifecycle_registry import DATASETS
    from pallas.core.foundation.logging import log_error_archives

    assert "log_error_archives" in DATASETS
    log_error_archives.append_log_archive_entry(
        "log_errors",
        {"at": -1_000_000_000, "plugin": "pb_old", "exc_type": "RuntimeError", "message": "old error", "traceback": ""},
    )
    stats = {name: (count, size) for name, count, size in log_error_archives.log_archive_object_stats()}
    assert stats["log_errors"][0] == 2 and stats["task_errors"][0] == 1
    policy = LifecyclePolicy(True, 7, None)
    adapters = (
        PostgresLifecycleAdapter(session_factory=lambda: None),
        SqliteLifecycleAdapter(session_factory=lambda: None),
        MongoLifecycleAdapter(database=object()),
    )
    for adapter in adapters:
        count, size = asyncio.run(adapter.preview_dataset("log_error_archives", policy))
        assert count == 1 and size > 0
    removed, freed = log_error_archives.prune_log_error_archive_cleanup(retention_days=7, max_bytes=None)
    assert removed == 1 and freed > 0
    remaining = log_error_archives.read_log_archive_entries("log_errors", limit=10)
    assert any("persisted boom" in row.get("message", "") for row in remaining)
    assert all(row.get("message") != "old error" for row in remaining)

    metrics._cleanup_log_error_archives_sync()
    assert not (tmp_path / "task_errors.jsonl").exists()
    assert not (tmp_path / "log_errors.jsonl").exists()
    assert task_errors.read_task_errors(limit=10) == []


def test_ledger_marks_stale_active_tasks_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PALLAS_MEDIA_TASK_TIMEOUT_SEC", "60")
    clock = {"now": 1_000.0}
    monkeypatch.setattr(ledger.time, "time", lambda: clock["now"])
    ledger.record_media_task_submitted("stale", make_task("stale", "tts"))

    clock["now"] = 1_061.0
    result = ledger.list_media_tasks(now=clock["now"])
    assert result["items"][0]["state"] == "timeout"
    assert result["items"][0]["failure_class"] == "timeout"
    assert [stage["event"] for stage in result["items"][0]["stages"]] == ["submitted", "timeout"]


def test_ledger_records_progress_stages_and_ignores_terminal_updates(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = {"now": 1_000.0}
    monkeypatch.setattr(ledger.time, "time", lambda: clock["now"])
    ledger.record_media_task_submitted("progress-1", make_task("progress-1", "sing", start_time=1_000.0))

    clock["now"] = 1_002.0
    assert ledger.record_media_task_progress("progress-1", stage="queued", status="completed", detail="accepted")
    clock["now"] = 1_003.0
    assert ledger.record_media_task_progress("progress-1", stage="separate", status="started")
    clock["now"] = 1_004.0
    assert ledger.record_media_task_progress("progress-1", stage="separate", status="completed")
    assert not ledger.record_media_task_progress("progress-1", stage="separate", status="invalid")
    assert not ledger.record_media_task_progress("missing", stage="separate", status="started")

    item = ledger.get_media_task("progress-1", now=1_005.0)
    assert item is not None
    assert [stage["event"] for stage in item["stages"]] == ["submitted", "stage", "stage", "stage"]
    progress_stages = item["stages"][1:]
    assert [(stage["detail"], stage["status"]) for stage in progress_stages] == [
        ("queued", "completed"),
        ("separate", "started"),
        ("separate", "completed"),
    ]

    ledger.record_media_task_outcome("progress-1", succeeded=True, task_status=make_task("progress-1", "sing"))
    assert not ledger.record_media_task_progress("progress-1", stage="mix", status="started")
    final = ledger.get_media_task("progress-1", now=1_006.0)
    assert final is not None
    assert final["state"] == "succeeded"
    assert [stage["event"] for stage in final["stages"]][-1] == "succeeded"


def test_media_task_progress_guard_uses_ai_bearer(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.core.platform.ai_callback import boundary_guard

    rule = boundary_guard.match_rule("/pallas/api/internal/media-tasks/req-1/progress")
    assert rule is not None
    auth, max_bytes = rule
    monkeypatch.setattr(boundary_guard.ai_bearer, "resolve_ai_bearer_token", lambda: "tok")
    monkeypatch.setattr(boundary_guard.ai_bearer, "verify_ai_bearer", lambda value: value == "Bearer tok")
    assert auth({"authorization": "Bearer tok"}) == (True, 0)
    assert auth({"authorization": "Bearer other"}) == (False, 401)
    assert max_bytes() > 0


def test_ledger_callback_after_timeout_can_complete(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PALLAS_MEDIA_TASK_TIMEOUT_SEC", "60")
    clock = {"now": 1_000.0}
    monkeypatch.setattr(ledger.time, "time", lambda: clock["now"])
    ledger.record_media_task_submitted("late", make_task("late", "sing"))
    clock["now"] = 1_100.0
    assert ledger.get_media_task("late", now=clock["now"])["state"] == "timeout"

    clock["now"] = 1_101.0
    ledger.record_media_task_callback_received("late", make_task("late", "sing"))
    ledger.record_media_task_outcome("late", succeeded=True, task_status=make_task("late", "sing"))
    item = ledger.get_media_task("late", now=1_102.0)
    assert item["state"] == "succeeded"
    assert [stage["event"] for stage in item["stages"]] == ["submitted", "timeout", "callback_received", "succeeded"]


@pytest.mark.asyncio
async def test_task_manager_hooks_record_media_only_and_handle_cancel_and_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "pallas.core.platform.shard.coord.ai_task_registry.ai_task_ttl_sec",
        lambda: 10.0,
    )
    await TaskManager.add_task("m-cancel", {**make_task("m-cancel", "sing"), "start_time": time.time()})
    await TaskManager.add_task("l-chat", {**make_task("l-chat", "llm_chat"), "start_time": time.time()})
    assert [item["request_id"] for item in ledger.list_media_tasks()["items"]] == ["m-cancel"]

    await TaskManager.remove_task("m-cancel")
    cancelled = ledger.get_media_task("m-cancel")
    assert cancelled is not None
    assert cancelled["state"] == "cancelled"
    assert [stage["event"] for stage in cancelled["stages"]] == ["submitted", "cancelled"]

    await TaskManager.add_task("m-timeout", {**make_task("m-timeout", "tts"), "start_time": time.time() - 20})
    await TaskManager.refresh()
    timed_out = ledger.get_media_task("m-timeout")
    assert timed_out is not None
    assert timed_out["state"] == "timeout"


@pytest.mark.asyncio
async def test_runner_records_callback_outcomes_for_media_tasks(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm.delivery import DeliveryOutcome

    bot = SimpleNamespace(self_id="1")
    monkeypatch.setattr(ai_callback_runner, "get_bot", lambda _bot_id: bot)
    monkeypatch.setattr(ai_callback_runner, "send_group_message", AsyncMock(return_value=True))
    monkeypatch.setattr(ai_callback_runner, "send_group_voice", AsyncMock(return_value=True))
    monkeypatch.setattr(ai_callback_runner, "track_llm_callback", lambda *_args: None)
    monkeypatch.setattr(ai_callback_runner, "invoke_media_task_success", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(ai_callback_runner, "invoke_media_task_failure", lambda *_args: True)
    monkeypatch.setattr(ai_callback_runner, "emit_turn_delivery_telemetry", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        ai_callback_runner,
        "deliver_llm_callback_success",
        AsyncMock(
            return_value=DeliveryOutcome(
                status="silent",
                reply_text="",
                text_delivered=False,
                delivered=False,
                sent_bubble_count=0,
                total_bubble_count=0,
            )
        ),
    )

    await TaskManager.add_task(
        "sing-ok",
        make_task(
            "sing-ok",
            "sing",
            start_time=time.time(),
            song_id="12345",
            song_name="  晴天  ",
            song_artist="  周杰伦  ",
            speaker="牛妹",
        ),
    )
    registered = ledger.get_media_task("sing-ok")
    assert registered["details"] == {
        "song_id": "12345",
        "song_name": "晴天",
        "song_artist": "周杰伦",
        "speaker": "牛妹",
    }
    upload = UploadFile(filename="sing.mp3", file=BytesIO(b"ID3" + b"x" * 64))
    assert await ai_callback_runner.run_ai_callback(
        "sing-ok", status="success", file=upload, execution_summary={"failure_detail": "chunk_out_of_range"}
    ) == {"message": "ok"}
    ok = ledger.get_media_task("sing-ok")
    assert ok is not None
    assert ok["state"] == "succeeded"
    assert "failure_detail" not in ok["details"]
    assert ok["details"]["file_size"] == 67
    assert ok["details"]["song_name"] == "晴天"
    assert ok["details"]["song_artist"] == "周杰伦"
    assert ok["details"]["speaker"] == "牛妹"
    assert [stage["event"] for stage in ok["stages"]] == ["submitted", "callback_received", "succeeded"]

    await TaskManager.add_task("tts-fail", {**make_task("tts-fail", "tts"), "start_time": time.time()})
    assert await ai_callback_runner.run_ai_callback("tts-fail", status="failed") == {"message": "ok"}
    failed = ledger.get_media_task("tts-fail")
    assert failed is not None
    assert failed["state"] == "failed"
    assert failed["failure_class"] == "task_failed"
    assert [stage["event"] for stage in failed["stages"]] == ["submitted", "callback_received", "failed"]

    await TaskManager.add_task(
        "request-fail",
        make_task(
            "request-fail", "request", start_time=time.time(), song_id=9876, song_name="合唱", song_artist="甲 / 乙"
        ),
    )
    assert await ai_callback_runner.run_ai_callback("request-fail", status="failed") == {"message": "ok"}
    request_failed = ledger.get_media_task("request-fail")
    assert request_failed["state"] == "failed"
    assert request_failed["details"]["song_name"] == "合唱"
    assert request_failed["details"]["song_artist"] == "甲 / 乙"

    await TaskManager.add_task("draw-fail", {**make_task("draw-fail", "draw"), "start_time": time.time()})
    monkeypatch.setattr(ai_callback_runner, "send_group_image", AsyncMock(return_value=False))
    upload = UploadFile(filename="draw.png", file=BytesIO(b"\x89PNG"))
    assert await ai_callback_runner.run_ai_callback("draw-fail", status="success", file=upload) == {"message": "failed"}
    delivery_failed = ledger.get_media_task("draw-fail")
    assert delivery_failed is not None
    assert delivery_failed["state"] == "failed"
    assert delivery_failed["failure_class"] == "delivery_failed"


def test_media_tasks_api_lists_detail_and_reports_unavailable_store() -> None:
    app = FastAPI()
    router = APIRouter()
    register_media_tasks_router(router, x="/pallas/api", plugin_config=object())
    app.include_router(router)
    client = TestClient(app)

    ledger.record_media_task_submitted("api-1", make_task("api-1", "sing", group_id=2, start_time=time.time()))
    ledger.record_media_task_submitted("api-2", make_task("api-2", "tts", group_id=0, start_time=time.time()))
    listed = client.get(
        "/pallas/api/llm/media-tasks",
        params={"bot_id": 1, "group_id": 2, "state": "active"},
    )
    assert listed.status_code == 200
    data = listed.json()["data"]
    assert data["total"] == 1
    assert data["items"][0]["request_id"] == "api-1"
    assert data["scope"] == {"bot_id": 1, "group_id": 2}
    assert data["counts"]["active"] == 1

    detail = client.get("/pallas/api/llm/media-tasks/api-1", params={"bot_id": 1, "group_id": 2})
    assert detail.status_code == 200
    assert detail.json()["data"]["capability"] == "sing"
    assert client.get("/pallas/api/llm/media-tasks/api-1", params={"group_id": 0}).status_code == 404
    assert client.get("/pallas/api/llm/media-tasks", params={"state": "invalid"}).status_code == 422

    (ledger.media_task_store_path()).write_text("[broken", encoding="utf-8")
    assert client.get("/pallas/api/llm/media-tasks").status_code == 503
    assert client.get("/pallas/api/llm/media-tasks/api-1").status_code == 503


def test_media_task_query_search_time_and_progress_boundaries(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = {"now": 1_000.0}
    monkeypatch.setattr(ledger.time, "time", lambda: clock["now"])
    monkeypatch.setenv("PALLAS_MEDIA_TASK_TIMEOUT_SEC", "60")
    ledger.record_media_task_submitted(
        "sing-a", make_task("sing-a", song_name="Test Song", speaker={"token": "secret"})
    )
    ledger.record_media_task_submitted("sing-b", make_task("sing-b", bot_id="9", song_name="Test Song"))
    clock["now"] = 1_005.0
    assert not ledger.record_media_task_progress("sing-a", stage="arbitrary_secret", status="started")
    assert ledger.record_media_task_progress("sing-a", stage="download", status="started")
    clock["now"] = 1_006.0
    assert ledger.record_media_task_progress("sing-a", stage="download", status="started")
    clock["now"] = 1_015.0
    ledger.record_media_task_callback_received("sing-a", make_task("sing-a"))
    assert not ledger.record_media_task_progress("sing-a", stage="mix", status="started")
    ledger.record_media_task_cancelled("sing-a")
    clock["now"] = 1_018.0
    ledger.record_media_task_outcome("sing-a", succeeded=True, task_status=make_task("sing-a"))
    result = ledger.list_media_tasks(bot_id=1, q="test song", submitted_from=999, submitted_to=1001, now=1018)
    assert result["total"] == 1
    item = result["items"][0]
    assert item["state"] == "succeeded"
    assert item["queue_wait_ms"] is None
    assert item["task_runtime_ms"] is None
    assert item["callback_wait_ms"] == 15_000
    assert item["delivery_ms"] is None  # historical callback→finish cannot prove media send
    assert "secret" not in str(item)
    assert ledger.list_media_tasks(bot_id=1, q="test song", submitted_from=1001, now=1018)["total"] == 0
    clock["now"] = 1_100.0
    assert ledger.get_media_task("sing-b")["state"] == "timeout"
    assert not ledger.record_media_task_progress("sing-b", stage="mix", status="started")


def test_ignored_progress_does_not_write_and_hard_timeout_cannot_recover(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = {"now": 1_000.0}
    monkeypatch.setattr(ledger.time, "time", lambda: clock["now"])
    monkeypatch.setenv("PALLAS_MEDIA_TASK_TIMEOUT_SEC", "60")
    ledger.record_media_task_submitted("hard", make_task("hard"))
    writes = []
    original_save = ledger._save_records

    def capture(path, rows):
        writes.append(len(rows))
        original_save(path, rows)

    monkeypatch.setattr(ledger, "_save_records", capture)
    assert not ledger.record_media_task_progress("missing", stage="download", status="started")
    assert ledger.record_media_task_progress("hard", stage="download", status="started")
    clock["now"] = 1_001.0
    assert ledger.record_media_task_progress("hard", stage="download", status="started")
    assert len(writes) == 1
    clock["now"] = 1_100.0
    ledger.record_media_task_timed_out(["hard"])
    assert not ledger.record_media_task_progress("hard", stage="svc", status="started")
    ledger.record_media_task_callback_received("hard", make_task("hard"))
    ledger.record_media_task_outcome("hard", succeeded=True, task_status=make_task("hard"))
    assert ledger.get_media_task("hard")["state"] == "timeout"
    assert ledger.get_media_task("hard")["callback_binding_expired"] is True
    assert len(writes) == 2


def test_event_identity_preserves_order_and_hard_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.core.platform.shard.coord import ai_task_registry

    now = [1_000.0]
    monkeypatch.setattr(ledger.time, "time", lambda: now[0])
    monkeypatch.setattr(ai_task_registry, "ai_task_ttl_sec", lambda: 30)
    ledger.record_media_task_submitted("req", make_task("req"))
    assert ledger.record_media_task_progress("req", stage="download", status="started", event_id="1:1")
    now[0] += 1
    assert ledger.record_media_task_progress("req", stage="queued", event_id="1:2")
    assert ledger.record_media_task_progress("req", stage="download", status="started", event_id="1:1")
    row = ledger.get_media_task("req")
    assert row["state"] == "running"
    assert [event["event_id"] for event in row["stages"] if "event_id" in event] == ["1:1", "1:2"]
    now[0] += 30
    assert not ledger.record_media_task_progress("req", stage="mix", event_id="1:3")
    ledger.record_media_task_callback_received("req", make_task("req"))
    assert ledger.get_media_task("req")["state"] == "timeout"


def test_consecutive_progress_duplicate_with_new_event_id_does_not_extend_activity(monkeypatch):
    now = [1_000.0]
    monkeypatch.setattr(ledger.time, "time", lambda: now[0])
    monkeypatch.setenv("PALLAS_MEDIA_TASK_TIMEOUT_SEC", "60")
    ledger.record_media_task_submitted("dup", make_task("dup"))
    assert ledger.record_media_task_progress("dup", stage="download", status="started", event_id="1:1", attempt=1)
    writes = []
    original = ledger._save_records

    def capture(path, rows):
        writes.append(len(rows))
        original(path, rows)

    monkeypatch.setattr(ledger, "_save_records", capture)
    now[0] += 10
    assert ledger.record_media_task_progress("dup", stage="download", status="started", event_id="1:2", attempt=1)
    assert ledger.get_media_task("dup")["updated_at"] == 1_000.0
    assert writes == []
    now[0] += 10
    assert ledger.record_media_task_progress("dup", stage="download", status="started", event_id="2:1", attempt=2)
    assert ledger.get_media_task("dup")["updated_at"] == 1_020.0
    assert len(writes) == 1
    now[0] += 1
    assert ledger.record_media_task_progress("dup", stage="download", status="started", event_id="2:2", attempt=2)
    assert ledger.get_media_task("dup")["updated_at"] == 1_020.0
    assert len(writes) == 1
    now[0] += 60
    assert not ledger.record_media_task_progress("dup", stage="download", status="started", event_id="2:3", attempt=2)
    row = ledger.get_media_task("dup")
    assert row["state"] == "timeout"
    assert [event["event_id"] for event in row["stages"] if "event_id" in event] == ["1:1", "2:1"]


async def test_explicit_submit_failure_is_counted_as_failure() -> None:
    assert await TaskManager.add_task("reject", make_task("reject", start_time=time.time())) == "ok"
    await TaskManager.remove_task("reject", failure_class="auth_failed")
    rows = ledger.list_media_tasks(state="failed")["items"]
    assert [row["failure_class"] for row in rows] == ["auth_failed"]
    assert await TaskManager.claim_task("reject") is None


async def test_reconciliation_never_consumes_authoritative_callback() -> None:
    task = make_task("remote", start_time=time.time())
    await TaskManager.add_task("remote", task)
    ledger.record_remote_media_failure("remote", "tts", "failed", "download_failed")
    assert ledger.get_media_task("remote")["state"] == "submitted"
    ledger.record_remote_media_failure("remote", "sing", "failed", "download_failed")
    assert ledger.get_media_task("remote")["failure_class"] == "download_failed"
    claimed = await TaskManager.claim_task("remote")
    assert claimed is not None
    ledger.record_media_task_callback_received("remote", claimed)
    ledger.record_media_task_outcome("remote", succeeded=True, task_status=claimed)
    assert ledger.get_media_task("remote")["state"] == "succeeded"
    assert await TaskManager.claim_task("remote") is None


async def test_late_failure_corrects_only_its_own_archive_entry(monkeypatch):
    from pallas.core.foundation.logging import task_errors

    monkeypatch.setattr(ai_callback_runner, "get_bot", lambda _: None)
    monkeypatch.setattr(ai_callback_runner, "invoke_media_task_failure", lambda *_: True)
    for task_id in ("late", "late-other"):
        await TaskManager.add_task(task_id, make_task(task_id, start_time=time.time(), group_id=0, chunk_index=1))
        ledger.record_remote_media_failure(task_id, "sing", "failed", "task_failed")
    assert await ai_callback_runner.run_ai_callback(
        "late",
        status="failed",
        execution_summary={"failure_class": "slice_failed", "failure_detail": "chunk_out_of_range"},
    ) == {"message": "ok"}
    assert ledger.get_media_task("late")["details"]["failure_detail"] == "chunk_out_of_range"
    rows = task_errors.read_task_errors()
    assert len(rows) == 2
    assert any("late-other" in row["message"] and "task_failed" in row["message"] for row in rows)
    corrected = next(row for row in rows if "[任务 late]" in row["message"])
    assert "slice_failed" in corrected["message"] and "切片" in corrected["message"]
    assert "chunk_out_of_range" in corrected["traceback"]


def test_failed_progress_can_supply_missing_detail_without_reusing_old_attempts():
    from pallas.core.foundation.logging import task_errors

    for task_id in ("slice", "retried"):
        ledger.record_media_task_submitted(task_id, make_task(task_id, start_time=time.time(), chunk_index=1))
        failed = dict(stage="slice", status="failed", attempt=1)
        assert ledger.record_media_task_progress(task_id, **failed, event_id="1:1")
        assert ledger.record_media_task_progress(task_id, **failed, event_id="1:2", failure_detail="chunk_out_of_range")
        assert ledger.record_media_task_progress(task_id, **failed, event_id="1:2", failure_detail="no_slices")
        assert ledger.record_media_task_progress(task_id, **failed, event_id="1:3")
        assert ledger.get_media_task(task_id)["stages"][-1]["failure_detail"] == "chunk_out_of_range"
        if task_id == "retried":
            assert ledger.record_media_task_progress(task_id, stage="slice", status="started", attempt=2)
        ledger.record_media_task_outcome(task_id, succeeded=False, failure_class="task_failed")
    first, retry = task_errors.read_task_errors()
    assert "slice_failed" in first["message"] and "切片" in first["message"]
    assert "chunk_out_of_range" in first["traceback"] and "no_slices" not in first["traceback"]
    assert "task_failed" in retry["message"] and "切片" not in retry["message"]
    assert "failure_detail" not in ledger.get_media_task("retried")["details"]


def test_only_known_media_diagnostics_reach_storage_and_archives():
    from pallas.core.foundation.logging import task_errors

    ledger.record_media_task_submitted("unsafe", make_task("unsafe", "tts", start_time=time.time()))
    private = "private-user-text https://user:private-pass@host/path?q=private-query"
    assert ledger.record_media_task_progress(
        "unsafe", stage="synthesize", status="failed", failure_class="synthesis_failed", failure_detail=private
    )
    ledger.record_media_task_outcome(
        "unsafe", succeeded=False, failure_class="synthesis_failed", result={"failure_detail": f"RuntimeError: {private}"}
    )
    task = ledger.get_media_task("unsafe")
    assert "failure_detail" not in task["stages"][1]
    assert task["details"]["failure_detail"] == "RuntimeError"
    assert "RuntimeError" in task_errors.read_task_errors()[0]["message"]
    assert "private-" not in ledger.media_task_store_path().read_text()
    assert "private-" not in task_errors.task_error_archive_path().read_text()
    path = ledger.media_task_store_path()
    legacy = json.loads(path.read_text())
    legacy[0]["details"]["failure_detail"] = private
    legacy[0]["stages"][1]["failure_detail"] = f"FileNotFoundError: {private}"
    path.write_text(json.dumps(legacy))
    restored = ledger.get_media_task("unsafe")
    assert restored["stages"][1]["failure_detail"] == "FileNotFoundError"
    assert "private-" not in str(restored)


def test_claimed_delivery_abandoned_closes_after_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = {"now": 1_000.0}
    monkeypatch.setattr(ledger.time, "time", lambda: clock["now"])
    ledger.record_media_task_submitted("abandoned", make_task("abandoned"))
    ledger.record_media_task_callback_received("abandoned", make_task("abandoned"))
    clock["now"] += 24 * 3600
    result = ledger.list_media_tasks()
    row = result["items"][0]
    assert row["state"] == "interrupted"
    assert row["failure_class"] == "delivery_unknown"
    assert row["delivery_ms"] is None
    assert result["counts"]["active"] == 0


def test_same_processing_instance_corrects_only_observational_delivery_interruption(monkeypatch):
    now = [2_000.0]
    monkeypatch.setattr(ledger.time, "time", lambda: now[0])
    monkeypatch.setattr(ledger, "media_task_delivery_timeout_sec", lambda: 300)
    task = make_task("slow", start_time=1_000.0)
    ledger.record_media_task_submitted("slow", task)
    ledger.record_media_task_callback_received("slow", task, processing_id="claim-a")
    ledger.record_media_task_delivery_started("slow", processing_id="claim-a", at=2_001.0)
    now[0] = 2_300.0
    assert ledger.expire_stale_media_tasks() == 1
    row = ledger.get_media_task("slow")
    assert row["state"] == "interrupted"
    assert row["finished_at"] == 2_300
    assert ledger.expire_stale_media_tasks(now=2_400) == 0
    assert ledger.get_media_task("slow", now=2_400) == row
    ledger.record_media_task_outcome("slow", succeeded=True, task_status=task, processing_id="wrong")
    assert ledger.get_media_task("slow") == row
    now[0] = 2_301.0
    ledger.record_media_task_outcome(
        "slow",
        succeeded=True,
        task_status=task,
        processing_id="claim-a",
        delivery_finished_at=2_301.0,
    )
    row = ledger.get_media_task("slow")
    assert row["state"] == "succeeded"
    assert row["delivery_ms"] == 300_000
    assert [event["event"] for event in row["stages"]][-2:] == ["interrupted", "succeeded"]
    ledger.record_media_task_outcome(
        "slow",
        succeeded=False,
        task_status=task,
        processing_id="claim-a",
        failure_class="delivery_unknown",
    )
    assert ledger.get_media_task("slow") == row
    assert "processing_id" not in row


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected", "failure", "send_count", "known_ms"),
    [
        ("generation_failed", "failed", "synthesis_failed", 0, False),
        ("read_failed", "failed", "delivery_failed", 0, False),
        ("no_bot", "failed", "delivery_failed", 0, False),
        ("explicit_failure", "failed", "delivery_failed", 1, True),
        ("network_unknown", "interrupted", "delivery_unknown", 1, False),
        ("unexpected_unknown", "interrupted", "delivery_unknown", 1, False),
        ("cancelled", "interrupted", "delivery_unknown", 1, False),
        ("success_hook_raises", "succeeded", None, 1, True),
        ("success", "succeeded", None, 1, True),
    ],
)
async def test_real_callback_media_delivery_outcomes(monkeypatch, mode, expected, failure, send_count, known_ms):
    from fastapi import HTTPException
    from nonebot.adapters.onebot.v11 import ActionFailed, NetworkError
    from pallas.product.llm.delivery import DeliveryOutcome

    clock = [2_000.0]
    monkeypatch.setattr(ledger.time, "time", lambda: clock[0])
    monkeypatch.setattr(ai_callback_runner, "track_llm_callback", lambda *_args: None)
    monkeypatch.setattr(ai_callback_runner, "invoke_media_task_failure", lambda *_args: None)
    monkeypatch.setattr(ai_callback_runner, "send_group_message", AsyncMock(return_value=True))
    monkeypatch.setattr(ai_callback_runner, "emit_turn_delivery_telemetry", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        ai_callback_runner,
        "deliver_llm_callback_success",
        AsyncMock(
            return_value=DeliveryOutcome(
                status="sent",
                reply_text="fallback",
                text_delivered=True,
                delivered=True,
                sent_bubble_count=1,
                total_bubble_count=1,
            )
        ),
    )

    class ControlledBot:
        self_id = "1"
        calls = 0

        async def call_api(self, api, **kwargs):
            assert api == "send_group_msg"
            assert kwargs["group_id"] == 2
            self.calls += 1
            assert ledger.get_media_task("outcome")["delivery_started_at"] == clock[0]
            clock[0] += 0.5
            if mode == "explicit_failure":
                raise ActionFailed(retcode=100, message="private details")
            if mode == "network_unknown":
                raise NetworkError("private network error")
            if mode == "unexpected_unknown":
                raise RuntimeError("private unexpected error")
            if mode == "cancelled":
                raise asyncio.CancelledError
            return {"message_id": 1}

    bot = ControlledBot()
    monkeypatch.setattr(ai_callback_runner, "get_bot", lambda _: None if mode == "no_bot" else bot)

    def hook(*_args, **_kwargs):
        if mode == "success_hook_raises":
            raise RuntimeError("private hook error")

    monkeypatch.setattr(ai_callback_runner, "invoke_media_task_success", hook)
    await TaskManager.add_task("outcome", make_task("outcome", "tts", start_time=clock[0]))
    clock[0] += 1
    upload = UploadFile(filename="voice.mp3", file=BytesIO(b"ID3"))

    async def read():
        clock[0] += 2
        if mode == "read_failed":
            raise OSError("private file")
        return b"ID3"

    monkeypatch.setattr(upload, "read", read)
    options = {
        "status": "success",
        "file": upload,
        "execution_summary": {"queue_wait_ms": "0", "task_runtime_ms": "75"},
    }
    if mode == "generation_failed":
        options = {"status": "failed", "execution_summary": {"failure_class": "synthesis_failed"}}
    raises = {
        "read_failed": OSError,
        "unexpected_unknown": RuntimeError,
        "cancelled": asyncio.CancelledError,
        "success_hook_raises": RuntimeError,
    }.get(mode)
    if raises:
        with pytest.raises(raises):
            await ai_callback_runner.run_ai_callback("outcome", **options)
    else:
        await ai_callback_runner.run_ai_callback("outcome", **options)
    row = ledger.get_media_task("outcome")
    assert row["state"] == expected
    assert row["failure_class"] == failure
    diagnostic = {
        "read_failed": "media_read_failed",
        "no_bot": "bot_unavailable",
        "explicit_failure": "ActionFailed",
        "network_unknown": "NetworkError",
        "cancelled": "CancelledError",
    }.get(mode)
    if diagnostic:
        from pallas.core.foundation.logging.task_errors import read_task_errors

        assert row["details"]["failure_detail"] == diagnostic
        assert diagnostic in read_task_errors()[0]["message"]
    assert row["callback_wait_ms"] == 1_000
    assert row["delivery_ms"] == (500 if known_ms else None)
    if mode != "generation_failed":
        assert row["queue_wait_ms"] == 0 and row["task_runtime_ms"] == 75
    assert "private" not in str(row)
    assert bot.calls == send_count
    assert ledger.list_media_tasks()["counts"]["active"] == 0
    with pytest.raises(HTTPException) as exc:
        await ai_callback_runner.run_ai_callback("outcome", **options)
    assert exc.value.status_code == 404
    assert bot.calls == send_count


@pytest.mark.asyncio
async def test_remote_timeout_can_be_observed_without_revoking_claim(monkeypatch):
    from pallas.core.platform.ai_callback.media_origin import media_submit_origin

    origin = media_submit_origin("http://localhost:9099")
    await TaskManager.add_task(
        "remote-timeout",
        make_task(
            "remote-timeout",
            start_time=time.time(),
            media_submit_origin=origin,
        ),
    )
    ledger.record_remote_media_failure("remote-timeout", "sing", "timeout", "timeout", origin="0" * 64)
    assert ledger.get_media_task("remote-timeout")["state"] == "submitted"
    ledger.record_remote_media_failure("remote-timeout", "sing", "timeout", "timeout", origin=origin)
    row = ledger.get_media_task("remote-timeout")
    assert row["state"] == "timeout"
    assert row["failure_class"] == "timeout"
    assert row["callback_binding_expired"] is False
    assert "media_submit_origin" not in row
    claim = await TaskManager.claim_task("remote-timeout")
    assert claim is not None
    ledger.record_media_task_callback_received("remote-timeout", claim, processing_id="actual")
    ledger.record_media_task_outcome("remote-timeout", succeeded=True, task_status=claim, processing_id="actual")
    assert ledger.get_media_task("remote-timeout")["state"] == "succeeded"
    assert await TaskManager.claim_task("remote-timeout") is None


@pytest.mark.asyncio
async def test_reconciliation_round_robin_keeps_old_tasks_and_progress(monkeypatch):
    from pallas.core.platform.ai_callback import media_reconcile
    from pallas.core.platform.ai_callback.media_origin import media_submit_origin

    clock = [1_000.0]
    monkeypatch.setattr(ledger.time, "time", lambda: clock[0])
    monkeypatch.setenv("PALLAS_MEDIA_TASK_RECONCILE", "true")
    origin = media_submit_origin("http://local.invalid:9099")
    monkeypatch.setattr(
        media_reconcile,
        "_configured_connection",
        lambda _local: ("http://local.invalid:9099", {"Authorization": "Bearer fixture"}),
    )
    first_round = {}
    first_updated = {}
    current_round = [0]

    async def controlled_fetch(_client, _base, request_id, _headers):
        first_round.setdefault(request_id, current_round[0])
        if int(request_id.rsplit("-", 1)[-1]) % 3 == 0:
            await asyncio.sleep(0.001)
            raise ValueError("disconnected")
        return None

    monkeypatch.setattr(media_reconcile, "_fetch_execution", controlled_fetch)
    for i in range(40):
        request = f"old-{i}"
        ledger.record_media_task_submitted(
            request,
            make_task(
                request,
                start_time=clock[0],
                media_submit_origin=origin,
            ),
        )
        first_updated[request] = clock[0]
        clock[0] += 1
    for round_ in range(1, 5):
        current_round[0] = round_
        for i in range(4):
            request = f"new-{round_ * 10 + i}"
            ledger.record_media_task_submitted(
                request,
                make_task(
                    request,
                    start_time=clock[0],
                    media_submit_origin=origin,
                ),
            )
            clock[0] += 1
        await media_reconcile.reconcile_media_tasks_once()
        clock[0] += 60
    assert all(first_round[f"old-{i}"] <= 3 for i in range(40))
    assert ledger.list_media_tasks()["counts"]["active"] == 56
    for row in ledger.list_media_tasks(limit=100)["items"]:
        if row["request_id"] in first_updated:
            assert row["updated_at"] == first_updated[row["request_id"]]
            assert row["bot_id"] == 1 and row["group_id"] == 2


@pytest.mark.asyncio
async def test_reconciliation_budget_does_not_skip_tail_and_rejects_untrusted_response(monkeypatch):
    from pallas.core.platform.ai_callback import media_reconcile
    from pallas.core.platform.ai_callback.media_origin import media_submit_origin

    clock = [1_000.0]
    monkeypatch.setattr(ledger.time, "time", lambda: clock[0])
    monkeypatch.setenv("PALLAS_MEDIA_TASK_RECONCILE", "1")
    origin = media_submit_origin("http://local.invalid:9099")
    monkeypatch.setattr(
        media_reconcile,
        "_configured_connection",
        lambda _local: ("http://local.invalid:9099", {"Authorization": "Bearer fixture"}),
    )
    visited = []

    async def blocked(_client, _base, request_id, _headers):
        visited.append(request_id)
        await asyncio.sleep(1)

    monkeypatch.setattr(media_reconcile, "_fetch_execution", blocked)
    monkeypatch.setattr(media_reconcile, "_TOTAL_TIMEOUT_SEC", 0.02)
    for i in range(4):
        request = f"tail-{i}"
        ledger.record_media_task_submitted(
            request,
            make_task(request, start_time=clock[0], media_submit_origin=origin),
        )
        clock[0] += 1
    with pytest.raises(TimeoutError):
        await media_reconcile.reconcile_media_tasks_once()
    assert visited == ["tail-0"]

    async def untrusted(_client, _base, request_id, _headers):
        visited.append(request_id)
        if request_id == "tail-1":
            return {"data_source": "memory", "capability": "media.sing", "request_id": request_id, "state": "failed"}
        if request_id == "tail-2":
            return {"data_source": "redis", "capability": "media.tts", "request_id": request_id, "state": "failed"}
        if request_id == "tail-3":
            return {"data_source": "redis", "capability": "media.sing", "request_id": "wrong", "state": "failed"}
        return None

    monkeypatch.setattr(media_reconcile, "_fetch_execution", untrusted)
    monkeypatch.setattr(media_reconcile, "_TOTAL_TIMEOUT_SEC", 2)
    clock[0] += 60
    await media_reconcile.reconcile_media_tasks_once()
    assert visited == ["tail-0", "tail-1", "tail-2", "tail-3", "tail-0"]
    assert ledger.list_media_tasks()["counts"]["active"] == 4

    async def trusted(_client, _base, request_id, _headers):
        return {
            "data_source": "redis",
            "capability": "media.sing",
            "request_id": request_id,
            "state": "failed",
            "failure_class": "slice_failed",
            "stages": [{"stage": "slice", "status": "failed", "failure_detail": "no_slices"}],
        }

    monkeypatch.setattr(media_reconcile, "_fetch_execution", trusted)
    clock[0] += 60
    await media_reconcile.reconcile_media_tasks_once()
    assert ledger.get_media_task("tail-0")["details"]["failure_detail"] == "no_slices"


def test_origin_fingerprint_compatibility_and_legacy_timing():
    from pallas.core.platform.ai_callback.media_origin import media_submit_origin
    from pallas.core.platform.shard.coord.ai_task_registry import ai_task_protected_signature

    assert media_submit_origin("http://LOCALHOST/") == media_submit_origin("http://localhost:80")
    assert media_submit_origin("https://[::1]/api/") == media_submit_origin("https://[::1]:443/api")
    assert media_submit_origin("http://user:pass@localhost:80") is None
    assert media_submit_origin("http://localhost:0") is None
    assert media_submit_origin("http://localhost?") is None
    assert media_submit_origin("http://localhost#") is None
    assert ai_task_protected_signature({}) == ai_task_protected_signature({"media_submit_origin": None})
    assert ai_task_protected_signature({}) != ai_task_protected_signature({
        "media_submit_origin": media_submit_origin("http://localhost"),
    })
    item = ledger._public_record({
        "submitted_at": 1_000.0,
        "callback_received_at": 1_001.0,
        "finished_at": 1_002.0,
        "delivery_started_at": 1_001.5,
        "delivery_finished_at": 1_001.5,
    })
    assert item["delivery_ms"] == 0
    item = ledger._public_record({
        "submitted_at": 1_000.0,
        "callback_received_at": 1_001.0,
        "finished_at": 1_002.0,
        "delivery_started_at": 1_001.5,
        "delivery_finished_at": 1_001.0,
    })
    assert item["delivery_ms"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "failure"), [(403, "auth_failed"), (422, "submit_rejected"), (407, None), (499, None), (503, None)]
)
async def test_drunk_tts_direct_submission_preserves_ambiguous_binding(monkeypatch, status, failure):
    import httpx
    from pallas.product.llm import drunk_tts

    monkeypatch.setattr(drunk_tts, "llm_server_base_url", lambda _cfg=None: "http://local.invalid:9099")
    monkeypatch.setattr(drunk_tts, "_media_auth_headers", lambda: {"Authorization": "Bearer fixture"})
    calls = []

    def response(request):
        calls.append(request)
        return httpx.Response(status_code=status, json={"detail": {"code": "reservation_unavailable"}})

    original_client = httpx.AsyncClient

    def client(**kwargs):
        assert kwargs["follow_redirects"] is False and kwargs["trust_env"] is False
        return original_client(transport=httpx.MockTransport(response), **kwargs)

    monkeypatch.setattr(drunk_tts.httpx, "AsyncClient", client)
    assert not await drunk_tts.enqueue_ai_drunk_tts(
        bot_id="1",
        group_id=2,
        user_id=3,
        text="private fixture",
        cfg=SimpleNamespace(chat_timeout_sec=1),
    )
    assert len(calls) == 1
    row = ledger.list_media_tasks()["items"][0]
    assert row["failure_class"] == failure
    assert "private fixture" not in str(row)
    binding = await TaskManager.get_task(row["request_id"])
    assert (binding is None) == (failure is not None)


def test_near_deadline_gets_one_priority_slot_and_attempt_is_snapshot_guarded(monkeypatch):
    from pallas.core.platform.ai_callback.media_origin import media_submit_origin

    now = [1_000.0]
    monkeypatch.setattr(ledger.time, "time", lambda: now[0])
    monkeypatch.setenv("PALLAS_MEDIA_TASK_TIMEOUT_SEC", "300")
    origin = media_submit_origin("http://local.invalid:9099")
    ledger.record_media_task_submitted("old-lively", make_task("old-lively", media_submit_origin=origin))
    now[0] = 1_100.0
    ledger.record_media_task_submitted(
        "near-cutoff", make_task("near-cutoff", start_time=now[0], media_submit_origin=origin)
    )
    now[0] = 1_200.0
    ledger.record_media_task_progress("old-lively", stage="load_model", status="started")
    now[0] = 1_350.0
    candidates = ledger.reconciliation_candidates()
    assert [item["request_id"] for item in candidates] == ["near-cutoff", "old-lively"]
    assert ledger.note_reconciliation_attempt("near-cutoff", origin, expected_last_reconciled_at=None)
    assert not ledger.note_reconciliation_attempt("near-cutoff", origin, expected_last_reconciled_at=None)
    assert ledger.reconciliation_candidates()[0]["request_id"] == "old-lively"


def test_media_probe_nonce_expires_and_consumes_without_media_task(monkeypatch):
    from pallas.core.platform.ai_callback import media_probe, boundary_guard

    now = [100.0]
    monkeypatch.setattr(media_probe.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(media_probe, "_pending", {})
    nonce = media_probe.issue_media_probe()
    assert not media_probe.consume_media_probe("fake")
    assert media_probe.consume_media_probe(nonce)
    assert not media_probe.consume_media_probe(nonce)
    expired = media_probe.issue_media_probe()
    now[0] += 61
    assert not media_probe.consume_media_probe(expired)
    rule = boundary_guard.match_rule(f"/pallas/api/internal/media-probe/{nonce}")
    assert rule is not None
    assert not ledger.list_media_tasks()["items"]


def test_media_probe_http_auth_and_one_time_nonce(monkeypatch):
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from pallas.core.platform.ai_callback import http as callback_http, media_probe

    app = FastAPI()
    monkeypatch.setattr(callback_http, "_http_registered", False)
    monkeypatch.setattr(callback_http, "get_app", lambda: app)
    monkeypatch.setattr(
        callback_http, "get_driver", lambda: SimpleNamespace(on_startup=lambda f: f, on_shutdown=lambda f: f)
    )
    monkeypatch.setattr(callback_http.ai_bearer, "resolve_ai_bearer_token", lambda: "fixture")
    monkeypatch.setattr(callback_http.ai_bearer, "verify_ai_bearer", lambda value: value == "Bearer fixture")
    callback_http.register_ai_callback_http()
    nonce = media_probe.issue_media_probe()
    with TestClient(app) as client:
        url = f"/pallas/api/internal/media-probe/{nonce}"
        assert client.post(url).status_code == 401
        response = client.post(url, headers={"Authorization": "Bearer fixture"})
        assert response.json() == {"ok": True, "probe_id": nonce}
        assert client.post(url, headers={"Authorization": "Bearer fixture"}).status_code == 404
    assert media_probe.revoke_media_probe(nonce)
    assert not ledger.list_media_tasks()["items"]


def test_song_metadata_list_detail_search_and_callback_whitelist():
    app = FastAPI()
    router = APIRouter()
    register_media_tasks_router(router, x="/pallas/api", plugin_config=object())
    app.include_router(router)
    task = make_task(
        "registered-song-id",
        "request",
        start_time=time.time(),
        song_id=12345,
        song_name="  真的歌名  ",
        song_artist="  甲 / 乙  ",
    )
    ledger.record_media_task_submitted("registered-song-id", task)
    ledger.record_media_task_submitted(
        "legacy-song", make_task("legacy-song", "sing", start_time=time.time(), song_id=999)
    )
    ledger.record_media_task_submitted(
        "invalid-artist", make_task("invalid-artist", "sing", start_time=time.time(), song_artist={"secret": "never"})
    )
    ledger.record_media_task_submitted(
        "numeric-artist", make_task("numeric-artist", "sing", start_time=time.time(), song_artist=123)
    )
    ledger.record_media_task_submitted(
        "bounded-artist", make_task("bounded-artist", "sing", start_time=time.time(), song_artist="艺" * 200)
    )
    with TestClient(app) as client:
        base = "/pallas/api/llm/media-tasks"
        for q in ("的歌", "12345", "registered-song"):
            items = client.get(base, params={"q": q}).json()["data"]["items"]
            assert len(items) == 1
            assert items[0]["request_id"] == "registered-song-id"
            assert items[0]["details"]["song_name"] == "真的歌名"
            assert items[0]["details"]["song_artist"] == "甲 / 乙"
        detail = client.get(base + "/registered-song-id").json()["data"]
        assert detail["details"] == {"song_id": 12345, "song_name": "真的歌名", "song_artist": "甲 / 乙"}
        ledger.record_media_task_callback_received("registered-song-id", task)
        ledger.record_media_task_outcome(
            "registered-song-id",
            succeeded=True,
            task_status=task,
            result={"file_size": 20, "song_name": "伪造", "song_artist": "伪造"},
        )
        updated = client.get(base + "/registered-song-id").json()["data"]
        assert updated["state"] == "succeeded"
        assert updated["details"]["song_name"] == "真的歌名"
        assert updated["details"]["song_artist"] == "甲 / 乙"
        assert client.get(base, params={"q": "真的歌"}).json()["data"]["total"] == 1
        legacy = client.get(base + "/legacy-song").json()["data"]
        assert legacy["details"] == {"song_id": 999}
        for name in ("invalid-artist", "numeric-artist"):
            assert "song_artist" not in client.get(base + "/" + name).json()["data"]["details"]
        bounded = client.get(base + "/bounded-artist").json()["data"]["details"]["song_artist"]
        assert bounded == "艺" * 160


@pytest.mark.asyncio
async def test_local_draw_observation_api_and_collision(monkeypatch, isolate_media_task_ledger):
    from pallas.api.platform import begin_local_draw_observation, finish_local_draw_observation

    now = time.time()
    ident = dict(bot_id="1", group_id=2, user_id=3, start_time=now, timeout_sec=90)
    await begin_local_draw_observation("local-draw-1", **ident)
    await begin_local_draw_observation("local-draw-1", **ident)
    row = ledger.get_media_task("local-draw-1")
    assert row["capability"] == "draw"
    assert row["state"] == "submitted"
    assert [stage["event"] for stage in row["stages"]] == ["submitted"]
    assert row["details"] == {}
    assert "local_draw_deadline" not in row
    assert not TaskManager._tasks
    assert not ledger.record_media_task_progress("local-draw-1", stage="queued", status="completed")
    ledger.record_media_task_callback_received("local-draw-1", make_task("local-draw-1", "draw"))
    ledger.record_media_task_outcome("local-draw-1", succeeded=False, failure_class="task_failed")
    ledger.record_media_task_cancelled("local-draw-1")
    ledger.record_media_task_timed_out(["local-draw-1"])
    ledger.record_remote_media_failure("local-draw-1", "draw", "failed", "task_failed")
    await finish_local_draw_observation("local-draw-1", **dict(ident, group_id=99), succeeded=False)
    assert ledger.get_media_task("local-draw-1") == row
    await finish_local_draw_observation("local-draw-1", **ident, succeeded=True)
    await finish_local_draw_observation("local-draw-1", **ident, succeeded=False)
    row = ledger.get_media_task("local-draw-1")
    assert row["state"] == "succeeded"
    assert row["callback_received_at"] is None
    assert row["duration_ms"] >= 0
    assert row["callback_wait_ms"] is None and row["delivery_ms"] is None
    assert [stage["event"] for stage in row["stages"]] == ["submitted", "succeeded"]
    assert ledger.list_media_tasks(bot_id=1, group_id=2, capability="draw")["total"] == 1
    assert ledger.list_media_tasks(bot_id=1, group_id=99, capability="draw")["total"] == 0
    app = FastAPI()
    router = APIRouter()
    register_media_tasks_router(router, x="/pallas/api", plugin_config=object())
    app.include_router(router)
    with TestClient(app) as client:
        base = "/pallas/api/llm/media-tasks"
        rows = client.get(base, params={"bot_id": 1, "group_id": 2, "capability": "draw"}).json()["data"]["items"]
        assert len(rows) == 1 and rows[0]["state"] == "succeeded"
        assert client.get(base + "/local-draw-1").json()["data"]["details"] == {}
        assert client.get(base + "/local-draw-1", params={"group_id": 99}).status_code == 404


@pytest.mark.asyncio
async def test_local_draw_progress_observation_is_scoped_and_fixed(monkeypatch, isolate_media_task_ledger):
    from pallas.api.platform import (
        begin_local_draw_observation,
        finish_local_draw_observation,
        progress_local_draw_observation,
    )

    ident = {"bot_id": "1", "group_id": 2, "user_id": 3, "start_time": time.time()}
    await begin_local_draw_observation("local-progress", **ident)
    assert await progress_local_draw_observation(
        "local-progress", stage="draw_references", status="started", attempt=1
    )
    assert await progress_local_draw_observation("local-progress", stage="draw_generation", status="completed")
    assert not await progress_local_draw_observation("local-progress", stage="free_text", status="started")
    assert not await progress_local_draw_observation("local-progress", stage="draw_edit", status="started", attempt=0)
    row = ledger.get_media_task("local-progress")
    assert row["stages"][-2:] == [
        {
            "event": "stage",
            "at": row["stages"][-2]["at"],
            "detail": "draw_references",
            "attempt": 1,
            "status": "started",
        },
        {"event": "stage", "at": row["stages"][-1]["at"], "detail": "draw_generation", "status": "completed"},
    ]

    remote = make_task("remote-progress", "draw", start_time=time.time())
    ledger.record_media_task_submitted("remote-progress", remote)
    assert not await progress_local_draw_observation("remote-progress", stage="draw_delivery", status="started")
    await finish_local_draw_observation("local-progress", **ident, succeeded=True)
    assert not await progress_local_draw_observation("local-progress", stage="draw_delivery", status="completed")


@pytest.mark.asyncio
async def test_local_draw_backfill_and_work_boundary(monkeypatch, isolate_media_task_ledger):
    from pallas.api.platform import begin_local_draw_observation, finish_local_draw_observation

    ident = dict(bot_id="1", group_id=0, user_id=3, start_time=time.time())
    save = ledger._save_records
    monkeypatch.setattr(ledger, "_save_records", lambda *_: (_ for _ in ()).throw(OSError("SECRET")))
    await begin_local_draw_observation("local-draw-2", **ident)
    monkeypatch.setattr(ledger, "_save_records", save)
    await finish_local_draw_observation("local-draw-2", **ident, succeeded=False, failure_class="SECRET")
    row = ledger.get_media_task("local-draw-2")
    assert row["state"] == "failed" and row["failure_class"] == "task_failed"
    assert "SECRET" not in isolate_media_task_ledger.read_text()
    await begin_local_draw_observation("draw-cancel", **ident)
    await finish_local_draw_observation("draw-cancel", **ident, succeeded=False, failure_class="cancelled")
    assert ledger.get_media_task("draw-cancel")["state"] == "cancelled"
    monkeypatch.setenv("PALLAS_BOT_ROLE", "work")
    await begin_local_draw_observation("local-draw-work", **ident)
    await finish_local_draw_observation("local-draw-work", **ident, succeeded=True)
    assert ledger.get_media_task("local-draw-work") is None


@pytest.mark.asyncio
async def test_local_draw_deadline_not_registry_expiry(monkeypatch):
    from pallas.api.platform import begin_local_draw_observation, finish_local_draw_observation

    clock = {"time": 1000.0}
    monkeypatch.setattr(ledger.time, "time", lambda: clock["time"])
    monkeypatch.setenv("PALLAS_MEDIA_TASK_TIMEOUT_SEC", "60")
    monkeypatch.setattr("pallas.core.platform.shard.coord.ai_task_registry.ai_task_ttl_sec", lambda: 60)
    ident = dict(bot_id="1", group_id=2, user_id=3, start_time=1000.0, timeout_sec=600)
    await begin_local_draw_observation("local-draw-long", **ident)
    clock["time"] = 1300.0
    assert ledger.get_media_task("local-draw-long")["state"] == "submitted"
    clock["time"] = 1900.0
    row = ledger.get_media_task("local-draw-long")
    assert row["state"] == "timeout"
    assert not row["callback_binding_expired"]
    await finish_local_draw_observation("local-draw-long", **ident, succeeded=True)
    assert ledger.get_media_task("local-draw-long") == row


@pytest.mark.asyncio
async def test_local_draw_file_io_does_not_block_event_loop(monkeypatch):
    import threading

    from pallas.api.platform import begin_local_draw_observation, finish_local_draw_observation

    event_thread = threading.get_ident()
    original = ledger._save_records
    observed = []

    def save(path, rows):
        observed.append(threading.get_ident())
        original(path, rows)

    monkeypatch.setattr(ledger, "_save_records", save)
    ident = dict(bot_id="1", group_id=2, user_id=3, start_time=time.time())
    await begin_local_draw_observation("local-draw-thread", **ident)
    await finish_local_draw_observation("local-draw-thread", **ident, succeeded=False, failure_class="timeout")
    assert len(observed) == 2 and all(worker != event_thread for worker in observed)
    assert ledger.get_media_task("local-draw-thread")["failure_class"] == "timeout"
    assert ledger.get_media_task("local-draw-thread")["state"] == "timeout"


@pytest.mark.asyncio
async def test_local_draw_total_timeout_filter_and_legacy_history(monkeypatch, isolate_media_task_ledger):
    import json

    from pallas.api.platform import begin_local_draw_observation, finish_local_draw_observation

    clock = {"time": 1000.0}
    monkeypatch.setattr(ledger.time, "time", lambda: clock["time"])
    ident = dict(bot_id="1", group_id=2, user_id=3, start_time=1000.0, timeout_sec=30)
    await begin_local_draw_observation("total-timeout", **ident)
    await begin_local_draw_observation("ordinary-failure", **ident)
    await begin_local_draw_observation("legacy-timeout", **ident)
    remote = make_task("callback-timeout", "draw")
    ledger.record_media_task_submitted("callback-timeout", remote)
    ledger.record_media_task_callback_received("callback-timeout", remote)
    clock["time"] = 1030.0
    await finish_local_draw_observation("total-timeout", **ident, succeeded=False, failure_class="timeout")
    await finish_local_draw_observation("ordinary-failure", **ident, succeeded=False, failure_class="task_failed")
    await finish_local_draw_observation("legacy-timeout", **ident, succeeded=False, failure_class="task_failed")
    ledger.record_media_task_outcome("callback-timeout", succeeded=False, task_status=remote, failure_class="timeout")

    # Older local records retained the failed state even for a total timeout.
    raw = json.loads(isolate_media_task_ledger.read_text())
    legacy = next(row for row in raw if row["request_id"] == "legacy-timeout")
    legacy.update(failure_class="timeout", error="timeout")
    legacy["stages"][-1]["detail"] = "timeout"
    isolate_media_task_ledger.write_text(json.dumps(raw))
    before = isolate_media_task_ledger.read_bytes()

    app = FastAPI()
    router = APIRouter()
    register_media_tasks_router(router, x="/pallas/api", plugin_config=object())
    app.include_router(router)
    params = {"bot_id": 1, "group_id": 2, "capability": "draw"}
    with TestClient(app) as client:
        base = "/pallas/api/llm/media-tasks"
        data = client.get(base, params={**params, "state": "timeout"}).json()["data"]
        assert data["counts"]["timeout"] == 1 and data["counts"]["failed"] == 3
        assert data["total"] == 1
        row = data["items"][0]
        assert row["request_id"] == "total-timeout"
        assert row["state"] == row["failure_class"] == row["error"] == "timeout"
        assert row["finished_at"] == row["updated_at"] == 1030.0
        assert row["duration_ms"] == 30_000
        assert not row["callback_binding_expired"]
        assert all(
            row[key] is None
            for key in ("callback_received_at", "callback_wait_ms", "delivery_ms", "queue_wait_ms", "task_runtime_ms")
        )
        assert [stage["event"] for stage in row["stages"]] == ["submitted", "timeout"]
        assert row["stages"][-1]["at"] == 1030.0
        assert client.get(base + "/total-timeout", params=params).json()["data"] == dict(row, body=None, generated_image=False)
        failed = client.get(base, params={**params, "state": "failed"}).json()["data"]["items"]
        assert {item["request_id"] for item in failed} == {"ordinary-failure", "legacy-timeout", "callback-timeout"}
        assert next(item for item in failed if item["request_id"] == "legacy-timeout")["failure_class"] == "timeout"
    clock["time"] = 1040.0
    await finish_local_draw_observation("total-timeout", **ident, succeeded=True)
    await finish_local_draw_observation("total-timeout", **ident, succeeded=False, failure_class="timeout")
    assert ledger.get_media_task("total-timeout")["finished_at"] == 1030.0
    assert isolate_media_task_ledger.read_bytes() == before


@pytest.mark.asyncio
async def test_draw_body_is_optional_scoped_and_not_in_media_ledger(isolate_media_task_ledger):
    from pallas.api.platform import begin_local_draw_observation, finish_local_draw_observation
    from pallas.core.foundation.task_body_observation import set_task_body_enabled

    ident = dict(bot_id="1", group_id=2, user_id=3, start_time=time.time(), timeout_sec=90)
    await begin_local_draw_observation("disabled", **ident, user_request="disabled request")
    set_task_body_enabled(True)
    await begin_local_draw_observation("local", **ident, user_request="画一只小羊")
    await begin_local_draw_observation("local", **dict(ident, group_id=9), user_request="wrong identity")
    import base64
    from io import BytesIO
    from PIL import Image
    raw = BytesIO()
    Image.new("RGB", (500, 600), "red").save(raw, format="PNG")
    url = "data:image/png;base64," + base64.b64encode(raw.getvalue()).decode()
    await finish_local_draw_observation(
        "local", **ident, succeeded=True, references=[("黍",url)], routing={
            "requested_model": "draw-model",
            "requested_gateway": "primary",
            "requested_provider": "https://private-endpoint.example",
            "processed_model": "draw-model",
            "processed_gateway": "primary",
            "response_model": "sk-012345678901234567890",
            "route_fallback": False,
        },
    )
    remote = make_task("remote", "draw", start_time=time.time(), prompt_chars=42)
    assert await TaskManager.add_task("remote", remote, user_request="画一只兔子") == "ok"
    registered = await TaskManager.get_task("remote")
    assert "画一只兔子" not in str(registered)
    ledger.record_media_task_callback_received("remote", remote)
    ledger.record_media_task_outcome("remote", succeeded=False, task_status=remote, error="provider private exception")

    app = FastAPI()
    router = APIRouter()
    register_media_tasks_router(router, x="/pallas/api", plugin_config=object())
    app.include_router(router)
    with TestClient(app) as client:
        base = "/pallas/api/llm/media-tasks"
        assert client.get(base + "/disabled").json()["data"]["body"] is None
        response = client.get(base + "/local", params={"bot_id": 1, "group_id": 2})
        assert response.headers["cache-control"] == "private, no-store"
        detail = response.json()["data"]
        assert detail["body"]["input_text"] == "画一只小羊"
        preview = detail["body"]["references"][0]
        assert preview["name"] == "黍" and preview["thumbnail"].startswith("data:image/webp;base64,")
        assert url not in response.text
        assert client.get(base + "/local",params={"group_id":9}).status_code == 404
        assert detail["body"]["output_text"] == "已投递图片"
        assert detail["body"]["expires_at"] > time.time()
        assert detail["details"] == {
            "requested_model": "draw-model", "requested_gateway": "primary",
            "processed_model": "draw-model", "processed_gateway": "primary", "route_fallback": False,
        }
        assert client.get(base + "/local", params={"group_id": 9}).status_code == 404
        detail = client.get(base + "/remote").json()["data"]
        assert detail["body"]["input_text"] == "画一只兔子"
        assert detail["body"]["output_text"] is None
        listed = client.get(base).json()["data"]["items"]
        assert all("body" not in row for row in listed)
        assert client.get(base, params={"q": "画一只小羊"}).json()["data"]["total"] == 0
        raw = isolate_media_task_ledger.read_text()
        assert not any(text in raw for text in ("画一只小羊", "画一只兔子", "wrong identity", "provider private exception", "private-endpoint", "sk-0123456789"))
        set_task_body_enabled(False)
        detail = client.get(base + "/local").json()["data"]
        assert detail["body"] is None and detail["details"]["requested_model"] == "draw-model"

@pytest.mark.asyncio
async def test_local_draw_reason_archive_once_and_content_rejection(monkeypatch):
    from pallas.api.platform import begin_local_draw_observation, finish_local_draw_observation
    from pallas.core.foundation.logging import task_errors

    ident = dict(bot_id="1", group_id=2, user_id=3, start_time=time.time())
    for request_id, reason in (("draw-auth", "auth_failed"), ("draw-policy", "content_rejected")):
        await begin_local_draw_observation(request_id, **ident)
        await finish_local_draw_observation(
            request_id,
            **ident,
            succeeded=False,
            failure_class=reason,
            routing={"last_http_status": "401" if reason == "auth_failed" else "private secret"},
        )
        await finish_local_draw_observation(request_id, **ident, succeeded=False, failure_class=reason)
        row = ledger.get_media_task(request_id)
        assert row["state"] == "failed" and row["failure_class"] == reason
    archived = task_errors.read_task_errors(limit=10)
    assert len(archived) == 2
    assert "draw-auth" in archived[0]["message"] and "auth_failed" in archived[0]["message"]
    assert "401" in archived[0]["traceback"]
    assert "draw-policy" in archived[1]["message"] and "content_rejected" in archived[1]["message"]
    assert "private secret" not in repr(archived)

    # The error archive remains searchable without the runtime log ring.
    from packages.pb_webui import console_metrics_runtime as metrics

    monkeypatch.setattr(metrics, "_LOG_ERROR_BUFFER", [])
    metrics._invalidate_log_error_public_cache()
    rows = metrics._log_error_log_public(source="all", q="draw-policy", limit=10)
    assert len(rows) == 1
    assert rows[0]["plugin"] == "task/media" and "content_rejected" in rows[0]["message"]

    for request_id, later_stage, expected in (
        ("media-latest-failure", False, "download_failed"),
        ("media-recovered-stage", True, "task_failed"),
    ):
        task = make_task(request_id, "sing", start_time=time.time())
        ledger.record_media_task_submitted(request_id, task)
        assert ledger.record_media_task_progress(
            request_id,
            stage="download",
            status="failed",
            failure_class="download_failed",
        )
        if later_stage:
            assert ledger.record_media_task_progress(request_id, stage="download", status="completed")
        # Generic callback or reconciliation may omit the structured execution summary.
        ledger.record_remote_media_failure(request_id, "sing", "failed", "task_failed")
        assert ledger.get_media_task(request_id)["failure_class"] == expected


@pytest.mark.asyncio
async def test_failed_draw_retention_preserves_only_text_under_success_pressure(monkeypatch):
    from pallas.api.platform import begin_local_draw_observation, finish_local_draw_observation
    from pallas.core.foundation import task_body_observation as body

    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    monkeypatch.setattr(ledger, "media_task_max_records", lambda: 5)
    body.set_task_body_enabled(True)
    ident = dict(bot_id="1", group_id=2, user_id=3, start_time=now)
    await begin_local_draw_observation("blocked", **ident, user_request="sample")
    key = ledger._task_body_key(ledger.get_media_task("blocked"))
    body.save_draw_previews(key, [{"name": "黍", "thumbnail": "abc"}])
    await finish_local_draw_observation("blocked", **ident, succeeded=False, failure_class="local_content_rejected")
    for i in range(6):
        now += 1
        await begin_local_draw_observation(str(i), **ident, user_request="ok")
        await finish_local_draw_observation(str(i), **ident, succeeded=True)
    now += 48 * 3600
    body.cleanup_task_bodies()
    record = ledger.get_media_task("blocked")
    assert record and record["failure_class"] == "local_content_rejected"
    saved = ledger.read_media_task_body(record)
    assert saved["input_text"] == "sample" and "references" not in saved
    assert ledger.read_media_task_body(ledger.get_media_task("5")) is None
    now = ident["start_time"] + 168 * 3600
    assert ledger.read_media_task_body(record) is None

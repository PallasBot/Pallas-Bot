from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from unittest.mock import AsyncMock

import pytest

import pallas.product.llm.turn_telemetry as turn_telemetry
from pallas.product.llm.turn_telemetry import (
    TurnTelemetryWriter,
    build_turn_event,
    classify_text_shape,
    hash_value,
)


def test_classify_text_shape_covers_short_noise_boundaries() -> None:
    assert classify_text_shape("")["len_bucket"] == "0"
    assert classify_text_shape("😄")["emoji_only"] is True
    assert classify_text_shape("???")["punctuation_only"] is True
    assert classify_text_shape("666")["numeric_only"] is True
    assert classify_text_shape("今天好闲")["short_social"] is True
    assert classify_text_shape("这个怎么弄")["reply_obligation"] is True


def test_hash_value_is_stable_for_one_key_and_changes_with_key() -> None:
    first = hash_value("message", key=b"key-a")
    same = hash_value("message", key=b"key-a")
    other = hash_value("message", key=b"key-b")
    assert first == same
    assert first != other
    assert "message" not in str(first)


def test_build_event_does_not_accept_arbitrary_payload_fields() -> None:
    event = build_turn_event(
        turn_id="turn-1",
        stage="reply_gate",
        decision="skip",
        reason="noise",
        text="???",
        context_assembly_ms=18,
        delivery_latency_ms=30,
        send_queue_wait_ms=11,
        extra={"prompt": "must not persist"},
    )
    assert "prompt" not in event
    assert "text" not in event
    assert event["shape"]["punctuation_only"] is True
    assert event["context_assembly_ms"] == 18
    assert event["delivery_latency_ms"] == 30
    assert event["send_queue_wait_ms"] == 11


def test_submit_event_keeps_injection_counts_and_omits_unknown_counts() -> None:
    event = build_turn_event(
        turn_id="turn-1",
        stage="submit",
        decision="accepted",
        auto_person_facts_injected_count=0,
        personal_old_topics_injected_count=2,
        prompt="PRIVATE-PROMPT-SENTINEL",
        fact="PRIVATE-FACT-SENTINEL",
    )
    missing = build_turn_event(
        turn_id="turn-2",
        stage="submit",
        decision="accepted",
    )

    invalid = [
        build_turn_event(
            turn_id=f"turn-{index}",
            stage="submit",
            decision="accepted",
            auto_person_facts_injected_count=value,
        )
        for index, value in enumerate((-1, True, "2"), start=3)
    ]

    assert event["auto_person_facts_injected_count"] == 0
    assert event["personal_old_topics_injected_count"] == 2
    assert "auto_person_facts_injected_count" not in missing
    assert "personal_old_topics_injected_count" not in missing
    assert all("auto_person_facts_injected_count" not in item for item in invalid)
    serialized = json.dumps(event)
    assert "PRIVATE-PROMPT-SENTINEL" not in serialized
    assert "PRIVATE-FACT-SENTINEL" not in serialized


def test_assemble_context_reports_actual_fact_and_old_topic_counts(monkeypatch) -> None:
    from pallas.product.llm.assembler import context
    from pallas.product.llm.config import LlmConfig
    from pallas.product.llm.knowledge.models import KnowledgeInjectionResult
    from pallas.product.llm.memory.inject import (
        MemoryInjectionResult,
        PersonFactsInjectionResult,
        RelationshipInjectionResult,
    )

    monkeypatch.setattr(context, "group_reference_query", lambda query, **_kwargs: query)
    monkeypatch.setattr(
        context,
        "enrich_system_with_memory_context",
        AsyncMock(return_value=MemoryInjectionResult(system_prompt="", trace={"entries": []})),
    )
    monkeypatch.setattr(
        context,
        "enrich_system_with_knowledge_sources",
        AsyncMock(return_value=KnowledgeInjectionResult(system_prompt="")),
    )
    monkeypatch.setattr(
        context,
        "enrich_system_with_relationship_context",
        AsyncMock(return_value=RelationshipInjectionResult(system_prompt="")),
    )
    monkeypatch.setattr(
        context,
        "enrich_system_with_person_facts",
        AsyncMock(
            return_value=PersonFactsInjectionResult(
                system_prompt="【当前对话者的稳定偏好】\n- fact one\n- fact two",
                trace={"hit_count": 2},
            )
        ),
    )
    monkeypatch.setattr(
        "pallas.product.llm.memory.mid_term.recall_related_mid_term_summaries",
        AsyncMock(
            return_value=[
                {"bot_id": 1, "group_id": 42, "user_id": 7, "summary": "old topic one"},
                {"bot_id": 1, "group_id": 42, "user_id": 8, "summary": "other user's topic"},
                {"bot_id": 1, "group_id": 42, "user_id": 7, "summary": "old topic two"},
            ]
        ),
    )
    monkeypatch.setattr("pallas.product.llm.knowledge.embedding_client.embedding_capability_trace", lambda _cfg: {})
    monkeypatch.setattr("pallas.product.llm.knowledge.vector_backend.vector_retrieve_mode", lambda _cfg: "keyword")

    result = asyncio.run(
        context.assemble_direct_chat_context(
            bot_id=1,
            group_id=42,
            user_id=7,
            query_text="记得上次聊过什么吗？",
            cfg=LlmConfig(llm_chat_enabled=True, llm_knowledge_sources_enabled=False),
        )
    )

    assert result.auto_person_facts_injected_count == 2
    assert result.personal_old_topics_injected_count == 2
    assert "fact one" in result.person_facts
    assert "old topic one" in result.mid_term
    assert "other user's topic" not in result.mid_term


def test_build_event_accepts_only_cpa_no_output_shapes() -> None:
    base = {
        "turn_id": "turn-1",
        "stage": "provider",
        "decision": "failed",
        "provider": "cpa",
        "failure_class": "no_output",
    }
    event = build_turn_event(**base, no_output_shape="json_empty_choices",
                             model="https://private.example/path", requested_model="sk-ABCDEF1234567890ABCDEF",
                             reported_model="not-a-successful-response")
    assert event["no_output_shape"] == "json_empty_choices"
    assert "model" not in event and "requested_model" not in event and "reported_model" not in event

    for invalid in (
        "https://private.example/prompt",
        "PRIVATE-IDENTITY-SENTINEL",
        "unrecognized-shape",
    ):
        event = build_turn_event(**base, no_output_shape=invalid)
        assert "no_output_shape" not in event

    assert "no_output_shape" not in build_turn_event(
        **{**base, "provider": "other"},
        no_output_shape="json_empty_choices",
    )
    assert "no_output_shape" not in build_turn_event(
        **{**base, "failure_class": "unknown"},
        no_output_shape="json_empty_choices",
    )


def test_writer_emits_one_privacy_safe_json_line(tmp_path) -> None:
    writer = TurnTelemetryWriter(tmp_path, instance_id="test")
    assert writer.hash_key
    writer.emit(
        build_turn_event(
            turn_id="turn-1",
            stage="ingress",
            decision="proceed",
            text="今天好闲",
            message_id="message-1",
            scope={"bot": "bot-1", "group": "group-1", "user": "user-1"},
            send_queue_wait_ms=13,
            hash_key=b"test-key",
        )
    )

    files = list((tmp_path / "v2").glob("turn_events-*.jsonl"))
    assert len(files) == 1
    assert files[0].name.startswith(f"turn_events-{turn_telemetry._day_key()}-v2-test-")
    assert (tmp_path / "hmac.key").is_file()
    assert not (tmp_path / "v2" / "hmac.key").exists()
    row = json.loads(files[0].read_text(encoding="utf-8"))
    assert row["turn_id"] == "turn-1"
    assert row["shape"]["text_len"] == 4
    assert row["message_id_hash"]
    assert row["send_queue_wait_ms"] == 13
    assert "今天好闲" not in files[0].read_text(encoding="utf-8")
    assert "message-1" not in files[0].read_text(encoding="utf-8")
    assert "bot-1" not in files[0].read_text(encoding="utf-8")
    assert "group-1" not in files[0].read_text(encoding="utf-8")
    assert "user-1" not in files[0].read_text(encoding="utf-8")


def test_writer_direct_emit_validates_no_output_shape_before_writing(tmp_path) -> None:
    writer = TurnTelemetryWriter(tmp_path, instance_id="test")
    writer.emit({
        "schema_version": 1,
        "turn_id": "turn-1",
        "stage": "provider",
        "decision": "failed",
        "provider": "cpa",
        "failure_class": "no_output",
        "attempt": 1,
        "no_output_shape": "json_empty_choices",
    })
    writer.emit({
        "schema_version": 1,
        "turn_id": "turn-2",
        "stage": "provider",
        "decision": "failed",
        "provider": "cpa",
        "failure_class": "no_output",
        "no_output_shape": "https://private.example/prompt/PRIVATE-IDENTITY-SENTINEL",
        "prompt": "PRIVATE-PROMPT-SENTINEL",
        "url": "https://private.example/",
        "identity": "PRIVATE-IDENTITY-SENTINEL",
    })
    writer.emit({
        "schema_version": 1,
        "turn_id": "turn-3",
        "stage": "provider",
        "decision": "failed",
        "provider": "cpa",
        "failure_class": "unknown",
        "attempt": 3,
        "no_output_shape": "unknown",
    })

    output = "\n".join(
        path.read_text(encoding="utf-8") for path in (tmp_path / "v2").glob("turn_events-*.jsonl")
    )
    rows = [json.loads(line) for line in output.splitlines()]
    assert rows[0]["no_output_shape"] == "json_empty_choices"
    assert rows[0]["attempt"] == 1
    assert "no_output_shape" not in rows[1]
    assert "prompt" not in rows[1]
    assert "url" not in rows[1]
    assert "identity" not in rows[1]
    assert rows[2]["failure_class"] == "unknown"
    assert rows[2]["attempt"] == 3
    assert "no_output_shape" not in rows[2]
    assert "PRIVATE-PROMPT-SENTINEL" not in output
    assert "PRIVATE-IDENTITY-SENTINEL" not in output
    assert "private.example" not in output


@pytest.mark.asyncio
async def test_background_feedback_survives_busy_ingress_writer(tmp_path, monkeypatch) -> None:
    writer = TurnTelemetryWriter(tmp_path, instance_id="test")
    monkeypatch.setattr(turn_telemetry, "_DEFAULT_WRITER", writer)
    started = threading.Event()
    release = threading.Event()
    append = turn_telemetry.append_regular_file

    def slow_ingress(path, line):
        if json.loads(line)["stage"] == "ingress":
            started.set()
            release.wait(timeout=2)
        append(path, line)

    monkeypatch.setattr(turn_telemetry, "append_regular_file", slow_ingress)
    turn_telemetry.record_turn_event(turn_id="incoming", stage="ingress", decision="proceed")
    try:
        assert await asyncio.to_thread(started.wait, 1)
        await asyncio.to_thread(
            turn_telemetry.record_turn_event, turn_id="previous", stage="feedback", decision="success"
        )
    finally:
        release.set()
    await asyncio.wrap_future(turn_telemetry._WRITES.submit(lambda: None))
    events = next((tmp_path / "v2").glob("*.jsonl")).read_text().splitlines()
    assert [json.loads(line)["stage"] for line in events] == ["ingress", "feedback"]


@pytest.mark.asyncio
async def test_writer_failure_is_contained(tmp_path, monkeypatch) -> None:
    import asyncio
    import threading

    writer = TurnTelemetryWriter(tmp_path, instance_id="test")
    monkeypatch.setattr(turn_telemetry, "_DEFAULT_WRITER", writer)
    loop = asyncio.get_running_loop()
    finished = loop.create_future()

    def fail_append(*args):
        loop.call_soon_threadsafe(finished.set_result, threading.get_ident())
        raise OSError("disk full")

    monkeypatch.setattr(turn_telemetry, "append_regular_file", fail_append)
    turn_telemetry.record_turn_event(turn_id="turn-1", stage="ingress", decision="proceed")
    assert await asyncio.wait_for(finished, 2) != threading.get_ident()


@pytest.mark.parametrize("missing_nofollow", [False, True])
def test_writer_does_not_follow_event_symlink(tmp_path, monkeypatch, missing_nofollow) -> None:
    writer = TurnTelemetryWriter(tmp_path, instance_id="test")
    event_path = tmp_path / "v2" / "turn_events-2026-12-12-v2-test-1-shard.jsonl"
    event_path.parent.mkdir(parents=True)
    legacy = tmp_path / "turn_events.jsonl"
    legacy.write_bytes(b"legacy bytes stay unchanged\n")
    try:
        event_path.symlink_to(legacy)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"symlink creation is unavailable: {exc}")
    monkeypatch.setattr(writer, "_event_path", lambda: event_path)
    logged = []
    monkeypatch.setattr(turn_telemetry, "log_rate_limited", lambda *args, **_kwargs: logged.append(args))
    if missing_nofollow:
        monkeypatch.delattr(turn_telemetry.os, "O_NOFOLLOW", raising=False)

    writer.emit({"turn_id": "turn-symlink", "stage": "ingress", "decision": "proceed"})

    assert legacy.read_bytes() == b"legacy bytes stay unchanged\n"
    assert logged


def test_writer_rejects_v2_directory_symlink(tmp_path, monkeypatch) -> None:
    root = tmp_path / "telemetry"
    legacy_dir = tmp_path / "legacy"
    root.mkdir()
    legacy_dir.mkdir()
    event_path = root / "v2" / "turn_events-2026-12-12-v2-test-1-shard.jsonl"
    legacy_event = legacy_dir / event_path.name
    legacy_event.write_bytes(b"legacy event bytes stay unchanged\n")
    try:
        (root / "v2").symlink_to(legacy_dir, target_is_directory=True)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"symlink creation is unavailable: {exc}")

    writer = TurnTelemetryWriter(root, instance_id="test")
    monkeypatch.setattr(writer, "_event_path", lambda: event_path)
    logged = []
    monkeypatch.setattr(turn_telemetry, "log_rate_limited", lambda *args, **_kwargs: logged.append(args))

    writer.emit({"turn_id": "turn-v2-symlink", "stage": "ingress", "decision": "proceed"})

    assert legacy_event.read_bytes() == b"legacy event bytes stay unchanged\n"
    assert sorted(path.name for path in legacy_dir.iterdir()) == [legacy_event.name]
    assert logged


def test_writer_rejects_telemetry_root_symlink(tmp_path, monkeypatch) -> None:
    legacy_root = tmp_path / "legacy"
    legacy_v2 = legacy_root / "v2"
    legacy_v2.mkdir(parents=True)
    legacy_event = legacy_v2 / "turn_events-2026-12-12-v2-test-1-shard.jsonl"
    legacy_event.write_bytes(b"legacy event bytes stay unchanged\n")
    root = tmp_path / "telemetry"
    try:
        root.symlink_to(legacy_root, target_is_directory=True)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"symlink creation is unavailable: {exc}")
    writer = TurnTelemetryWriter(root, instance_id="test")
    monkeypatch.setattr(
        writer,
        "_event_path",
        lambda: root / "v2" / legacy_event.name,
    )
    logged = []
    monkeypatch.setattr(turn_telemetry, "log_rate_limited", lambda *args, **_kwargs: logged.append(args))

    writer.record(turn_id="turn-root-symlink", stage="ingress", decision="proceed")

    assert legacy_event.read_bytes() == b"legacy event bytes stay unchanged\n"
    assert sorted(path.name for path in legacy_root.iterdir()) == ["v2"]
    assert sorted(path.name for path in legacy_v2.iterdir()) == [legacy_event.name]
    assert logged


def test_telemetry_lock_waits_share_one_deadline(tmp_path, monkeypatch) -> None:
    from pallas.core.foundation.fs_lock import interprocess_file_lock

    root = tmp_path / "telemetry"
    v2_dir = root / "v2"
    v2_dir.mkdir(parents=True)
    writer = TurnTelemetryWriter(root, instance_id="test")
    monkeypatch.setattr(
        writer,
        "_event_path",
        lambda: v2_dir / "turn_events-2026-12-12-v2-test-1-shard.jsonl",
    )
    timeouts = []
    original_try_lock = turn_telemetry.try_interprocess_file_lock
    real_thread_lock = turn_telemetry._LOCK
    acquire_started = threading.Event()

    def observe_try_lock(lock_path, *, timeout_sec=0.0, dir_fd=None):
        timeouts.append(timeout_sec)
        return original_try_lock(lock_path, timeout_sec=timeout_sec, dir_fd=dir_fd)

    monkeypatch.setattr(turn_telemetry, "try_interprocess_file_lock", observe_try_lock)

    class TrackingLock:
        def acquire(self, timeout: float = -1) -> bool:
            acquire_started.set()
            if timeout < 0:
                return real_thread_lock.acquire()
            return real_thread_lock.acquire(timeout=timeout)

        def release(self) -> None:
            real_thread_lock.release()

    monkeypatch.setattr(turn_telemetry, "_LOCK", TrackingLock())
    held = threading.Event()

    def hold_thread_lock() -> None:
        real_thread_lock.acquire()
        try:
            held.set()
            acquire_started.wait(timeout=1)
            time.sleep(0.04)
        finally:
            real_thread_lock.release()

    with interprocess_file_lock(v2_dir / ".shards.lock"):
        holder = threading.Thread(target=hold_thread_lock)
        holder.start()
        assert held.wait(timeout=1)
        started_at = time.monotonic()
        writer.emit({"turn_id": "turn-lock", "stage": "ingress", "decision": "proceed"})
        elapsed = time.monotonic() - started_at
        holder.join(timeout=1)

    assert timeouts
    assert timeouts[0] < 0.04
    assert elapsed < 0.075
    assert list(v2_dir.glob("turn_events-*.jsonl")) == []


def test_report_joins_out_of_order_events_and_counts_provider_retries(tmp_path, monkeypatch) -> None:
    day_key = "2026-08-26"
    monkeypatch.setattr(turn_telemetry, "_day_key", lambda: day_key)
    first = TurnTelemetryWriter(tmp_path, instance_id="first")
    second = TurnTelemetryWriter(tmp_path, instance_id="second")

    second.emit(
        build_turn_event(
            turn_id="turn-1",
            stage="delivery",
            decision="partial",
            delivery_status="partial",
            sent_bubble_count=1,
            total_bubble_count=2,
            hash_key=b"test-key",
        )
    )
    first.emit(
        build_turn_event(
            turn_id="turn-1",
            stage="provider",
            decision="success",
            provider="openai",
            model="model-a",
            attempt=2,
            latency_ms=20,
            prompt_tokens=10,
            completion_tokens=4,
            cost=0.02,
            hash_key=b"test-key",
        )
    )
    second.emit(
        build_turn_event(
            turn_id="turn-1",
            stage="output",
            decision="success",
            output_filter_action="accepted",
            hash_key=b"test-key",
        )
    )
    first.emit(
        build_turn_event(
            turn_id="turn-1",
            stage="provider",
            decision="failed",
            provider="openai",
            model="model-a",
            attempt=1,
            failure_class="timeout",
            latency_ms=5,
            hash_key=b"test-key",
        )
    )
    second.emit(
        build_turn_event(
            turn_id="turn-1",
            stage="ingress",
            decision="proceed",
            text="今天好闲",
            hash_key=b"test-key",
        )
    )

    report = first.report(day_key)

    assert (tmp_path / "v2" / f"turn_report-{day_key}-v2.json").is_file()
    assert report["funnel"]["turns"] == 1
    assert report["funnel"]["completed"] == 1
    assert report["provider"]["attempts"] == 2
    assert report["provider"]["turns_called"] == 1
    assert report["provider"]["success"] == 1
    assert report["provider"]["failed"] == 1
    assert report["provider"]["tokens"] == {
        "prompt_tokens": 10,
        "completion_tokens": 4,
    }
    assert report["delivery"]["partial"] == 1
    report_text = json.dumps(report, ensure_ascii=False)
    assert "text_hash" not in report_text
    assert "今天好闲" not in report_text
    assert "turn-1" not in report_text


def test_report_counts_incomplete_turns_and_ignores_bad_lines(tmp_path, monkeypatch) -> None:
    day_key = "2026-08-26"
    monkeypatch.setattr(turn_telemetry, "_day_key", lambda: day_key)
    writer = TurnTelemetryWriter(tmp_path, instance_id="test")
    writer.emit(
        build_turn_event(
            turn_id="turn-incomplete",
            stage="ingress",
            decision="proceed",
            text="你好",
            hash_key=b"test-key",
        )
    )
    event_file = next((tmp_path / "v2").glob(f"turn_events-{day_key}-*.jsonl"))
    event_file.write_text(event_file.read_text(encoding="utf-8") + "not-json\n", encoding="utf-8")

    report = writer.report(day_key)

    assert report["funnel"]["turns"] == 1
    assert report["funnel"]["completed"] == 0
    assert report["incomplete_turns"] == 1
    assert report["missing_stages"] == {"delivery": 1, "output": 1}


def test_chat_turn_timeline_scopes_and_preserves_delivery_after_feedback(tmp_path, monkeypatch) -> None:
    from fastapi import APIRouter, FastAPI
    from fastapi.testclient import TestClient
    from packages.pb_webui.chat_turns_api import register_chat_turns_router

    from pallas.core.foundation import task_body_observation
    from unittest.mock import Mock

    read_body = Mock(return_value=None)
    monkeypatch.setattr(task_body_observation, "read_task_body", read_body)
    monkeypatch.setattr(turn_telemetry, "plugin_data_dir", lambda *a, **kw: tmp_path)
    writer = TurnTelemetryWriter()
    turn = "a" * 32
    writer.record(turn_id=turn, stage="ingress", decision="proceed", text="私密内容", scope={"bot": 9, "group": 47})
    writer.record(turn_id=turn, stage="decision", decision="proceed", reason="reply")
    writer.record(turn_id=turn, stage="provider", decision="failed", provider="primary", model="model-a",
                  requested_provider="primary", requested_model="model-a")
    writer.record(turn_id=turn, stage="provider", decision="success", provider="backup", model="model-b",
                  requested_provider="primary", requested_model="model-a", reported_model="vendor/model-b:actual")
    writer.record(turn_id=turn, stage="delivery", decision="partial", sent_bubble_count=1)
    writer.record(turn_id=turn, stage="feedback", decision="success", reason="engaged")
    writer.record(turn_id="b"*32, stage="speak", decision="skip", reason="noise", scope={"group": 48})
    writer.record(turn_id="c"*32, stage="delivery", decision="skipped", delivery_status="failed")
    app = FastAPI()
    router = APIRouter()
    register_chat_turns_router(router, x="/pallas/api")
    app.include_router(router)
    client = TestClient(app)
    base = "/pallas/api/llm/chat-turns"
    listing = client.get(base, params={"group_id": 47, "state": "partial"}).json()["data"]
    assert listing["total"] == 1 and listing["items"][0]["turn_id"] == turn
    response = client.get(f"{base}/{turn}", params={"bot_id": 9})
    assert "私密内容" not in response.text and "hash" not in response.text
    assert response.json()["data"]["body"] is None
    sample = {"input_text": "最近的触发语句", "output_text": "实际送达的一泡", "expires_at": 1799000000.0}
    read_body.return_value = sample
    detailed = client.get(f"{base}/{turn}", params={"bot_id": 9})
    assert detailed.json()["data"]["body"] == sample
    assert detailed.headers["Cache-Control"] == "private, no-store"
    scoped_list = client.get(base, params={"group_id": 47})
    assert "body" not in scoped_list.json()["data"]["items"][0]
    assert sample["input_text"] not in scoped_list.text
    assert scoped_list.headers["Cache-Control"] == "private, no-store"
    # Listing reads only the filtered page; only delivered output is visible with explicit permission.
    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    preview_params = {"group_id": 47, "include_content": True}
    assert client.get(base, params=preview_params).json()["data"]["items"][0]["trigger_preview"] is None
    task_body_observation.set_task_body_enabled(True)
    task_body_observation.record_task_body("turn", turn, input_text=sample["input_text"], output_text=sample["output_text"])
    task_body_observation.record_task_body("turn", "b" * 32, input_text="另一个群的正文", output_text="不得作为未发送回合正文")
    visible = client.get(base, params=preview_params)
    assert visible.json()["data"]["items"][0]["trigger_preview"]["text"] == sample["input_text"]
    assert visible.json()["data"]["items"][0]["trigger_preview"]["reply_text"] == sample["output_text"]
    assert "另一个群的正文" not in visible.text
    skipped = client.get(base, params={"group_id": 48, "include_content": True})
    assert skipped.json()["data"]["items"][0]["trigger_preview"]["reply_text"] is None
    assert "不得作为未发送回合正文" not in skipped.text
    assert client.get(base, params={"group_id": 47}).json()["data"]["items"][0]["trigger_preview"] is None
    task_body_observation.set_task_body_enabled(False)
    assert client.get(base, params=preview_params).json()["data"]["items"][0]["trigger_preview"] is None
    read_body.reset_mock()
    assert client.get(f"{base}/{turn}", params={"group_id": 48}).status_code == 404
    read_body.assert_not_called()
    read_body.return_value = None
    events = response.json()["data"]["events"]
    assert [e["layer"] for e in events] == ["perception", "decision", "expression", "expression", "execution", "feedback"]
    assert events[2]["requested_model"] == "model-a" and events[2]["reported_model"] is None
    assert events[3]["provider"] == "backup" and events[3]["model"] == "model-b"
    assert events[3]["reported_model"] == "vendor/model-b:actual"
    assert events[-1]["reason"] == "engaged"
    assert client.get(base, params={"state": "failed"}).json()["data"]["total"] == 1
    assert client.get(base, params={"layer": "perception", "reason": "noise"}).json()["data"]["total"] == 1
    assert client.get(base, params={"layer": "decision", "reason": "noise"}).json()["data"]["total"] == 0
    assert client.get(f"{base}/{turn}", params={"group_id": 48}).status_code == 404
    assert client.get(base, params={"limit": 201}).status_code == 422

    from pallas.product.llm import chat_queue
    from types import SimpleNamespace

    monkeypatch.setattr(chat_queue, "_QUEUE", {})
    monkeypatch.setattr(turn_telemetry, "record_turn_event", writer.record)
    monkeypatch.setattr(chat_queue, "_MAX_PENDING_PER_KEY", 2)
    for uid in ("d", "e", "f"):
        chat_queue.stash_pending_chat(9, 47, 7, "补充", turn_id=uid * 32)
    merged = chat_queue.merge_queued_chat(9, 47, 7, "最后一句", turn_id=turn,
                                          cfg=SimpleNamespace(llm_chat_queue_merge=True))
    assert merged.text == "补充\n补充\n最后一句"
    def last(uid):
        return client.get(f"{base}/{uid * 32}", params={"group_id": 47}).json()["data"]["last_event"]

    assert last("d")["reason"] == "queue_overflow"
    assert last("e")["merged_into"] == last("f")["merged_into"] == turn
    chat_queue.stash_pending_chat(9, 47, 7, "过期", turn_id="1"*32)
    monkeypatch.setattr(chat_queue, "_PENDING_TTL_SEC", -1)
    assert not chat_queue.has_pending_chat(9, 47, 7)
    assert last("1")["reason"] == "queue_expired"


def test_offline_latency_report_keeps_missing_fields_unknown() -> None:
    from tools.report_llm_latency import summarize_latency_events

    report = summarize_latency_events(
        [
            {"stage": "submit", "context_assembly_ms": 12},
            {"stage": "provider", "latency_ms": 10},
            {"stage": "provider", "latency_ms": 20},
            {
                "stage": "delivery",
                "decision": "partial",
                "delivery_status": "partial",
                "first_reply_latency_ms": 40,
                "delivery_latency_ms": 8,
                "send_queue_wait_ms": 6,
            },
            {"stage": "delivery", "decision": "silent", "delivery_status": "silent"},
            {"stage": "delivery", "decision": "failed", "delivery_status": "failed", "delivery_latency_ms": 15},
            {"stage": "delivery", "decision": "sent", "delivery_status": "sent", "text": "private"},
        ],
        day_key="2026-10-02",
        source_file_count=2,
    )

    assert report["window"] == {"local_day": "2026-10-02", "source_files": 2}
    assert report["metrics"]["context_assembly_ms"]["sample_count"] == 1
    assert report["metrics"]["provider_request_ms"]["p50_ms"] == 10
    assert report["metrics"]["provider_request_ms"]["p95_ms"] == 20
    assert report["metrics"]["first_effective_reply_ms"]["sample_count"] == 1
    assert report["metrics"]["first_effective_reply_ms"]["unknown_count"] == 3
    assert report["metrics"]["delivery_ms"]["p50_ms"] == 8
    assert report["metrics"]["send_queue_wait_ms"]["sample_count"] == 1
    assert report["metrics"]["send_queue_wait_ms"]["unknown_count"] == 3
    assert report["metrics"]["send_queue_wait_ms"]["p50_ms"] == 6
    assert "capacity" in report["metrics"]["send_queue_wait_ms"]["basis"]
    assert report["delivery_metrics_by_status"]["partial"]["first_effective_reply_ms"]["sample_count"] == 1
    assert report["delivery_metrics_by_status"]["partial"]["send_queue_wait_ms"]["p50_ms"] == 6
    assert report["delivery_metrics_by_status"]["silent"]["first_effective_reply_ms"]["unknown_count"] == 1
    assert report["delivery_metrics_by_status"]["failed"]["delivery_ms"]["p50_ms"] == 15
    assert report["delivery_metrics_by_status"]["sent"]["delivery_ms"]["unknown_count"] == 1
    serialized = json.dumps(report, ensure_ascii=False)
    assert "private" not in serialized
    assert "first_effective_reply_ms" in serialized


def test_offline_latency_report_aggregates_only_known_no_output_shapes() -> None:
    from tools.report_llm_latency import summarize_latency_events

    malicious = "https://private.example/prompt/PRIVATE-CATEGORY-SENTINEL"
    report = summarize_latency_events(
        [
            {
                "stage": "provider",
                "decision": "failed",
                "provider": "cpa",
                "failure_class": "no_output",
                "no_output_shape": "sse_no_usable_output",
            },
            {
                "stage": "provider",
                "decision": "failed",
                "provider": "cpa",
                "failure_class": "no_output",
            },
            {
                "stage": "provider",
                "decision": "failed",
                "provider": "cpa",
                "failure_class": "no_output",
                "no_output_shape": malicious,
            },
            {
                "stage": "provider",
                "decision": "failed",
                "provider": "cpa",
                "failure_class": "unknown",
                "no_output_shape": "json_empty_choices",
            },
        ],
        day_key="2026-10-02",
        source_file_count=1,
    )

    assert report["provider_no_output_shapes"] == {
        "sse_no_usable_output": 1,
        "json_empty_choices": 0,
        "json_no_usable_message": 0,
        "unknown": 2,
    }
    serialized = json.dumps(report)
    assert malicious not in serialized
    assert "PRIVATE-CATEGORY-SENTINEL" not in serialized


def test_latency_report_cli_skips_bad_jsonl_and_never_emits_body(tmp_path, monkeypatch, capsys) -> None:
    from tools.report_llm_latency import main

    day = "2026-10-02"
    event_file = tmp_path / f"turn_events-{day}-test.jsonl"
    event_file.write_text(
        '{"stage":"delivery","delivery_status":"sent","first_reply_latency_ms":17,"text":"private body"}\n{bad json\n',
        encoding="utf-8",
    )
    versioned_root = tmp_path / "v2"
    versioned_root.mkdir()
    (versioned_root / f"turn_events-{day}-v2-worker-1-shard.jsonl").write_text(
        '{"stage":"provider","latency_ms":35,"text":"private second body"}\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "argv", ["report_llm_latency", "--root", str(tmp_path), "--day", day])

    main()

    output = capsys.readouterr().out
    report = json.loads(output)
    assert report["metrics"]["first_effective_reply_ms"]["p50_ms"] == 17
    assert report["metrics"]["provider_request_ms"]["p50_ms"] == 35
    assert report["window"]["source_files"] == 2
    assert report["metrics"]["first_effective_reply_ms"]["unknown_count"] == 0
    assert report["metrics"]["send_queue_wait_ms"]["sample_count"] == 0
    assert report["metrics"]["send_queue_wait_ms"]["unknown_count"] == 1
    assert report["metrics"]["send_queue_wait_ms"]["p50_ms"] is None
    assert "missing" in report["metrics"]["send_queue_wait_ms"]["basis"]
    assert "private body" not in output
    assert "private second body" not in output

@pytest.mark.asyncio
async def test_console_scoped_ids_are_local_authenticated_and_expire(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from packages.pb_webui import extended_common
    from packages.pb_webui.config import Config
    from packages.pb_webui.extended_api import register_extended_api
    from pallas.core.foundation import task_body_observation as body
    from pallas.product.llm.turn_history import query_turns

    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(turn_telemetry, "plugin_data_dir", lambda *a, **kw: tmp_path)
    writer = TurnTelemetryWriter()
    monkeypatch.setattr(turn_telemetry, "_DEFAULT_WRITER", writer)
    now = [1000.0]
    monkeypatch.setattr(body, "time", SimpleNamespace(time=lambda: now[0]))
    ids = {"bot": 938655001, "group": 938655002, "user": 938655003}

    def ingress(turn, scope):
        turn_telemetry.record_turn_event(
            turn_id=turn,
            stage="ingress",
            decision="accepted",
            reason="handler_entered",
            scope=scope,
            text="private content",
        )

    turn, old, conflict, direct = ("a" * 32, "b" * 32, "c" * 32, "d" * 32)
    ingress(turn, ids)
    # Older telemetry without ingress scope metadata must not be reconstructed.
    writer.emit(
        build_turn_event(
            turn_id=old,
            stage="ingress",
            decision="accepted",
            reason="handler_entered",
            scope=ids,
            hash_key=writer.hash_key,
        )
    )
    ingress(conflict, ids)
    turn_telemetry.record_turn_event(turn_id=conflict, stage="delivery", decision="sent", scope={**ids, "group": 12})
    ingress(direct, {**ids, "group": None})
    await asyncio.wrap_future(turn_telemetry._WRITES.submit(lambda: None))
    assert not body.task_body_enabled()
    assert body.read_task_body("turn", turn) is None
    assert body.read_turn_scopes([turn])[turn] == {f"{k}_id": v for k, v in ids.items()}
    assert "bot_id" not in query_turns(turn_id=turn)["items"][0]
    output = "".join(p.read_text() for p in (writer.root / "v2").glob("*.jsonl"))
    assert all(str(value) not in output for value in ids.values())
    assert "private content" not in output

    monkeypatch.setattr(extended_common, "current_http_request", lambda: SimpleNamespace(cookies={}, client=None))
    monkeypatch.setattr(extended_common, "is_console_auth_configured", lambda: True)
    monkeypatch.setattr(
        extended_common, "extract_session_from_request", lambda **kwargs: kwargs["header_token"] == "valid"
    )
    app = FastAPI()
    register_extended_api(
        app, api_base="/pallas/api", plugin_config=Config(pallas_webui_dev_mode=False), enable_runtime_hooks=False
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        url = "/pallas/api/llm/chat-turns"
        auth = {"X-Pallas-Token": "valid"}
        assert (await client.get(url)).status_code == 401
        assert (await client.get(f"{url}/{turn}")).status_code == 401
        listed = (await client.get(url, headers=auth)).json()["data"]["items"]
        rows = {row["turn_id"]: row for row in listed}
        assert rows[turn]["bot_id"] == ids["bot"]
        assert rows[turn]["group_id"] == ids["group"]
        assert rows[turn]["user_id"] == ids["user"]
        assert rows[old]["bot_id"] is None
        assert rows[conflict]["group_id"] is None
        assert rows[direct]["group_id"] is None
        assert rows[direct]["user_id"] == ids["user"]
        assert (await client.get(f"{url}/{turn}", headers=auth, params={"group_id": 12})).status_code == 404
        detail = await client.get(f"{url}/{turn}", headers=auth, params={"bot_id": ids["bot"]})
        assert detail.json()["data"]["user_id"] == ids["user"]
        assert detail.headers["Cache-Control"] == "private, no-store"
        body.set_task_body_enabled(True)
        body.set_task_body_enabled(False)
        assert (await client.get(f"{url}/{turn}", headers=auth)).json()["data"]["user_id"] == ids["user"]
        now[0] += 24 * 3600
        body.cleanup_task_bodies()
        assert (await client.get(f"{url}/{turn}", headers=auth)).json()["data"]["user_id"] is None
        assert body.read_turn_scopes([turn]) == {}
        monkeypatch.setattr(body, "MAX_SCOPE_RECORDS", 1)
        body.record_turn_scope(turn, ids)
        now[0] += 1
        body.record_turn_scope(direct, {**ids, "group": None})
        assert list(body.read_turn_scopes([turn, direct])) == [direct]


def test_turn_history_detail_prefilter_keeps_target_rows_and_truncation(tmp_path) -> None:
    from pallas.product.llm.turn_history import recent_events

    root = tmp_path / "llm_telemetry"
    folder = root / "v2"
    folder.mkdir(parents=True)
    target = "a" * 32
    rows = [
        {
            "turn_id": f"{index:032x}",
            "stage": "delivery",
            "decision": "sent",
            "ts": "2026-12-31T12:00:00+08:00",
            "delivery_status": "sent",
        }
        for index in range(30_000)
    ]
    rows[-2]["turn_id"] = target
    rows[-1]["turn_id"] = target
    path = folder / "turn_events-2026-12-31-v2-test.jsonl"
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")

    all_groups, all_truncated = recent_events(root)
    target_groups, target_truncated = recent_events(root, turn_id=target)

    assert all_truncated is True
    assert target_truncated is True
    assert len(all_groups[target]) == len(target_groups[target]) == 2
    assert set(target_groups) == {target}


def test_turn_history_detail_prefilter_does_not_skip_untruncated_bad_rows(tmp_path) -> None:
    from pallas.product.llm.turn_history import recent_events

    root = tmp_path / "llm_telemetry"
    folder = root / "v2"
    folder.mkdir(parents=True)
    target = "b" * 32
    path = folder / "turn_events-2026-12-31-v2-test.jsonl"
    rows = [
        {"turn_id": target, "stage": "delivery", "decision": "sent", "ts": "2026-12-31T12:00:00+08:00"},
        {"turn_id": "c" * 32, "stage": "delivery", "decision": "sent", "ts": "2026-12-31T12:00:01+08:00"},
    ]
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n{bad json\n", encoding="utf-8")

    groups, truncated = recent_events(root, turn_id=target)

    assert truncated is True
    assert set(groups) == {target, "c" * 32}


def test_turn_history_detail_prefilter_falls_back_for_unicode_escaped_rows(tmp_path) -> None:
    from pallas.product.llm.turn_history import recent_events

    root = tmp_path / "llm_telemetry"
    folder = root / "v2"
    folder.mkdir(parents=True)
    target = "d" * 32
    path = folder / "turn_events-2026-12-31-v2-test.jsonl"
    row = {
        "turn_id": target,
        "stage": "delivery",
        "decision": "sent",
        "ts": "2026-12-31T12:00:00+08:00",
        "scope_hashes": {"bot": "h:秘密"},
    }
    encoded_row = json.dumps(row, ensure_ascii=True).replace(target, r"\u0064" * 32)
    path.write_text(("{}\n" * 800_000) + encoded_row + "\n", encoding="utf-8")

    groups, truncated = recent_events(root, turn_id=target)

    assert truncated is True
    assert groups[target][0]["scope_hashes"] == {"bot": "h:秘密"}


def test_turn_history_scoped_detail_keeps_hmac_key_validation_when_target_missing(tmp_path, monkeypatch) -> None:
    from types import SimpleNamespace

    import pallas.product.llm.turn_history as turn_history

    root = tmp_path / "llm_telemetry"
    folder = root / "v2"
    folder.mkdir(parents=True)
    row = {
        "turn_id": "e" * 32,
        "stage": "delivery",
        "decision": "sent",
        "ts": "2026-12-31T12:00:00+08:00",
    }
    (folder / "turn_events-2026-12-31-v2-test.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
    monkeypatch.setattr(turn_history, "TurnTelemetryWriter", lambda: SimpleNamespace(root=root))

    with pytest.raises(OSError):
        turn_history.query_turns(turn_id="f" * 32, bot_id=123)

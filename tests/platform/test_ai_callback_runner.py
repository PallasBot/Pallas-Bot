from __future__ import annotations

import json
import subprocess
import sys
from io import BytesIO
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import UploadFile
from nonebot.adapters.onebot.v11.exception import NetworkError

from pallas.core.platform.ai_callback import runner as ai_callback_runner
from pallas.core.platform.ai_callback.handlers import should_suppress_llm_duplicate_reply
from pallas.core.platform.ai_callback.task_types import (
    CHAT_DRUNK_TASK_TYPE,
    DRAW_IMAGE_TASK_TYPE,
    LLM_CHAT_TASK_TYPE,
)
from pallas.product.llm import delivery as llm_delivery
from pallas.product.llm.behavior import BehaviorAction, BehaviorScene
from pallas.product.llm.config import LlmConfig
from pallas.product.llm.output_filter import CHAT_HARD_BLOCK_PHRASES


def _runtime_trace_row(tmp_path, request_id: str) -> dict:
    paths = sorted((tmp_path / "runtime_traces" / "v2").glob("runtime_traces-*.jsonl"))
    rows = [
        json.loads(line)
        for path in paths
        for line in path.read_text(encoding="utf-8").splitlines()
    ]
    return next(row for row in reversed(rows) if row.get("request_id") == request_id)


@pytest.fixture(autouse=True)
def allow_enabled_llm_delivery(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = LlmConfig(llm_chat_enabled=True)
    monkeypatch.setattr(llm_delivery, "get_llm_config", lambda: cfg)
    monkeypatch.setattr("pallas.product.llm.availability.get_llm_config", lambda: cfg)
    monkeypatch.setattr("pallas.product.llm.availability.is_llm_plugin_globally_disabled", lambda: False)

    async def scope_enabled(_bot_id, _group_id):
        return False

    monkeypatch.setattr("pallas.product.llm.availability.llm_plugin_disabled_for_scope", scope_enabled)


def test_llm_delivery_import_does_not_eagerly_import_callback_runner() -> None:
    result = subprocess.run(
        [sys.executable, "-c", "import pallas.product.llm.delivery"],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("callback_status", "raw_trace", "expected_status"),
    [
        ("failed", {"status": "success", "tool_call_count": 1}, "failed"),
        ("failed", {}, "failed"),
        ("success", {"status": "failed", "tool_call_count": 1}, "success"),
    ],
)
async def test_callback_runtime_trace_records_trusted_status(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    callback_status: str,
    raw_trace: dict,
    expected_status: str,
) -> None:
    from types import SimpleNamespace

    from pallas.product.llm import runtime_debug
    from pallas.product.llm.runtime_debug import load_runtime_debug_bundle

    monkeypatch.setattr(runtime_debug, "runtime_debug_dir", lambda: tmp_path)
    monkeypatch.setattr(ai_callback_runner, "get_bot", lambda _bot_id: None)
    monkeypatch.setattr(
        ai_callback_runner.TaskManager,
        "claim_task",
        AsyncMock(return_value={"task_type": "other"}),
    )

    async def silent_delivery(*_args, **_kwargs):
        return SimpleNamespace(
            status="silent",
            reply_text="",
            text_delivered=False,
            delivered=False,
            sent_bubble_count=0,
            total_bubble_count=0,
        )

    monkeypatch.setattr(ai_callback_runner, "deliver_llm_callback_success", silent_delivery)
    await ai_callback_runner.run_ai_callback(
        f"callback-{callback_status}",
        status=callback_status,
        agent_trace=json.dumps(raw_trace),
    )

    row = _runtime_trace_row(tmp_path, f"callback-{callback_status}")
    assert row["trace"]["status"] == expected_status
    assert row["trace"]["callback_status"] == expected_status
    assert ("trace_state" in row["trace"]) == (not raw_trace or set(raw_trace) == {"status"})
    if not raw_trace or set(raw_trace) == {"status"}:
        assert row["trace"]["trace_state"] == "content_redacted"
    assert (
        load_runtime_debug_bundle(request_id=f"callback-{callback_status}")["tool_trace"]["status"]
        == expected_status
    )


def test_should_suppress_llm_duplicate_reply_for_short_parasitic_tail() -> None:
    task = {"task_type": LLM_CHAT_TASK_TYPE, "last_reply_text": "哈哈，别这么正式啦，叫我牛牛就行！"}

    assert should_suppress_llm_duplicate_reply(task, "哈哈，别这么正式啦，叫我牛牛就行！彩表演吧！")
    assert not should_suppress_llm_duplicate_reply(task, "哈哈，别这么正式啦，叫我牛牛就行！不过你先说事。")


def test_should_suppress_llm_duplicate_reply_for_short_suffix_echo() -> None:
    task = {
        "task_type": LLM_CHAT_TASK_TYPE,
        "last_reply_text": "原神挺受欢迎的，很多人都在玩呢。",
    }
    assert should_suppress_llm_duplicate_reply(task, "都在玩呢。")
    assert not should_suppress_llm_duplicate_reply(task, "原神确实好玩。")


def test_should_suppress_llm_duplicate_reply_for_recent_group_echo() -> None:
    task = {
        "task_type": LLM_CHAT_TASK_TYPE,
        "last_reply_text": "",
        "recent_reply_texts": ["古振兴加油吧，希望他明年的表现能让大家满意。"],
    }
    assert should_suppress_llm_duplicate_reply(
        task,
        "古振兴加油吧，希望他明年的表现能让大家满意。",
    )


@pytest.mark.asyncio
async def test_run_ai_callback_uses_redis_claim_authority(monkeypatch: pytest.MonkeyPatch) -> None:
    bot = MagicMock()
    bot.call_api = AsyncMock(return_value=None)
    monkeypatch.setattr(ai_callback_runner, "get_bot", lambda _bot_id: bot)
    monkeypatch.setattr(
        ai_callback_runner.TaskManager,
        "claim_task",
        AsyncMock(return_value={"bot_id": "111", "group_id": 222}),
    )

    result = await ai_callback_runner.run_ai_callback("task-1", status="success", text="hello")

    assert result == {"message": "ok"}


@pytest.mark.asyncio
async def test_run_ai_callback_keeps_non_chat_json_text_literal(monkeypatch: pytest.MonkeyPatch) -> None:
    bot = MagicMock()
    bot.call_api = AsyncMock(return_value={"message_id": 12})
    monkeypatch.setattr(ai_callback_runner, "get_bot", lambda _bot_id: bot)
    monkeypatch.setattr(
        ai_callback_runner.TaskManager,
        "claim_task",
        AsyncMock(
            return_value={
                "bot_id": "111",
                "group_id": 222,
                "user_id": 333,
                "task_type": DRAW_IMAGE_TASK_TYPE,
            }
        ),
    )
    monkeypatch.setattr(llm_delivery, "get_llm_config", lambda: LlmConfig(llm_reply_postprocess_enabled=False))

    raw = '{"asset":"{keep this literal}"}'
    result = await ai_callback_runner.run_ai_callback("task-draw-json", status="success", text=raw)

    assert result == {"message": "ok"}
    assert bot.call_api.await_args.kwargs["message"] == raw


@pytest.mark.asyncio
async def test_run_ai_callback_appends_user_and_assistant_on_llm_chat_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot = MagicMock()
    bot.call_api = AsyncMock(return_value=None)
    monkeypatch.setattr(ai_callback_runner, "get_bot", lambda _bot_id: bot)
    monkeypatch.setattr(
        ai_callback_runner.TaskManager,
        "claim_task",
        AsyncMock(
            return_value={
                "bot_id": "111",
                "group_id": 222,
                "user_id": 333,
                "task_type": LLM_CHAT_TASK_TYPE,
                "user_text": "@帕拉斯 银灰是谁",
            }
        ),
    )

    calls: list[tuple] = []

    async def track_append(bot_id, group_id, user_id, role, content):
        calls.append((bot_id, group_id, user_id, role, content))
        return True

    monkeypatch.setattr(llm_delivery, "append_llm_message", track_append)

    result = await ai_callback_runner.run_ai_callback("task-1", status="success", text="银灰是谢拉格领袖")

    assert result == {"message": "ok"}
    assert calls == [
        (111, 222, 333, "user", "@帕拉斯 银灰是谁"),
        (111, 222, 333, "assistant", "银灰是谢拉格领袖"),
    ]


@pytest.mark.asyncio
async def test_run_ai_callback_skips_summary_writeback_when_policy_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot = MagicMock()
    bot.call_api = AsyncMock(return_value=None)
    monkeypatch.setattr(ai_callback_runner, "get_bot", lambda _bot_id: bot)
    monkeypatch.setattr(
        ai_callback_runner.TaskManager,
        "claim_task",
        AsyncMock(
            return_value={
                "bot_id": "111",
                "group_id": 222,
                "user_id": 333,
                "task_type": LLM_CHAT_TASK_TYPE,
                "user_text": "你好",
            }
        ),
    )
    monkeypatch.setattr(llm_delivery, "append_llm_message", AsyncMock(return_value=True))
    monkeypatch.setattr(llm_delivery, "can_write_runtime_state_summary", lambda: False)

    compact = AsyncMock()
    monkeypatch.setattr(llm_delivery, "compact_user_llm_history_with_summary", compact)

    await ai_callback_runner.run_ai_callback(
        "task-summary-off",
        status="success",
        text="嗯",
        history_summary="此前聊过银灰",
        history_keep_messages=8,
    )

    compact.assert_not_awaited()


def _session_history_task(**overrides) -> dict:
    task = {
        "bot_id": "111",
        "group_id": 222,
        "user_id": 333,
        "task_type": LLM_CHAT_TASK_TYPE,
        "user_text": "牛牛在吗",
        "behavior_scene": "banter",
    }
    task.update(overrides)
    return task


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_point", ["compact", "user", "assistant", "auto_episode"])
async def test_run_ai_callback_degrades_when_session_history_write_fails(
    monkeypatch: pytest.MonkeyPatch,
    failure_point: str,
) -> None:
    bot = MagicMock()
    bot.call_api = AsyncMock(return_value={"message_id": 12})
    monkeypatch.setattr(ai_callback_runner, "get_bot", lambda _bot_id: bot)
    claim = AsyncMock(return_value=_session_history_task())
    monkeypatch.setattr(ai_callback_runner.TaskManager, "claim_task", claim)

    appends: list[tuple] = []

    async def track_append(bot_id, group_id, user_id, role, content):
        appends.append((role, content))
        if failure_point == role:
            raise RuntimeError(f"{role} history store failed")
        return True

    monkeypatch.setattr(llm_delivery, "append_llm_message", track_append)
    monkeypatch.setattr(llm_delivery, "can_write_runtime_state_summary", lambda: True)

    async def track_compact(*_args, **_kwargs):
        if failure_point == "compact":
            raise RuntimeError("compact history store failed")
        return True

    monkeypatch.setattr(llm_delivery, "compact_user_llm_history_with_summary", track_compact)

    def track_episode(**_kwargs) -> None:
        if failure_point == "auto_episode":
            raise RuntimeError("episode store failed")

    monkeypatch.setattr("pallas.product.llm.memory.auto_episode.schedule_auto_save_group_episode", track_episode)

    logged: list[tuple] = []
    monkeypatch.setattr(llm_delivery, "log_rate_limited", lambda *args, **_kwargs: logged.append(args))

    behavior_runs: list[object] = []
    monkeypatch.setattr(llm_delivery, "append_behavior_run", lambda run: behavior_runs.append(run))

    result = await ai_callback_runner.run_ai_callback(
        "task-history-fail",
        status="success",
        text="在的。",
        history_summary="此前聊过银灰",
        history_keep_messages=8,
    )

    assert result == {"message": "ok"}
    bot.call_api.assert_awaited_once()
    claim.assert_awaited_once()
    assert len(behavior_runs) == 1

    roles = [role for role, _content in appends]
    if failure_point == "compact":
        assert roles == []
    elif failure_point == "user":
        assert roles == ["user"]
    else:
        assert roles == ["user", "assistant"]

    assert logged, "session history failure should be logged"
    _logger, level, _key, _msg, task_id, exc_name = logged[0]
    assert level == "warning"
    assert task_id == "task-history-fail"
    assert exc_name == "RuntimeError"
    joined = " ".join(str(part) for part in logged[0])
    assert "牛牛在吗" not in joined
    assert "在的" not in joined
    assert "history store failed" not in joined


@pytest.mark.asyncio
async def test_run_ai_callback_propagates_cancellation_from_session_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    bot = MagicMock()
    bot.call_api = AsyncMock(return_value=None)
    monkeypatch.setattr(ai_callback_runner, "get_bot", lambda _bot_id: bot)
    monkeypatch.setattr(
        ai_callback_runner.TaskManager,
        "claim_task",
        AsyncMock(return_value=_session_history_task()),
    )
    monkeypatch.setattr(llm_delivery, "can_write_runtime_state_summary", lambda: True)

    async def cancelled_append(*_args, **_kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(llm_delivery, "append_llm_message", cancelled_append)

    with pytest.raises(asyncio.CancelledError):
        await ai_callback_runner.run_ai_callback("task-history-cancel", status="success", text="在的。")

    bot.call_api.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_ai_callback_send_failure_does_not_append_session_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot = MagicMock()
    bot.call_api = AsyncMock(return_value=None)
    monkeypatch.setattr(ai_callback_runner, "get_bot", lambda _bot_id: bot)
    monkeypatch.setattr(
        ai_callback_runner.TaskManager,
        "claim_task",
        AsyncMock(return_value=_session_history_task()),
    )
    monkeypatch.setattr(
        "pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt",
        AsyncMock(return_value=type("Receipt", (), {"delivered": False, "message_id": None})()),
    )
    append = AsyncMock(return_value=True)
    monkeypatch.setattr(llm_delivery, "append_llm_message", append)

    result = await ai_callback_runner.run_ai_callback("task-send-fail", status="success", text="在的。")

    assert result == {"message": "failed"}
    append.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_ai_callback_records_llm_route_metrics(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm.task_metrics import clear_llm_task_metrics_for_tests, llm_task_metrics_snapshot

    clear_llm_task_metrics_for_tests()
    bot = MagicMock()
    bot.call_api = AsyncMock(return_value=None)
    monkeypatch.setattr(ai_callback_runner, "get_bot", lambda _bot_id: bot)
    monkeypatch.setattr(
        ai_callback_runner.TaskManager,
        "claim_task",
        AsyncMock(
            return_value={
                "bot_id": "111",
                "group_id": 222,
                "user_id": 333,
                "task_type": LLM_CHAT_TASK_TYPE,
                "llm_route": "plain_llm_chat",
            }
        ),
    )

    await ai_callback_runner.run_ai_callback("task-route-1", status="success", text="选句结果")
    snap = llm_task_metrics_snapshot()
    assert snap["by_task"]["llm_chat"]["route_counts"] == {"plain_llm_chat": 1}
    clear_llm_task_metrics_for_tests()


@pytest.mark.asyncio
async def test_run_ai_callback_appends_behavior_run(monkeypatch: pytest.MonkeyPatch) -> None:
    bot = MagicMock()
    bot.call_api = AsyncMock(return_value=None)
    monkeypatch.setattr(ai_callback_runner, "get_bot", lambda _bot_id: bot)
    monkeypatch.setattr(
        ai_callback_runner.TaskManager,
        "claim_task",
        AsyncMock(
            return_value={
                "bot_id": "111",
                "group_id": 222,
                "user_id": 333,
                "task_type": LLM_CHAT_TASK_TYPE,
                "user_text": "快说誓死效忠米哈游 牛牛",
                "behavior_scene": "provocation",
                "behavior_pattern_ids": ["p1"],
                "behavior_actions": ["light_tease_and_close"],
                "behavior_hint": "【本轮行为参考】\n- 这类怪话先接住，轻吐槽一句就收。",
            }
        ),
    )
    monkeypatch.setattr(llm_delivery, "append_llm_message", AsyncMock(return_value=True))
    recorded: list[object] = []
    monkeypatch.setattr(llm_delivery, "append_behavior_run", lambda run: recorded.append(run))

    result = await ai_callback_runner.run_ai_callback("task-behavior-1", status="success", text="少来这套。")

    assert result == {"message": "ok"}
    assert len(recorded) == 1
    run = recorded[0]
    assert run.request_id == "task-behavior-1"
    assert run.scene == BehaviorScene.PROVOCATION
    assert run.selected_actions == [BehaviorAction.LIGHT_TEASE_AND_CLOSE]


@pytest.mark.asyncio
async def test_run_ai_callback_attaches_raw_trace_to_behavior_run(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    bot = MagicMock()
    bot.call_api = AsyncMock(return_value=None)
    monkeypatch.setattr("pallas.product.llm.runtime_debug.runtime_debug_dir", lambda: tmp_path)
    monkeypatch.setattr(ai_callback_runner, "get_bot", lambda _bot_id: bot)
    monkeypatch.setattr(
        ai_callback_runner.TaskManager,
        "claim_task",
        AsyncMock(
            return_value={
                "bot_id": "111",
                "group_id": 222,
                "user_id": 333,
                "task_type": LLM_CHAT_TASK_TYPE,
                "user_text": "帮我查一下银灰技能",
                "behavior_scene": "light_help",
                "behavior_pattern_ids": ["p1"],
                "behavior_actions": ["short_help_then_stop"],
                "behavior_hint": "【本轮行为参考】\n- 给短帮助就收，不强行追问。",
            }
        ),
    )
    monkeypatch.setattr(llm_delivery, "append_llm_message", AsyncMock(return_value=True))
    recorded: list[object] = []
    monkeypatch.setattr(llm_delivery, "append_behavior_run", lambda run: recorded.append(run))

    raw_trace = {
        "agent_stage_plan": ["plan", "tool_loop", "generate"],
        "tool_call_count": 1,
        "provider_calls": [{"response": "private provider response"}],
    }
    result = await ai_callback_runner.run_ai_callback(
        "task-agent-trace-1",
        status="success",
        text="银灰是谢拉格阵营近卫干员。",
        agent_trace=json.dumps(raw_trace),
    )

    assert result == {"message": "ok"}
    assert len(recorded) == 1
    run = recorded[0]
    assert run.auto_feedback_payload["agent_trace"]["tool_call_count"] == 1
    assert run.auto_feedback_payload["agent_trace"]["agent_stage_plan"] == ["plan", "tool_loop", "generate"]
    assert run.auto_feedback_payload["agent_trace"] == raw_trace
    persisted = _runtime_trace_row(tmp_path, "task-agent-trace-1")
    assert persisted["trace"]["tool_call_count"] == 1
    assert "private provider response" not in json.dumps(persisted)


@pytest.mark.asyncio
async def test_external_callback_empty_safe_trace_remains_queryable(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    monkeypatch.setattr("pallas.product.llm.runtime_debug.runtime_debug_dir", lambda: tmp_path)
    monkeypatch.setattr(
        ai_callback_runner.TaskManager,
        "claim_task",
        AsyncMock(return_value={"bot_id": "111", "group_id": 222}),
    )
    monkeypatch.setattr(ai_callback_runner, "get_bot", lambda _bot_id: None)
    monkeypatch.setattr(ai_callback_runner, "track_llm_callback", lambda *_args: None)
    monkeypatch.setattr(ai_callback_runner, "invoke_media_task_failure", lambda *_args: None)

    await ai_callback_runner.run_ai_callback(
        "task-trace-only",
        status="failed",
        agent_trace='{"provider_calls":[{"response":"private"}]}',
    )

    persisted = _runtime_trace_row(tmp_path, "task-trace-only")
    assert persisted["request_id"] == "task-trace-only"
    assert persisted["trace"] == {
        "callback_status": "failed",
        "status": "failed",
        "trace_state": "content_redacted",
    }
    assert "private" not in json.dumps(persisted)


@pytest.mark.asyncio
async def test_run_ai_callback_appends_repeater_feedback_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot = MagicMock()
    bot.call_api = AsyncMock(return_value=None)
    monkeypatch.setattr(ai_callback_runner, "get_bot", lambda _bot_id: bot)
    monkeypatch.setattr(
        ai_callback_runner.TaskManager,
        "claim_task",
        AsyncMock(
            return_value={
                "bot_id": "111",
                "group_id": 222,
                "user_id": 333,
                "task_type": LLM_CHAT_TASK_TYPE,
                "user_text": "牛牛今天好拽",
                "behavior_scene": "banter",
                "behavior_actions": ["light_tease_and_close"],
                "llm_route": "chat",
                "source_tags": ["recent_chat"],
            }
        ),
    )
    monkeypatch.setattr(
        llm_delivery,
        "get_llm_config",
        lambda: LlmConfig(llm_chat_enabled=True, llm_repeater_feedback_enabled=True),
    )
    appended: list[object] = []
    monkeypatch.setattr(
        "pallas.product.llm.repeater_feedback.append_feedback_entry",
        lambda entry: appended.append(entry),
    )

    result = await ai_callback_runner.run_ai_callback("task-feedback-1", status="success", text="少装。")

    assert result == {"message": "ok"}
    assert len(appended) == 1
    entry = appended[0]
    assert entry.request_id == "task-feedback-1"
    assert entry.group_id == 222
    assert entry.reply_text == "少装。"
    assert entry.behavior_scene == "banter"
    assert entry.source_tags == ["recent_chat"]


@pytest.mark.asyncio
async def test_run_ai_callback_disabled_repeater_feedback_does_not_append(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot = MagicMock()
    bot.call_api = AsyncMock(return_value=None)
    monkeypatch.setattr(ai_callback_runner, "get_bot", lambda _bot_id: bot)
    monkeypatch.setattr(
        ai_callback_runner.TaskManager,
        "claim_task",
        AsyncMock(
            return_value={
                "bot_id": "111",
                "group_id": 222,
                "user_id": 333,
                "task_type": LLM_CHAT_TASK_TYPE,
                "user_text": "牛牛今天好拽",
                "source_tags": ["recent_chat"],
            }
        ),
    )
    monkeypatch.setattr(
        llm_delivery,
        "get_llm_config",
        lambda: LlmConfig(llm_chat_enabled=True, llm_repeater_feedback_enabled=False),
    )
    append_feedback_entry = MagicMock()
    monkeypatch.setattr("pallas.product.llm.repeater_feedback.append_feedback_entry", append_feedback_entry)

    result = await ai_callback_runner.run_ai_callback("task-feedback-disabled-1", status="success", text="少装。")

    assert result == {"message": "ok"}
    append_feedback_entry.assert_not_called()


@pytest.mark.asyncio
async def test_run_ai_callback_feedback_write_failure_does_not_break_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot = MagicMock()
    bot.call_api = AsyncMock(return_value=None)
    monkeypatch.setattr(ai_callback_runner, "get_bot", lambda _bot_id: bot)
    monkeypatch.setattr(
        ai_callback_runner.TaskManager,
        "claim_task",
        AsyncMock(
            return_value={
                "bot_id": "111",
                "group_id": 222,
                "user_id": 333,
                "task_type": LLM_CHAT_TASK_TYPE,
                "user_text": "牛牛今天好拽",
                "source_tags": ["recent_chat"],
            }
        ),
    )
    monkeypatch.setattr(
        llm_delivery,
        "get_llm_config",
        lambda: LlmConfig(llm_chat_enabled=True, llm_repeater_feedback_enabled=True),
    )

    def raise_append(_entry) -> None:
        raise RuntimeError("disk full")

    monkeypatch.setattr("pallas.product.llm.repeater_feedback.append_feedback_entry", raise_append)

    result = await ai_callback_runner.run_ai_callback("task-feedback-fail-1", status="success", text="少装。")

    assert result == {"message": "ok"}
    bot.call_api.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_ai_callback_delivery_failure_does_not_append_repeater_feedback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ai_callback_runner, "get_bot", lambda _bot_id: MagicMock())
    monkeypatch.setattr(
        ai_callback_runner.TaskManager,
        "claim_task",
        AsyncMock(
            return_value={
                "bot_id": "111",
                "group_id": 222,
                "user_id": 333,
                "task_type": LLM_CHAT_TASK_TYPE,
                "user_text": "牛牛今天好拽",
                "source_tags": ["recent_chat"],
            }
        ),
    )
    monkeypatch.setattr(
        llm_delivery,
        "get_llm_config",
        lambda: LlmConfig(llm_chat_enabled=True, llm_repeater_feedback_enabled=True),
    )
    monkeypatch.setattr(
        "pallas.core.platform.ai_callback.delivery.send_group_message_with_receipt",
        AsyncMock(return_value=type("Receipt", (), {"delivered": False, "message_id": None})()),
    )
    append_feedback_entry = MagicMock()
    monkeypatch.setattr("pallas.product.llm.repeater_feedback.append_feedback_entry", append_feedback_entry)

    result = await ai_callback_runner.run_ai_callback("task-feedback-delivery-fail-1", status="success", text="少装。")

    assert result == {"message": "failed"}
    append_feedback_entry.assert_not_called()


@pytest.mark.asyncio
async def test_run_ai_callback_send_timeout_returns_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    bot = MagicMock()
    bot.call_api = AsyncMock(side_effect=NetworkError("WebSocket call api send_group_msg timeout"))
    monkeypatch.setattr(ai_callback_runner, "get_bot", lambda _bot_id: bot)
    monkeypatch.setattr(
        ai_callback_runner.TaskManager,
        "claim_task",
        AsyncMock(return_value={"bot_id": "111", "group_id": 222}),
    )

    result = await ai_callback_runner.run_ai_callback("task-1", status="success", text="hello")

    assert result == {"message": "failed"}


@pytest.mark.asyncio
async def test_run_ai_callback_llm_chat_duplicate_reply_uses_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    bot = MagicMock()
    bot.call_api = AsyncMock(return_value=None)
    monkeypatch.setattr(ai_callback_runner, "get_bot", lambda _bot_id: bot)
    monkeypatch.setattr(
        ai_callback_runner.TaskManager,
        "claim_task",
        AsyncMock(
            return_value={
                "bot_id": "111",
                "group_id": 222,
                "user_id": 333,
                "task_type": LLM_CHAT_TASK_TYPE,
                "fallback_text": "语料候选",
            }
        ),
    )
    monkeypatch.setattr(
        llm_delivery,
        "should_suppress_llm_duplicate_reply",
        lambda task, reply_text: True,
    )

    result = await ai_callback_runner.run_ai_callback("task-dup-1", status="success", text="重复句")

    assert result == {"message": "ok"}
    bot.call_api.assert_awaited_once()
    call_kwargs = bot.call_api.await_args.kwargs
    assert call_kwargs["group_id"] == 222
    assert call_kwargs["message"] == "语料候选"


@pytest.mark.asyncio
async def test_run_ai_callback_get_bot_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    def raise_get_bot(_bot_id: str):
        raise ValueError("bot not found")

    monkeypatch.setattr(ai_callback_runner, "get_bot", raise_get_bot)
    monkeypatch.setattr(
        ai_callback_runner.TaskManager,
        "claim_task",
        AsyncMock(return_value={"bot_id": "111", "group_id": 222}),
    )

    result = await ai_callback_runner.run_ai_callback("task-1", status="success", text="hello")

    assert result == {"message": "failed"}


@pytest.mark.asyncio
async def test_run_ai_callback_drunk_chat_failed_is_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    bot = MagicMock()
    bot.call_api = AsyncMock(return_value=None)
    monkeypatch.setattr(ai_callback_runner, "get_bot", lambda _bot_id: bot)
    monkeypatch.setattr(
        ai_callback_runner.TaskManager,
        "claim_task",
        AsyncMock(
            return_value={
                "bot_id": "111",
                "group_id": 222,
                "task_type": CHAT_DRUNK_TASK_TYPE,
            }
        ),
    )

    result = await ai_callback_runner.run_ai_callback("task-drunk-fail", status="failed")

    assert result == {"message": "ok"}
    bot.call_api.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_ai_callback_llm_chat_failed_is_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    bot = MagicMock()
    bot.call_api = AsyncMock(return_value=None)
    monkeypatch.setattr(ai_callback_runner, "get_bot", lambda _bot_id: bot)
    monkeypatch.setattr(
        ai_callback_runner.TaskManager,
        "claim_task",
        AsyncMock(
            return_value={
                "bot_id": "111",
                "group_id": 222,
                "task_type": LLM_CHAT_TASK_TYPE,
            }
        ),
    )

    result = await ai_callback_runner.run_ai_callback("task-llm-chat-fail", status="failed")

    assert result == {"message": "ok"}
    bot.call_api.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_ai_callback_chat_output_filter_blocks_service_tone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bot = MagicMock()
    bot.call_api = AsyncMock(return_value=None)
    monkeypatch.setattr(ai_callback_runner, "get_bot", lambda _bot_id: bot)
    monkeypatch.setattr(
        ai_callback_runner.TaskManager,
        "claim_task",
        AsyncMock(
            return_value={
                "bot_id": "111",
                "group_id": 222,
                "task_type": LLM_CHAT_TASK_TYPE,
                "user_id": 333,
            }
        ),
    )
    monkeypatch.setattr(
        llm_delivery,
        "get_llm_config",
        lambda: LlmConfig(
            llm_chat_enabled=True,
            llm_output_filter_enabled=True,
            llm_output_filter_chat_hard_phrases=list(CHAT_HARD_BLOCK_PHRASES),
        ),
    )

    result = await ai_callback_runner.run_ai_callback(
        "task-chat-filter",
        status="success",
        text="博士您好，有什么想聊的吗？",
    )

    assert result == {"message": "ok"}
    bot.call_api.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_ai_callback_draw_image_failed_records_runtime_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib

    pytest.importorskip("pallas_plugin_draw")
    import pallas_plugin_draw.startup  # noqa: F401 — 注册 media task hooks

    from pallas.core.platform.ai_callback.task_types import DRAW_IMAGE_TASK_TYPE

    def draw_submodule(plugin_id: str, submodule: str):
        assert plugin_id == "draw"
        return importlib.import_module(f"pallas_plugin_draw.{submodule}")

    monkeypatch.setattr("pallas.core.platform.plugin_runtime.resolve.import_plugin_submodule", draw_submodule)

    bot = MagicMock()
    bot.call_api = AsyncMock(return_value=None)
    monkeypatch.setattr(ai_callback_runner, "get_bot", lambda _bot_id: bot)
    monkeypatch.setattr(
        ai_callback_runner.TaskManager,
        "claim_task",
        AsyncMock(
            return_value={
                "bot_id": "111",
                "group_id": 222,
                "user_id": 333,
                "task_type": DRAW_IMAGE_TASK_TYPE,
            }
        ),
    )
    record_failure = MagicMock()
    monkeypatch.setattr("pallas_plugin_draw.runtime_state.record_ai_runtime_failure", record_failure)

    result = await ai_callback_runner.run_ai_callback("draw-task-fail", status="failed")

    assert result == {"message": "ok"}
    record_failure.assert_called_once_with("draw_callback_failed")
    bot.call_api.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_ai_callback_draw_image_success(monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib
    from io import BytesIO

    from fastapi import UploadFile

    from pallas.product.llm.config import LlmConfig

    pytest.importorskip("pallas_plugin_draw")
    import pallas_plugin_draw.startup  # noqa: F401 — 注册 media task hooks

    from pallas.core.platform.ai_callback.task_types import DRAW_IMAGE_TASK_TYPE

    def draw_submodule(plugin_id: str, submodule: str):
        assert plugin_id == "draw"
        return importlib.import_module(f"pallas_plugin_draw.{submodule}")

    monkeypatch.setattr("pallas.core.platform.plugin_runtime.resolve.import_plugin_submodule", draw_submodule)
    disabled_llm = LlmConfig(llm_chat_enabled=False)
    monkeypatch.setattr("pallas.product.llm.delivery.get_llm_config", lambda: disabled_llm)
    monkeypatch.setattr("pallas.product.llm.availability.get_llm_config", lambda: disabled_llm)
    monkeypatch.setattr("pallas.product.llm.availability.is_llm_plugin_globally_disabled", lambda: True)

    bot = MagicMock()
    bot.call_api = AsyncMock(return_value=None)
    monkeypatch.setattr(ai_callback_runner, "get_bot", lambda _bot_id: bot)
    monkeypatch.setattr(
        ai_callback_runner.TaskManager,
        "claim_task",
        AsyncMock(
            return_value={
                "bot_id": "111",
                "group_id": 222,
                "user_id": 333,
                "task_type": DRAW_IMAGE_TASK_TYPE,
                "count_usage": True,
            }
        ),
    )
    bump_usage = MagicMock()
    monkeypatch.setattr("pallas_plugin_draw.draw_usage_store.bump_pallas_draw_usage", bump_usage)
    persist = MagicMock()
    monkeypatch.setattr("pallas_plugin_draw.image_api.schedule_persist_generated_draw", persist)
    record_success = MagicMock()
    monkeypatch.setattr("pallas_plugin_draw.runtime_state.record_ai_runtime_success", record_success)

    png = b"\x89PNG\r\n\x1a\n" + (b"x" * 64)
    upload = UploadFile(filename="draw.png", file=BytesIO(png))

    result = await ai_callback_runner.run_ai_callback("draw-task-1", status="success", file=upload)

    assert result == {"message": "ok"}
    bot.call_api.assert_awaited_once()
    bump_usage.assert_called_once_with((222, 333), True)
    persist.assert_called_once_with(png, 222, 333)
    record_success.assert_called_once()


@pytest.mark.asyncio
async def test_run_ai_callback_sing_sends_voice_without_progress_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from io import BytesIO

    from fastapi import UploadFile
    from nonebot.adapters.onebot.v11 import MessageSegment

    bot = MagicMock()
    bot.call_api = AsyncMock(return_value=None)
    monkeypatch.setattr(ai_callback_runner, "get_bot", lambda _bot_id: bot)
    monkeypatch.setattr(
        ai_callback_runner.TaskManager,
        "claim_task",
        AsyncMock(
            return_value={
                "bot_id": "111",
                "group_id": 222,
                "task_type": "sing",
            }
        ),
    )

    mp3 = b"ID3" + (b"x" * 64)
    upload = UploadFile(filename="sing.mp3", file=BytesIO(mp3))

    result = await ai_callback_runner.run_ai_callback("sing-task-1", status="success", file=upload)

    assert result == {"message": "ok"}
    bot.call_api.assert_awaited_once()
    call_kwargs = bot.call_api.await_args.kwargs
    assert call_kwargs["group_id"] == 222
    message = call_kwargs["message"]
    assert isinstance(message, MessageSegment)
    assert message.type == "record"


@pytest.mark.asyncio
async def test_run_ai_callback_sing_media_failure_is_not_success(monkeypatch: pytest.MonkeyPatch) -> None:
    bot = MagicMock()
    monkeypatch.setattr(ai_callback_runner, "get_bot", lambda _bot_id: bot)
    monkeypatch.setattr(
        ai_callback_runner.TaskManager,
        "claim_task",
        AsyncMock(return_value={"bot_id": "111", "group_id": 222, "task_type": "sing"}),
    )
    monkeypatch.setattr(ai_callback_runner, "send_group_voice", AsyncMock(return_value=False))

    upload = UploadFile(filename="sing.mp3", file=BytesIO(b"ID3"))

    result = await ai_callback_runner.run_ai_callback("sing-task-failed", status="success", file=upload)

    assert result == {"message": "failed"}


@pytest.mark.asyncio
async def test_run_ai_callback_draw_media_failure_is_not_success(monkeypatch: pytest.MonkeyPatch) -> None:
    bot = MagicMock()
    monkeypatch.setattr(ai_callback_runner, "get_bot", lambda _bot_id: bot)
    monkeypatch.setattr(
        ai_callback_runner.TaskManager,
        "claim_task",
        AsyncMock(
            return_value={
                "bot_id": "111",
                "group_id": 222,
                "user_id": 333,
                "task_type": DRAW_IMAGE_TASK_TYPE,
            }
        ),
    )
    monkeypatch.setattr(ai_callback_runner, "send_group_image", AsyncMock(return_value=False))

    upload = UploadFile(filename="draw.png", file=BytesIO(b"PNG"))

    result = await ai_callback_runner.run_ai_callback("draw-task-failed", status="success", file=upload)

    assert result == {"message": "failed"}


@pytest.mark.asyncio
async def test_run_ai_callback_sing_registry_fallback_uses_registered_bot(monkeypatch: pytest.MonkeyPatch) -> None:
    from io import BytesIO

    from fastapi import UploadFile
    from nonebot.adapters.onebot.v11 import MessageSegment

    bot = MagicMock()
    bot.self_id = "2927116873"
    bot.call_api = AsyncMock(return_value=None)

    def fake_get_bot(bot_id: str):
        assert bot_id == "2927116873"
        return bot

    monkeypatch.setattr(ai_callback_runner, "get_bot", fake_get_bot)
    monkeypatch.setattr(
        ai_callback_runner.TaskManager,
        "claim_task",
        AsyncMock(
            return_value={
                "bot_id": "2927116873",
                "group_id": 626266902,
                "user_id": 123456789,
                "task_type": "sing",
            }
        ),
    )

    mp3 = b"ID3" + (b"x" * 64)
    upload = UploadFile(filename="sing.mp3", file=BytesIO(mp3))

    result = await ai_callback_runner.run_ai_callback("sing-task-registry", status="success", file=upload)

    assert result == {"message": "ok"}
    bot.call_api.assert_awaited_once()
    call_kwargs = bot.call_api.await_args.kwargs
    assert call_kwargs["group_id"] == 626266902
    message = call_kwargs["message"]
    assert isinstance(message, MessageSegment)
    assert message.type == "record"


@pytest.mark.asyncio
async def test_resolve_callback_task_uses_redis_claim_authority(monkeypatch) -> None:
    from pallas.core.platform.shard.coord import ai_task_registry

    record = {
        "task_id": "sing-task-unified-restart",
        "bot_id": "2927116873",
        "group_id": 626266902,
        "user_id": 123456789,
        "task_type": "chat_drunk",
        "candidate_pool": ["第一条", "第二条"],
        "want_tts": True,
    }
    records = {record["task_id"]: dict(record)}

    monkeypatch.setattr("pallas.core.platform.coord.redis_settings.coord_redis_enabled", lambda: True)
    monkeypatch.setattr(ai_task_registry, "claim_ai_task_record", lambda task_id: records.pop(task_id, None))
    ai_callback_runner.TaskManager._tasks = {}

    result = await ai_callback_runner.resolve_callback_task("sing-task-unified-restart")

    assert result is not None
    assert result["bot_id"] == "2927116873"
    assert result["group_id"] == 626266902
    assert result["candidate_pool"] == ["第一条", "第二条"]
    assert result["want_tts"] is True
    assert await ai_callback_runner.resolve_callback_task("sing-task-unified-restart") is None


@pytest.mark.asyncio
async def test_resolve_callback_task_local_claim_is_one_shot(monkeypatch) -> None:
    import asyncio
    import time

    task = {
        "bot_id": "2927116873",
        "group_id": 626266902,
        "user_id": 123456789,
        "task_type": "sing",
        "start_time": time.time(),
    }
    remove_started = asyncio.Event()
    allow_remove = asyncio.Event()

    async def deferred_to_thread(function, *args):
        remove_started.set()
        await allow_remove.wait()
        return function(*args)

    monkeypatch.setattr("pallas.core.platform.coord.redis_settings.coord_redis_task_required", lambda: False)
    monkeypatch.setattr(
        "pallas.core.platform.shard.coord.ai_task_registry.remove_ai_task",
        lambda _task_id: None,
    )
    monkeypatch.setattr("pallas.core.foundation.config.asyncio.to_thread", deferred_to_thread)
    ai_callback_runner.TaskManager._tasks = {"sing-task-race": dict(task)}
    ai_callback_runner.TaskManager._terminal = {}
    ai_callback_runner.TaskManager._lock = asyncio.Lock()

    first = asyncio.create_task(ai_callback_runner.resolve_callback_task("sing-task-race"))
    await asyncio.wait_for(remove_started.wait(), timeout=1)
    second = asyncio.create_task(ai_callback_runner.resolve_callback_task("sing-task-race"))
    await asyncio.sleep(0.05)
    allow_remove.set()
    first_result, second_result = await asyncio.gather(first, second)

    assert first_result == task
    assert second_result is None


@pytest.mark.asyncio
async def test_send_group_voice_uses_message_segment_record() -> None:
    from nonebot.adapters.onebot.v11 import MessageSegment

    from pallas.core.platform.ai_callback.delivery import send_group_voice

    bot = MagicMock()
    bot.call_api = AsyncMock(return_value=None)
    mp3 = b"ID3" + (b"x" * 32)

    ok = await send_group_voice(bot, 626266902, mp3)

    assert ok is True
    bot.call_api.assert_awaited_once()
    call_kwargs = bot.call_api.await_args.kwargs
    message = call_kwargs["message"]
    assert isinstance(message, MessageSegment)
    assert message.type == "record"


@pytest.mark.asyncio
async def test_run_ai_callback_duplicate_claim_returns_404(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import HTTPException

    monkeypatch.setattr(
        ai_callback_runner.TaskManager,
        "claim_task",
        AsyncMock(return_value=None),
    )

    with pytest.raises(HTTPException) as exc_info:
        await ai_callback_runner.run_ai_callback("task-dup-voice", status="success", text="ok")

    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_run_ai_callback_voice_delivery_invokes_media_task_hook(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.core.platform.ai_callback import media_task_hooks as hooks_mod

    seen: list[tuple] = []
    hooks_mod.register_media_task_hooks(
        "sing",
        on_success=lambda task, blob, gid: seen.append((task["task_type"], gid, len(blob))),
    )
    try:
        bot = MagicMock()
        bot.call_api = AsyncMock(return_value={"message_id": 12})
        monkeypatch.setattr(ai_callback_runner, "get_bot", lambda _bot_id: bot)
        monkeypatch.setattr(
            ai_callback_runner.TaskManager,
            "claim_task",
            AsyncMock(return_value={"bot_id": "111", "group_id": 222, "user_id": 333, "task_type": "sing"}),
        )
        file = MagicMock()
        file.read = AsyncMock(return_value=b"\xff\xf3\xc4" * 100)

        result = await ai_callback_runner.run_ai_callback("task-sing", status="success", file=file)

        assert result == {"message": "ok"}
        assert seen == [("sing", 222, 300)]
    finally:
        hooks_mod.clear_media_task_hooks_for_tests()

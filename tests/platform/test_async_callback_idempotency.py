from __future__ import annotations

import asyncio
import time
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException, UploadFile

from pallas.core.foundation.config import TaskManager
from pallas.core.platform.ai_callback import runner as ai_callback_runner
from pallas.core.platform.ai_callback.task_types import DEFAULT_FAIL_REPLY


@pytest.fixture(autouse=True)
def reset_callback_tasks(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.core.platform.ai_callback import media_task_hooks

    monkeypatch.setattr(media_task_hooks, "_hooks", dict(media_task_hooks._hooks))
    media_task_hooks.clear_media_task_hooks_for_tests()
    monkeypatch.setattr("pallas.core.platform.coord.redis_settings.coord_redis_task_required", lambda: False)
    monkeypatch.setattr("pallas.core.platform.coord.redis_settings.coord_redis_enabled", lambda: False)
    monkeypatch.setattr(TaskManager, "_tasks", {})
    monkeypatch.setattr(TaskManager, "_terminal", {})
    monkeypatch.setattr(TaskManager, "_lock", asyncio.Lock())
    return


async def add_task(task_id: str, task_type: str) -> None:
    status = await TaskManager.add_task(
        task_id,
        {
            "bot_id": "1",
            "group_id": 2,
            "user_id": 3,
            "task_type": task_type,
            "start_time": time.time(),
        },
    )
    assert status == "ok"


@pytest.mark.asyncio
async def test_draw_callback_delivers_once_and_stale_events_do_not_revive(monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.product.llm.delivery import DeliveryOutcome

    bot = SimpleNamespace(self_id="1")
    send_image = AsyncMock(return_value=True)
    send_message = AsyncMock(return_value=True)
    monkeypatch.setattr(ai_callback_runner, "get_bot", lambda _bot_id: bot)
    monkeypatch.setattr(ai_callback_runner, "send_group_image", send_image)
    monkeypatch.setattr(ai_callback_runner, "send_group_message", send_message)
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
    monkeypatch.setattr(ai_callback_runner, "invoke_media_task_success", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(ai_callback_runner, "emit_turn_delivery_telemetry", lambda *_args, **_kwargs: None)
    await add_task("draw-once", "draw")

    with pytest.raises(HTTPException) as progress_exc:
        await ai_callback_runner.run_ai_callback("draw-once", status="progress")
    assert progress_exc.value.status_code == 400
    assert await TaskManager.get_task("draw-once") is not None

    first = await ai_callback_runner.run_ai_callback(
        "draw-once",
        status="success",
        file=UploadFile(filename="draw.png", file=BytesIO(b"\x89PNG" + b"x" * 64)),
    )
    assert first == {"message": "ok"}
    send_image.assert_awaited_once()

    with pytest.raises(HTTPException) as duplicate_exc:
        await ai_callback_runner.run_ai_callback(
            "draw-once",
            status="success",
            file=UploadFile(filename="draw.png", file=BytesIO(b"\x89PNG" + b"x" * 64)),
        )
    assert duplicate_exc.value.status_code == 404
    assert send_image.await_count == 1

    with pytest.raises(HTTPException) as stale_fail_exc:
        await ai_callback_runner.run_ai_callback("draw-once", status="failed")
    assert stale_fail_exc.value.status_code == 404
    send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_sing_failure_repeats_do_not_duplicate_or_become_success(monkeypatch: pytest.MonkeyPatch) -> None:
    bot = SimpleNamespace(self_id="1")
    send_message = AsyncMock(return_value=True)
    send_voice = AsyncMock(return_value=True)
    monkeypatch.setattr(ai_callback_runner, "get_bot", lambda _bot_id: bot)
    monkeypatch.setattr(ai_callback_runner, "send_group_message", send_message)
    monkeypatch.setattr(ai_callback_runner, "send_group_voice", send_voice)
    monkeypatch.setattr(ai_callback_runner, "track_llm_callback", lambda *_args: None)
    monkeypatch.setattr(ai_callback_runner, "invoke_media_task_failure", lambda *_args: True)
    await add_task("sing-fail", "sing")

    first = await ai_callback_runner.run_ai_callback("sing-fail", status="failed")
    assert first == {"message": "ok"}
    send_message.assert_awaited_once_with(bot, 2, DEFAULT_FAIL_REPLY)

    with pytest.raises(HTTPException) as duplicate_exc:
        await ai_callback_runner.run_ai_callback("sing-fail", status="failed")
    assert duplicate_exc.value.status_code == 404
    assert send_message.await_count == 1

    with pytest.raises(HTTPException) as late_success_exc:
        await ai_callback_runner.run_ai_callback(
            "sing-fail",
            status="success",
            file=UploadFile(filename="sing.mp3", file=BytesIO(b"ID3" + b"x" * 32)),
        )
    assert late_success_exc.value.status_code == 404
    send_voice.assert_not_awaited()


@pytest.mark.asyncio
async def test_task_registration_retry_is_idempotent_until_terminal() -> None:
    status = {
        "bot_id": "1",
        "group_id": 2,
        "user_id": 3,
        "task_type": "sing",
        "start_time": time.time(),
    }
    assert await TaskManager.add_task("retry-task", dict(status)) == "ok"
    assert await TaskManager.add_task("retry-task", dict(status)) == "ok"
    assert len(TaskManager._tasks) == 1

    assert await TaskManager.claim_task("retry-task") is not None
    assert await TaskManager.add_task("retry-task", dict(status)) == "conflict"

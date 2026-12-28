from __future__ import annotations

import asyncio
import time
from unittest.mock import MagicMock

import pytest

from pallas.core.platform.ingress import message_load, send_queue


@pytest.fixture(autouse=True)
def reset_send_queue() -> None:
    send_queue.reset_send_queue_for_tests()
    message_load.reset_message_load_for_tests()
    send_queue.uninstall_send_queue()
    yield
    send_queue.reset_send_queue_for_tests()
    message_load.reset_message_load_for_tests()
    send_queue.uninstall_send_queue()


@pytest.mark.asyncio
async def test_waiting_media_expires_without_interrupting_inflight(monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def send(adapter, bot, api, **data):
        calls.append(api)
        started.set()
        await release.wait()
        return 1

    monkeypatch.setattr(send_queue, "_ORIGINAL_CALL_API", send)
    monkeypatch.setattr(send_queue, "send_queue_worker_count", lambda: 2)
    await send_queue.start_send_queue_workers()
    bot = MagicMock(self_id="123")
    try:
        with send_queue.send_deadline(time.monotonic() + 0.15):
            first = asyncio.create_task(send_queue.enqueue_call_api(None, bot, "send_group_forward_msg"))
            await asyncio.wait_for(started.wait(), 1)
            with pytest.raises(send_queue.SendExpiredError):
                await asyncio.wait_for(send_queue.enqueue_call_api(None, bot, "send_group_forward_msg"), 1)
        assert send_queue.send_queue_status()["depth"] == 1
        assert not send_queue._QUEUE.waiting_media
        release.set()
        assert await first == 1
        assert calls == ["send_group_forward_msg"]
    finally:
        release.set()
        await send_queue.stop_send_queue_workers()


def test_is_retryable_classifies_network_and_media_errors() -> None:
    from nonebot.adapters.onebot.v11 import ActionFailed, NetworkError

    assert send_queue.is_retryable_send_error("send_group_msg", NetworkError("connection reset")) is True
    for status in (400, 410):
        error = ActionFailed(retcode=100, wording=f"HTTP download failed: {status}")
        assert not send_queue.is_retryable_send_error("send_group_msg", error)
    for status in (408, 429, 503):
        error = ActionFailed(retcode=100, wording=f"HTTP download failed: {status}")
        assert send_queue.is_retryable_send_error("send_group_msg", error)
    assert (
        send_queue.is_retryable_send_error(
            "send_group_msg",
            ActionFailed(retcode=100, message="HTTP download failed: 404"),
        )
        is True
    )
    assert (
        send_queue.is_retryable_send_error(
            "send_group_msg",
            ActionFailed(retcode=100, message="unclassified wording"),
        )
        is False
    )


def test_invalid_message_payload_is_not_retryable_or_risk_limited() -> None:
    from nonebot.adapters.onebot.v11 import ActionFailed

    face = ActionFailed(retcode=100, wording="QQ system face id 526 is absent from the current catalog")
    assert send_queue.classify_send_queue_error("send_group_msg", face) == "invalid_message_payload"
    for detail in ("face.large must be a boolean", "face.resultId must not be empty"):
        error = ActionFailed(retcode=100, wording=detail)
        assert send_queue.classify_send_queue_error("send_group_msg", error) == "invalid_message_payload"

    error = ActionFailed(
        retcode=1400,
        message='message element "markdown" field "text" must not be empty',
    )

    assert send_queue.classify_send_queue_error("send_group_msg", error) == "invalid_message_payload"
    assert send_queue.is_retryable_send_error("send_group_msg", error) is False
    assert send_queue.is_risk_limited_send_error("send_group_msg", error) is False


def test_websocket_timeout_is_not_retryable() -> None:
    from nonebot.adapters.onebot.v11 import NetworkError

    timeout = NetworkError("WebSocket call api send_group_msg timeout")
    assert send_queue.is_ambiguous_send_timeout(timeout) is True
    assert send_queue.is_retryable_send_error("send_group_msg", timeout) is False
    assert send_queue.is_retryable_send_error("send_group_msg", NetworkError("boom")) is True


def test_is_risk_limited_detects_rate_limit_codes_and_wording() -> None:
    from nonebot.adapters.onebot.v11 import ActionFailed, NetworkError

    assert send_queue.is_risk_limited_send_error("send_group_msg", ActionFailed(retcode=1201)) is True
    assert (
        send_queue.is_risk_limited_send_error(
            "send_group_msg",
            ActionFailed(retcode=100, message="发送消息过于频繁"),
        )
        is True
    )
    assert send_queue.is_risk_limited_send_error("send_group_msg", NetworkError("boom")) is False
    assert send_queue.is_risk_limited_send_error("send_group_msg", ActionFailed(retcode=1200)) is False


def test_send_error_retry_delay_backs_off_for_network_and_uses_cooldown_for_risk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nonebot.adapters.onebot.v11 import ActionFailed, NetworkError

    monkeypatch.setattr(send_queue, "send_queue_retry_backoff_base_sec", lambda: 2.0)
    monkeypatch.setattr(send_queue, "send_queue_retry_risk_cooldown_sec", lambda: 45.0)
    assert send_queue.send_error_retry_delay_sec("send_group_msg", NetworkError("x"), attempt=1) == 2.0
    assert send_queue.send_error_retry_delay_sec("send_group_msg", NetworkError("x"), attempt=2) == 4.0
    assert send_queue.send_error_retry_delay_sec("send_group_msg", ActionFailed(retcode=1201), attempt=1) == 45.0


def test_note_send_risk_failure_arms_cooldown_after_latch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(send_queue, "send_queue_retry_risk_latch_times", lambda: 3)
    monkeypatch.setattr(send_queue, "send_queue_retry_risk_cooldown_sec", lambda: 60.0)
    for _ in range(2):
        send_queue.note_send_risk_failure("10001")
    assert send_queue.is_send_bot_in_risk_cooldown("10001") == 0.0
    assert send_queue._STATS["risk_cooldowns"] == 0

    send_queue.note_send_risk_failure("10001")
    assert send_queue.is_send_bot_in_risk_cooldown("10001") > 0.0
    assert send_queue._STATS["risk_cooldowns"] == 1


@pytest.mark.asyncio
async def test_network_error_is_retried_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    from nonebot.adapters.onebot.v11 import NetworkError

    calls = {"count": 0}
    observed: list[int] = []

    async def flaky_original(adapter, bot, api, **data):
        calls["count"] += 1
        if calls["count"] == 1:
            raise NetworkError("boom")
        return {"message_id": 1}

    monkeypatch.setattr(send_queue, "_ORIGINAL_CALL_API", flaky_original)
    monkeypatch.setattr(send_queue, "send_queue_retry_max", lambda: 2)
    monkeypatch.setattr(send_queue, "send_queue_retry_backoff_base_sec", lambda: 0.0)
    monkeypatch.setattr(send_queue, "send_queue_min_interval_sec", lambda: 0.0)
    await send_queue.start_send_queue_workers()

    try:
        with send_queue.capture_send_queue_wait(observed.append):
            result = await send_queue.enqueue_call_api(
                MagicMock(),
                MagicMock(self_id="123"),
                "send_group_msg",
                message="hi",
            )

        assert result == {"message_id": 1}
        assert calls["count"] == 2
        assert len(observed) == 1
        status = send_queue.send_queue_status()
        assert status["retries"] == 1
        assert status["sent"] == 1
        calls["count"] = 0
        monkeypatch.setattr(send_queue, "send_queue_retry_backoff_base_sec", lambda: 60.0)
        with send_queue.send_deadline(time.monotonic() + 5), pytest.raises(send_queue.SendExpiredError):
            await asyncio.wait_for(
                send_queue.enqueue_call_api(None, MagicMock(self_id="123"), "send_group_msg"), timeout=1
            )
        assert calls["count"] == 1
        assert send_queue.send_queue_status()["depth"] == 0
        assert send_queue.send_queue_status()["expired"] == 1
        assert await send_queue.enqueue_call_api(None, MagicMock(self_id="123"), "send_group_msg") == result
        monkeypatch.setattr(send_queue, "is_send_bot_in_risk_cooldown", lambda _bot_id: 60)
        with send_queue.send_deadline(time.monotonic() + 5), pytest.raises(send_queue.SendExpiredError):
            await asyncio.wait_for(send_queue.enqueue_call_api(None, MagicMock(), "send_group_msg"), timeout=1)
        assert calls["count"] == 2
        assert send_queue.send_queue_status()["depth"] == 0
    finally:
        await send_queue.stop_send_queue_workers()


@pytest.mark.asyncio
async def test_risk_limited_error_sets_cooldown_and_still_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    from nonebot.adapters.onebot.v11 import ActionFailed

    calls = {"count": 0}

    async def risk_original(adapter, bot, api, **data):
        calls["count"] += 1
        if calls["count"] == 1:
            raise ActionFailed(retcode=1201, message="发送消息过于频繁")
        return {"message_id": 2}

    monkeypatch.setattr(send_queue, "_ORIGINAL_CALL_API", risk_original)
    monkeypatch.setattr(send_queue, "send_queue_retry_max", lambda: 3)
    monkeypatch.setattr(send_queue, "send_queue_retry_risk_cooldown_sec", lambda: 0.0)
    monkeypatch.setattr(send_queue, "send_queue_retry_risk_latch_times", lambda: 3)
    monkeypatch.setattr(send_queue, "send_queue_min_interval_sec", lambda: 0.0)
    await send_queue.start_send_queue_workers()

    result = await send_queue.enqueue_call_api(MagicMock(), MagicMock(self_id="123"), "send_group_msg", message="hi")

    assert result == {"message_id": 2}
    assert calls["count"] == 2
    assert send_queue._STATS["retries"] == 1
    assert send_queue._STATS["risk_cooldowns"] == 0
    await send_queue.stop_send_queue_workers()


@pytest.mark.asyncio
async def test_non_retryable_error_fails_immediately(monkeypatch: pytest.MonkeyPatch) -> None:
    from nonebot.adapters.onebot.v11 import ActionFailed

    calls = {"count": 0}

    async def hard_fail(adapter, bot, api, **data):
        calls["count"] += 1
        raise ActionFailed(retcode=10004, message="参数错误")

    monkeypatch.setattr(send_queue, "_ORIGINAL_CALL_API", hard_fail)
    monkeypatch.setattr(send_queue, "send_queue_retry_max", lambda: 2)
    monkeypatch.setattr(send_queue, "send_queue_min_interval_sec", lambda: 0.0)
    await send_queue.start_send_queue_workers()

    with pytest.raises(ActionFailed):
        await send_queue.enqueue_call_api(MagicMock(), MagicMock(self_id="123"), "send_group_msg", message="hi")

    assert calls["count"] == 1
    status = send_queue.send_queue_status()
    assert status["retries"] == 0
    assert status["errors"] == 1
    await send_queue.stop_send_queue_workers()


@pytest.mark.asyncio
async def test_websocket_timeout_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    from nonebot.adapters.onebot.v11 import NetworkError

    calls = {"count": 0}

    async def timeout_original(adapter, bot, api, **data):
        calls["count"] += 1
        raise NetworkError("WebSocket call api send_group_msg timeout")

    monkeypatch.setattr(send_queue, "_ORIGINAL_CALL_API", timeout_original)
    monkeypatch.setattr(send_queue, "send_queue_retry_max", lambda: 2)
    monkeypatch.setattr(send_queue, "send_queue_min_interval_sec", lambda: 0.0)
    await send_queue.start_send_queue_workers()

    with pytest.raises(NetworkError):
        await send_queue.enqueue_call_api(MagicMock(), MagicMock(self_id="123"), "send_group_msg", message="hi")

    assert calls["count"] == 1
    status = send_queue.send_queue_status()
    assert status["retries"] == 0
    assert status["errors"] == 1
    await send_queue.stop_send_queue_workers()


@pytest.mark.asyncio
async def test_retries_exhausted_then_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    from nonebot.adapters.onebot.v11 import NetworkError

    calls = {"count": 0}

    async def always_fail(adapter, bot, api, **data):
        calls["count"] += 1
        raise NetworkError("connection reset")

    monkeypatch.setattr(send_queue, "_ORIGINAL_CALL_API", always_fail)
    monkeypatch.setattr(send_queue, "send_queue_retry_max", lambda: 2)
    monkeypatch.setattr(send_queue, "send_queue_retry_backoff_base_sec", lambda: 0.0)
    monkeypatch.setattr(send_queue, "send_queue_min_interval_sec", lambda: 0.0)
    await send_queue.start_send_queue_workers()

    with pytest.raises(NetworkError):
        await send_queue.enqueue_call_api(MagicMock(), MagicMock(self_id="123"), "send_group_msg", message="hi")

    assert calls["count"] == 3
    status = send_queue.send_queue_status()
    assert status["retries"] == 2
    assert status["errors"] == 3
    assert status["errors_by_operation"] == {"message": 3, "interaction": 0, "other": 0}
    await send_queue.stop_send_queue_workers()


@pytest.mark.asyncio
async def test_cooldown_delays_re_enqueue_until_expired(monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    calls = {"count": 0}

    async def ok_original(adapter, bot, api, **data):
        calls["count"] += 1
        return {"message_id": 9}

    monkeypatch.setattr(send_queue, "_ORIGINAL_CALL_API", ok_original)
    monkeypatch.setattr(send_queue, "send_queue_retry_max", lambda: 3)
    monkeypatch.setattr(send_queue, "send_queue_retry_risk_cooldown_sec", lambda: 0.3)
    monkeypatch.setattr(send_queue, "send_queue_retry_risk_latch_times", lambda: 1)
    monkeypatch.setattr(send_queue, "send_queue_min_interval_sec", lambda: 0.0)
    await send_queue.start_send_queue_workers()

    send_queue.note_send_risk_failure("777")
    assert send_queue.is_send_bot_in_risk_cooldown("777") > 0.0

    started = time.monotonic()
    result = await send_queue.enqueue_call_api(MagicMock(), MagicMock(self_id="777"), "send_group_msg", message="hi")
    elapsed = time.monotonic() - started

    assert result == {"message_id": 9}
    assert calls["count"] == 1
    assert elapsed >= 0.25
    assert send_queue._STATS["risk_cooldowns"] == 1
    await send_queue.stop_send_queue_workers()


@pytest.mark.asyncio
async def test_retry_keeps_accepted_capacity_until_completion(monkeypatch: pytest.MonkeyPatch) -> None:
    from nonebot.adapters.onebot.v11 import NetworkError

    calls = 0
    first_failed = asyncio.Event()

    async def original(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            first_failed.set()
            raise NetworkError("connection reset")
        return {"message_id": 1}

    monkeypatch.setattr(send_queue, "_ORIGINAL_CALL_API", original)
    monkeypatch.setattr(send_queue, "send_queue_max_depth", lambda: 1)
    monkeypatch.setattr(send_queue, "send_queue_enqueue_timeout_sec", lambda: 0.03)
    monkeypatch.setattr(send_queue, "send_queue_retry_backoff_base_sec", lambda: 0.15)
    monkeypatch.setattr(send_queue, "send_queue_min_interval_sec", lambda: 0.0)
    await send_queue.start_send_queue_workers()
    first = asyncio.create_task(send_queue.enqueue_call_api(MagicMock(), MagicMock(self_id="123"), "send_group_msg"))
    try:
        await first_failed.wait()
        for _ in range(50):
            if send_queue._STATS["retries"]:
                break
            await asyncio.sleep(0)
        assert send_queue._STATS["depth"] == 1
        assert send_queue.send_queue_status()["depth_live"] == 1
        with pytest.raises(TimeoutError, match="send_queue"):
            await send_queue.enqueue_call_api(MagicMock(), MagicMock(self_id="123"), "send_group_msg")
        assert send_queue._STATS["depth"] == 1
        assert send_queue._STATS["dropped"] == 1
        assert await first == {"message_id": 1}
    finally:
        await send_queue.stop_send_queue_workers()
        if not first.done():
            first.cancel()
        await asyncio.gather(first, return_exceptions=True)


@pytest.mark.asyncio
async def test_cancelled_capacity_waiter_does_not_change_queue_accounting(monkeypatch: pytest.MonkeyPatch) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def blocked_original(*_args, **_kwargs):
        started.set()
        await release.wait()
        return {"message_id": 1}

    monkeypatch.setattr(send_queue, "_ORIGINAL_CALL_API", blocked_original)
    monkeypatch.setattr(send_queue, "send_queue_max_depth", lambda: 1)
    monkeypatch.setattr(send_queue, "send_queue_enqueue_timeout_sec", lambda: 1.0)
    monkeypatch.setattr(send_queue, "send_queue_min_interval_sec", lambda: 0.0)
    await send_queue.start_send_queue_workers()
    first = asyncio.create_task(send_queue.enqueue_call_api(MagicMock(), MagicMock(), "send_group_msg"))
    waiting = None
    try:
        await started.wait()
        waiting = asyncio.create_task(send_queue.enqueue_call_api(MagicMock(), MagicMock(), "send_group_msg"))
        await asyncio.sleep(0)
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)
        assert send_queue._STATS["depth"] == 1
        assert send_queue._STATS["enqueued"] == 1
        release.set()
        assert await first == {"message_id": 1}
        assert send_queue._STATS["depth"] == 0
    finally:
        release.set()
        await send_queue.stop_send_queue_workers()
        await asyncio.gather(first, *([waiting] if waiting is not None else []), return_exceptions=True)


@pytest.mark.asyncio
async def test_cancelling_delayed_retry_releases_capacity_without_waiting_for_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nonebot.adapters.onebot.v11 import NetworkError

    async def original(*_args, **_kwargs):
        raise NetworkError("connection reset")

    monkeypatch.setattr(send_queue, "_ORIGINAL_CALL_API", original)
    monkeypatch.setattr(send_queue, "send_queue_max_depth", lambda: 1)
    monkeypatch.setattr(send_queue, "send_queue_retry_backoff_base_sec", lambda: 60.0)
    monkeypatch.setattr(send_queue, "send_queue_min_interval_sec", lambda: 0.0)
    await send_queue.start_send_queue_workers()
    caller = asyncio.create_task(send_queue.enqueue_call_api(MagicMock(), MagicMock(), "send_group_msg"))
    try:
        for _ in range(50):
            if send_queue._RETRY_TASKS:
                break
            await asyncio.sleep(0)
        assert send_queue._RETRY_TASKS
        caller.cancel()
        await asyncio.gather(caller, return_exceptions=True)
        for _ in range(10):
            await asyncio.sleep(0)
        assert send_queue.send_queue_status()["depth"] == 0
        assert not send_queue._RETRY_TASKS
    finally:
        await send_queue.stop_send_queue_workers()
        await asyncio.gather(caller, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("delayed_by", ["retry", "risk_cooldown"])
async def test_stop_and_restart_does_not_adopt_old_delayed_send(
    monkeypatch: pytest.MonkeyPatch,
    delayed_by: str,
) -> None:
    from nonebot.adapters.onebot.v11 import NetworkError

    calls = 0

    async def original(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        if delayed_by == "retry" and calls == 1:
            raise NetworkError("connection reset")
        return {"message_id": calls}

    monkeypatch.setattr(send_queue, "_ORIGINAL_CALL_API", original)
    monkeypatch.setattr(send_queue, "send_queue_max_depth", lambda: 1)
    monkeypatch.setattr(send_queue, "send_queue_enqueue_timeout_sec", lambda: 2.0)
    monkeypatch.setattr(send_queue, "send_queue_retry_backoff_base_sec", lambda: 0.15)
    monkeypatch.setattr(send_queue, "send_queue_retry_risk_cooldown_sec", lambda: 0.15)
    monkeypatch.setattr(send_queue, "send_queue_retry_risk_latch_times", lambda: 1)
    monkeypatch.setattr(send_queue, "send_queue_min_interval_sec", lambda: 0.0)
    await send_queue.start_send_queue_workers()
    if delayed_by == "risk_cooldown":
        send_queue.note_send_risk_failure("123")
    old_caller = asyncio.create_task(
        send_queue.enqueue_call_api(MagicMock(), MagicMock(self_id="123"), "send_group_msg")
    )
    waiting_caller = None
    try:
        if delayed_by == "retry":
            for _ in range(50):
                if send_queue._STATS["retries"]:
                    break
                await asyncio.sleep(0.001)
            assert send_queue._STATS["retries"] == 1
        else:
            await asyncio.sleep(0.01)

        waiting_caller = asyncio.create_task(
            send_queue.enqueue_call_api(MagicMock(), MagicMock(self_id="456"), "send_group_msg")
        )
        await asyncio.sleep(0)
        assert not waiting_caller.done()
        await send_queue.stop_send_queue_workers()
        done, _pending = await asyncio.wait({old_caller, waiting_caller}, timeout=0.05)
        assert done == {old_caller, waiting_caller}
        with pytest.raises(RuntimeError, match="stopped"):
            old_caller.result()
        with pytest.raises(RuntimeError, match="stopped"):
            waiting_caller.result()

        await send_queue.start_send_queue_workers()
        assert await send_queue.enqueue_call_api(MagicMock(), MagicMock(self_id="123"), "send_group_msg") == {
            "message_id": 2 if delayed_by == "retry" else 1
        }
        await asyncio.sleep(0.2)
        assert calls == (2 if delayed_by == "retry" else 1)
    finally:
        await send_queue.stop_send_queue_workers()
        if not old_caller.done():
            old_caller.cancel()
        if waiting_caller is not None and not waiting_caller.done():
            waiting_caller.cancel()
        await asyncio.gather(
            old_caller, *([waiting_caller] if waiting_caller is not None else []), return_exceptions=True
        )


@pytest.mark.asyncio
async def test_claimed_media_send_preserves_queue_limits_but_does_not_retry(monkeypatch):
    from nonebot.adapters.onebot.v11 import NetworkError

    calls = []

    async def original(adapter, bot, api, **data):
        calls.append("send")
        raise NetworkError("ambiguous connection reset")

    async def before():
        calls.append("started")

    monkeypatch.setattr(send_queue, "_ORIGINAL_CALL_API", original)
    monkeypatch.setattr(send_queue, "send_queue_retry_max", lambda: 3)
    monkeypatch.setattr(send_queue, "send_queue_min_interval_sec", lambda: 0.0)
    await send_queue.start_send_queue_workers()
    try:
        with send_queue.single_send_attempt(before), pytest.raises(NetworkError):
            await send_queue.enqueue_call_api(
                MagicMock(), MagicMock(self_id="fixture"), "send_group_msg", message="fake"
            )
        assert calls == ["started", "send"]
        assert send_queue.send_queue_status()["retries"] == 0
    finally:
        await send_queue.stop_send_queue_workers()


@pytest.mark.asyncio
async def test_repeated_expiry_releases_physical_queue_while_worker_busy(monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()

    async def send(*args, **kwargs):
        started.set()
        await release.wait()

    monkeypatch.setattr(send_queue, "_ORIGINAL_CALL_API", send)
    monkeypatch.setattr(send_queue, "send_queue_worker_count", lambda: 1)
    monkeypatch.setattr(send_queue, "send_queue_max_depth", lambda: 2)
    await send_queue.start_send_queue_workers()
    bot = MagicMock(self_id="123")
    try:
        first = asyncio.create_task(send_queue.enqueue_call_api(None, bot, "send_group_msg", group_id=1))
        await asyncio.wait_for(started.wait(), 1)
        queue = send_queue._QUEUE
        for group in range(3):
            with send_queue.send_deadline(time.monotonic() + 0.03), pytest.raises(send_queue.SendExpiredError):
                await send_queue.enqueue_call_api(None, bot, "send_group_msg", group_id=group + 2)
        assert queue.empty() and not queue.last_round
        release.set()
        await first
        await asyncio.wait_for(queue.join(), 1)
    finally:
        release.set()
        await send_queue.stop_send_queue_workers()


@pytest.mark.asyncio
async def test_expiring_next_round_keeps_target_in_current_round():
    queue = send_queue.FairSendQueue(1)
    items = [
        send_queue.SendQueueItem(None, None, "send_group_msg", {"group_id": group}, asyncio.get_running_loop().create_future())
        for group in (1, 2, 2)
    ]
    for item in items:
        queue.schedule(item)
    assert await queue.next_item() is items[0]
    queue.task_done()
    queue.discard_expired(items[2])
    assert await queue.next_item() is items[1]
    queue.task_done()
    await asyncio.wait_for(queue.join(), 1)

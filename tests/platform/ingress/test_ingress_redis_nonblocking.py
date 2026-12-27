from __future__ import annotations

import asyncio
from threading import Event, Thread, current_thread, get_ident
from unittest.mock import AsyncMock, Mock

import pytest
from nonebot.adapters.onebot.v11 import GroupMessageEvent, Message
from nonebot.exception import IgnoredException

from pallas.core.platform.ingress import gate
from pallas.core.platform.ingress.fast_path import GATE_EXECUTOR_THREAD_PREFIX
from pallas.core.platform.ingress.group_admin_owner import GroupAdminOwnerIngressDecision


class BlockingRedis:
    def __init__(self) -> None:
        self.started = Event()
        self.release = Event()
        self.thread_id: int | None = None
        self.thread_name: str | None = None

    def get(self, _key: str) -> int:
        self.thread_id = get_ident()
        self.thread_name = current_thread().name
        self.started.set()
        if not self.release.wait(3):
            raise TimeoutError("test Redis wait was not released")
        return 0


def _event() -> GroupMessageEvent:
    return GroupMessageEvent.model_construct(
        time=100,
        self_id=111,
        post_type="message",
        message_type="group",
        sub_type="normal",
        user_id=999,
        group_id=12345,
        message_id=1,
        message=Message("普通消息"),
        raw_message="普通消息",
    )


@pytest.mark.asyncio
async def test_command_owner_skip_logs_reason_without_body(monkeypatch: pytest.MonkeyPatch) -> None:
    _prepare_gate(monkeypatch, BlockingRedis(), "owner")
    monkeypatch.setattr(gate, "command_lane_traffic", Mock(side_effect=[True, False]))
    monkeypatch.setattr(gate, "should_process_federate_group_on_current_deployment", lambda *a, **kw: False)
    log = Mock()
    monkeypatch.setattr(gate, "logger", log)
    event = _event()
    event.message_id = 987654
    with pytest.raises(IgnoredException, match="owner mismatch"):
        await gate.ingress_group_message_gate(Mock(self_id="111"), event)
    template, *args = log.info.call_args.args
    line = template.format(*args)
    assert all(value in line for value in ("987654", "12345", "111", "federate_owner_skip"))
    assert event.raw_message not in line


@pytest.mark.asyncio
async def test_chat_claim_keeps_original_lane_during_peer_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    _prepare_gate(monkeypatch, BlockingRedis(), "owner")
    monkeypatch.setattr(gate, "command_lane_traffic", Mock(side_effect=[False, True]))
    await gate.ingress_group_message_gate(Mock(self_id="111"), _event())
    claim = gate.claim_federate_group_message_ingress.await_args.kwargs
    assert claim["command_traffic"] is False
    assert claim["candidate_capability"] is None


@pytest.mark.asyncio
async def test_deployment_diagnostic_commands_bypass_federation_but_keep_local_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections import deque

    from pallas.core.platform.ingress import claim_gate, unified_pass
    from pallas.core.platform.multi_bot import dedup

    _prepare_gate(monkeypatch, BlockingRedis(), "owner")
    peer_yield = Mock(return_value=True)
    owner = Mock(return_value=False)
    command_lane = Mock(return_value=True)
    federate_claim = AsyncMock(return_value=False)
    monkeypatch.setattr(gate, "should_yield_federate_ingress_for_peer_command", peer_yield)
    monkeypatch.setattr(gate, "should_process_federate_group_on_current_deployment", owner)
    monkeypatch.setattr(gate, "command_lane_traffic", command_lane)
    monkeypatch.setattr(gate, "claim_federate_group_message_ingress", federate_claim)
    monkeypatch.setattr(gate, "run_ingress_message_claim", claim_gate.run_ingress_message_claim)

    # Two deployments have independent in-memory claim state. Each accepts the
    # same diagnostic command once, even if it is not the federated owner.
    for first_bot_id in (111, 333):
        monkeypatch.setattr(dedup, "_group_message_once_keys", set())
        monkeypatch.setattr(dedup, "_group_message_once_order", deque())
        monkeypatch.setattr(unified_pass, "_pass_keys", set())
        monkeypatch.setattr(unified_pass, "_pass_order", deque())
        for plain in ("#pallas", "牛牛连通", "牛牛网关"):
            for bot_id in (first_bot_id, first_bot_id + 1):
                event = _event()
                event.self_id = bot_id
                event.message = Message(plain)
                event.raw_message = plain
                if bot_id == first_bot_id:
                    await gate.ingress_group_message_gate(Mock(self_id=str(bot_id)), event)
                    assert unified_pass.unified_ingress_once_won(event)
                else:
                    with pytest.raises(IgnoredException, match="once claim lost"):
                        await gate.ingress_group_message_gate(Mock(self_id=str(bot_id)), event)

    peer_yield.assert_not_called()
    owner.assert_not_called()
    federate_claim.assert_not_awaited()

    # Extra text and unrelated commands must not gain the diagnostic exemption.
    for plain in ("牛牛连通 测试", "牛牛网关 查询", "牛牛画画"):
        event = _event()
        event.message = Message(plain)
        event.raw_message = plain
        with pytest.raises(IgnoredException, match="peer command capability"):
            await gate.ingress_group_message_gate(Mock(self_id="111"), event)


def _prepare_gate(monkeypatch: pytest.MonkeyPatch, redis: BlockingRedis, decision: str):
    monkeypatch.setattr(gate, "ingress_gate_active", lambda: True)
    monkeypatch.setattr(gate, "remember_local_group_bot", lambda *_args: None)
    monkeypatch.setattr(gate, "should_record_ingress_metrics", lambda _self_id: False)
    monkeypatch.setattr(gate, "known_bot_sender", lambda **_kwargs: False)
    monkeypatch.setattr(gate, "pallas_at_targets", lambda _event: frozenset())
    monkeypatch.setattr(
        gate,
        "group_admin_owner_ingress_decision",
        AsyncMock(return_value=GroupAdminOwnerIngressDecision(True)),
    )
    monkeypatch.setattr(gate, "ingress_fanout_bypasses_claim", lambda _plain: False)
    monkeypatch.setattr(gate, "touch_federate_present_group", lambda _group_id: None)
    monkeypatch.setattr(gate, "should_yield_federate_ingress_for_peer_command", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(gate, "command_lane_traffic", lambda _plain: False)
    monkeypatch.setattr(gate, "message_at_fleet_bot", lambda _event: False)
    monkeypatch.setattr(
        gate,
        "ingress_once_claim_safe_before_host_gates",
        lambda *_args, **_kwargs: redis.get("ingress") == 0 if decision == "once" else False,
    )
    monkeypatch.setattr(
        "pallas.core.platform.ingress.alias_route.fleet_bots_matching_plain",
        lambda _plain: (),
    )
    monkeypatch.setattr(
        "pallas.core.platform.ingress.alias_route.should_yield_ingress_for_peer_alias",
        lambda **_kwargs: False,
    )
    monkeypatch.setattr(
        gate,
        "hosted_activity_claim_is_hosted",
        lambda *_args, **_kwargs: redis.get("hosted_claim") == 1 if decision == "hosted_claim" else False,
    )
    monkeypatch.setattr(
        gate,
        "hosted_activity_ingress_passes",
        lambda *_args, **_kwargs: redis.get("hosted_pass") == 0 if decision == "hosted_pass" else True,
    )
    claim = AsyncMock(return_value=[])
    monkeypatch.setattr(gate, "run_ingress_message_claim", claim)
    monkeypatch.setattr(gate, "dream_session_ingress_passes", AsyncMock(return_value=True))
    monkeypatch.setattr(gate, "claim_federate_group_message_ingress", AsyncMock(return_value=True))
    return claim


pytestmark = pytest.mark.usefixtures("isolated_gate_pool")


def test_gate_discard_metrics_keep_distinct_reasons() -> None:
    from pallas.core.platform.shard import ingress_metrics as metrics

    metrics.clear_ingress_metrics_for_tests()
    try:
        reasons = ("self_sent", "peer_alias", "dream_host", "gate_capacity", "not_at_target", "unknown")
        for reason in reasons:
            metrics.record_ingress_early_discard(reason)
        merged = metrics.merge_ingress_metrics([metrics.ingress_metrics_snapshot(), {"early_not_at_target": 1}])
        assert merged["early_not_at_target"] == 2
        assert merged["early_other"] == 1
        assert all(merged[f"early_{reason}"] == 1 for reason in reasons[:4])
    finally:
        metrics.clear_ingress_metrics_for_tests()


@pytest.mark.asyncio
async def test_repeater_counts_self_sent_separately(monkeypatch, tmp_path, webui_modules) -> None:
    from packages.pb_webui import console_metrics_runtime, ingress_metrics_history, message_runtime_candidate_api
    from packages.repeater.event_gate import build_repeater_event_context
    from pallas.core.platform.shard import repeater_ingress_metrics as metrics

    monkeypatch.setattr(ingress_metrics_history, "ingress_metrics_history_path", lambda: tmp_path / "sample.jsonl")
    monkeypatch.setattr(ingress_metrics_history, "_ROUTE_HISTORY_CACHE", {})
    monkeypatch.setattr(ingress_metrics_history, "_ROUTE_HISTORY_CACHE_PATH", "")
    monkeypatch.setattr(ingress_metrics_history, "_last_prune_at", 0)
    monkeypatch.setattr(message_runtime_candidate_api, "refresh_message_runtime_candidate_report", lambda **kw: None)
    metrics.clear_repeater_ingress_metrics_for_tests()
    try:
        assert console_metrics_runtime.flush_ingress_metrics_history_sync()
        event = _event()
        assert await build_repeater_event_context(event.user_id, event) is None
        assert metrics.repeater_ingress_metrics_snapshot()["early_self_sent"] == 1
        assert console_metrics_runtime.flush_ingress_metrics_history_sync()
        history = ingress_metrics_history.read_ingress_metrics_history(window_sec=60, bucket_sec=15)
        assert history["points"][-1]["repeater_early_self_sent"] == 1
        assert history["points"][-1]["repeater_events"] == 1
        from pallas.core.foundation.logging import command_traffic_ctx
        from packages.llm_chat import chat_message

        monkeypatch.setattr(chat_message, "is_llm_chat_service_enabled", lambda: True)

        for text, addressed, reason in (
            ("普通消息", True, "addressed"),
            ("别回了", False, "control"),
            ("记住：明天面试", False, "teaching"),
            ("sk-abcdefghijklmnop", False, "sensitive"),
            ("受限操作", False, "plugin_command"),
        ):
            event.to_me = addressed
            event.message = Message(text)
            event.raw_message = text
            token = command_traffic_ctx.set(reason == "plugin_command")
            try:
                if reason == "plugin_command":
                    event.to_me = True
                    assert not chat_message.llm_chat_rule(event)
                elif addressed:
                    assert chat_message.llm_chat_rule(event)
                assert await build_repeater_event_context(event.self_id, event) is None
            finally:
                command_traffic_ctx.reset(token)
            assert metrics.repeater_ingress_metrics_snapshot()[f"early_{reason}"] == 1
    finally:
        metrics.clear_repeater_ingress_metrics_for_tests()


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["once", "hosted_claim", "hosted_pass"])
async def test_ingress_redis_decisions_leave_event_loop_responsive(
    monkeypatch: pytest.MonkeyPatch,
    decision: str,
) -> None:
    redis = BlockingRedis()
    _prepare_gate(monkeypatch, redis, decision)
    heartbeat = Event()
    released_after_heartbeat = Event()

    def release_guard() -> None:
        if redis.started.wait(5) and heartbeat.wait(2):
            released_after_heartbeat.set()
        redis.release.set()

    guard = Thread(target=release_guard, daemon=True)
    guard.start()

    async def pulse() -> None:
        await asyncio.sleep(0)
        heartbeat.set()

    class Bot:
        self_id = "111"

    task = asyncio.create_task(gate.ingress_group_message_gate(Bot(), _event()))
    heartbeat_task = asyncio.create_task(pulse())
    try:
        assert await asyncio.wait_for(asyncio.to_thread(redis.started.wait, 5), timeout=6)
        await heartbeat_task
        await task
    finally:
        redis.release.set()
        if not task.done():
            task.cancel()
        if not heartbeat_task.done():
            heartbeat_task.cancel()
        await asyncio.gather(task, heartbeat_task, return_exceptions=True)
        await asyncio.to_thread(guard.join, 8)

    assert not guard.is_alive()
    assert released_after_heartbeat.is_set()
    assert redis.thread_id != get_ident()
    assert (redis.thread_name or "").startswith(GATE_EXECUTOR_THREAD_PREFIX)


@pytest.mark.asyncio
async def test_alias_matching_leaves_event_loop_responsive_and_reuses_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _prepare_gate(monkeypatch, BlockingRedis(), "alias")
    started = Event()
    release = Event()
    matched_thread: dict[str, int | str] = {}
    match_calls = 0

    def blocking_match(_plain: str) -> frozenset[int]:
        nonlocal match_calls
        match_calls += 1
        matched_thread["id"] = get_ident()
        matched_thread["name"] = current_thread().name
        started.set()
        if not release.wait(3):
            raise TimeoutError("test alias match was not released")
        return frozenset({222})

    monkeypatch.setattr("pallas.core.platform.ingress.alias_route.fleet_bots_matching_plain", blocking_match)
    should_yield = Mock(return_value=True)
    monkeypatch.setattr(
        "pallas.core.platform.ingress.alias_route.should_yield_ingress_for_peer_alias",
        should_yield,
    )
    heartbeat = Event()
    released_after_heartbeat = Event()

    def release_guard() -> None:
        if started.wait(5) and heartbeat.wait(2):
            released_after_heartbeat.set()
        release.set()

    guard = Thread(target=release_guard, daemon=True)
    guard.start()

    async def pulse() -> None:
        await asyncio.sleep(0)
        heartbeat.set()

    async def run_gate() -> None:
        class Bot:
            self_id = "111"

        await gate.ingress_group_message_gate(Bot(), _event())

    task = asyncio.create_task(run_gate())
    heartbeat_task = asyncio.create_task(pulse())
    try:
        assert await asyncio.wait_for(asyncio.to_thread(started.wait, 5), timeout=6)
        await heartbeat_task
        with pytest.raises(IgnoredException, match="peer alias"):
            await task
    finally:
        release.set()
        if not task.done():
            task.cancel()
        if not heartbeat_task.done():
            heartbeat_task.cancel()
        await asyncio.gather(task, heartbeat_task, return_exceptions=True)
        await asyncio.to_thread(guard.join, 8)

    assert not guard.is_alive()
    assert released_after_heartbeat.is_set()
    assert matched_thread["id"] != get_ident()
    assert str(matched_thread["name"]).startswith(GATE_EXECUTOR_THREAD_PREFIX)
    assert match_calls == 1
    should_yield.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["once", "hosted_claim", "hosted_pass"])
async def test_cancelled_ingress_does_not_continue_to_claim(
    monkeypatch: pytest.MonkeyPatch,
    decision: str,
) -> None:
    redis = BlockingRedis()
    claim = _prepare_gate(monkeypatch, redis, decision)
    loop = asyncio.get_running_loop()
    task_done = Event()
    cancelled_before_release = Event()

    async def run_gate() -> None:
        class Bot:
            self_id = "111"

        await gate.ingress_group_message_gate(Bot(), _event())

    task = asyncio.create_task(run_gate())
    task.add_done_callback(lambda _task: task_done.set())

    def cancel_guard() -> None:
        if redis.started.wait(5):
            loop.call_soon_threadsafe(task.cancel)
            if task_done.wait(2):
                cancelled_before_release.set()
        redis.release.set()

    guard = Thread(target=cancel_guard, daemon=True)
    guard.start()
    try:
        assert await asyncio.wait_for(asyncio.to_thread(redis.started.wait, 5), timeout=6)
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        redis.release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.to_thread(guard.join, 8)

    assert not guard.is_alive()
    assert cancelled_before_release.is_set()
    claim.assert_not_called()

import asyncio
import threading
from types import SimpleNamespace

import pytest

from pallas.product.llm import semantic_style_experiment as exp


@pytest.fixture(autouse=True)
def _clean_experiment_data(tmp_path, monkeypatch):
    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    exp.clear_experiment_data_for_tests()
    yield
    exp.clear_experiment_data_for_tests()


def test_semantic_style_bucket_is_stable_per_group_day() -> None:
    # 2026-09-07 23:59:59 / 2026-09-08 00:00:01（北京时间）跨自然日。
    before_midnight = 1_788_710_399
    after_midnight = before_midnight + 2
    assert exp.semantic_style_day_key(before_midnight) != exp.semantic_style_day_key(after_midnight)
    assert exp.semantic_style_bucket(100, 42, now=before_midnight) == exp.semantic_style_bucket(
        100, 42, now=before_midnight
    )
    # 桶范围
    for bot in range(1, 20):
        for group in range(1, 20):
            assert 0 <= exp.semantic_style_bucket(bot, group, now=1_000_000) < 10


def test_record_exposure_and_settle(tmp_path, monkeypatch) -> None:
    exp.record_semantic_exposure(
        request_id="req-1",
        bot_id=100,
        group_id=42,
        user_id=11,
        bucket=3,
        injection_types=["behavior_pattern"],
        source_ids=["src-1"],
        delivery_source="provider",
        bot_message_id=500,
        delivered_at=1_000,
    )
    exp.mark_exposures_settled({"req-1"})
    # 已结算的不再出现在未结算列表
    assert exp._load_unsettled_exposures() == []


def test_experiment_outcome_and_circuit_trip(tmp_path, monkeypatch) -> None:
    # 未达最小样本：不熔断
    for _ in range(10):
        exp.record_experiment_outcome(
            request_id=f"warm-{_}", bucket=1, target_followup=True, negative=False
        )
    assert not exp.maybe_trip_circuit()

    # 实验 200 回合、对照 20 回合，实验负反馈率显著更高：熔断
    for _ in range(200):
        exp.record_experiment_outcome(
            request_id=f"exp-{_}", bucket=1, target_followup=False, negative=True
        )
    for _ in range(20):
        exp.record_experiment_outcome(
            request_id=f"ctl-{_}", bucket=0, target_followup=True, negative=False
        )

    assert exp.maybe_trip_circuit()
    status = exp.experiment_status()
    assert status["circuit_disabled"] is True
    assert status["circuit_reason"] == "negative_rate_delta"

    # 熔断后注入位关闭
    assert exp.semantic_style_circuit_disabled() is True

    # 人工恢复
    exp.reset_experiment_circuit()
    assert exp.semantic_style_circuit_disabled() is False
    assert exp.maybe_trip_circuit() is False


def test_circuit_not_tripped_when_rates_close(tmp_path, monkeypatch) -> None:
    for _ in range(200):
        exp.record_experiment_outcome(
            request_id=f"exp-ok-{_}", bucket=1, target_followup=True, negative=False
        )
    for _ in range(20):
        exp.record_experiment_outcome(
            request_id=f"ctl-ok-{_}", bucket=0, target_followup=True, negative=False
        )
    assert not exp.maybe_trip_circuit()


@pytest.mark.asyncio
async def test_settlement_marks_actual_rows_and_counts_each_request_once(monkeypatch) -> None:
    exp.record_semantic_exposure(
        request_id="young",
        bot_id=100,
        group_id=42,
        user_id=11,
        bucket=1,
        injection_types=[],
        source_ids=[],
        delivery_source="provider",
        bot_message_id=501,
        delivered_at=950,
    )
    exp.record_semantic_exposure(
        request_id="old",
        bot_id=100,
        group_id=42,
        user_id=11,
        bucket=1,
        injection_types=[],
        source_ids=[],
        delivery_source="provider",
        bot_message_id=502,
        delivered_at=100,
    )

    class Repo:
        async def list_group_messages_after(self, *_args, **_kwargs):
            return [
                SimpleNamespace(message_id=1, user_id=99, plain_text="想得美", raw_message=""),
                SimpleNamespace(message_id=1, user_id=99, plain_text="想得美", raw_message=""),
                SimpleNamespace(message_id=2, user_id=11, plain_text="接着聊", raw_message=""),
            ]

    monkeypatch.setattr("pallas.core.foundation.db.make_message_repository", lambda: Repo())

    assert await exp.settle_pending_semantic_exposures(now=1000) == 1
    assert [item["request_id"] for item in exp._load_unsettled_exposures()] == ["young"]
    status = exp.experiment_status()
    assert status["experiment"] == {"settled": 1, "target_followup": 1}

    exp.record_experiment_outcome(request_id="old", bucket=1, target_followup=True, negative=True)
    assert exp.experiment_status()["experiment"] == {"settled": 1, "target_followup": 1}


async def test_settlement_counts_control_bucket_as_control(tmp_path, monkeypatch) -> None:
    """bucket=0（对照组）的 exposure 必须计入 control，不得因 `0 or 1` 落入 experiment。"""
    exp.record_semantic_exposure(
        request_id="ctl-1",
        bot_id=100,
        group_id=42,
        user_id=11,
        bucket=0,
        injection_types=[],
        source_ids=[],
        delivery_source="provider",
        bot_message_id=501,
        delivered_at=900,
    )

    class Repo:
        async def list_group_messages_after(self, *_args, **_kwargs):
            return [SimpleNamespace(message_id=1, user_id=11, plain_text="接着聊", raw_message="")]

    monkeypatch.setattr("pallas.core.foundation.db.make_message_repository", lambda: Repo())

    assert await exp.settle_pending_semantic_exposures(now=1000) == 1
    status = exp.experiment_status()
    assert status["control"] == {"settled": 1, "target_followup": 1}
    assert status["experiment"] == {}


@pytest.mark.asyncio
async def test_settlement_ignores_followups_after_window(monkeypatch) -> None:
    """投递后 90 秒窗口外的消息不计入 target_followup / negative。"""
    exp.record_semantic_exposure(
        request_id="win",
        bot_id=100,
        group_id=42,
        user_id=11,
        bucket=1,
        injection_types=[],
        source_ids=[],
        delivery_source="provider",
        bot_message_id=501,
        delivered_at=1000,
    )

    class Repo:
        async def list_group_messages_after(self, *_args, **_kwargs):
            return [
                SimpleNamespace(message_id=1, user_id=99, plain_text="随便聊聊", raw_message="", time=1050),
                SimpleNamespace(message_id=2, user_id=11, plain_text="想得美", raw_message="", time=2000),
            ]

    monkeypatch.setattr("pallas.core.foundation.db.make_message_repository", lambda: Repo())

    assert await exp.settle_pending_semantic_exposures(now=1200) == 1
    assert exp.experiment_status()["experiment"] == {"settled": 1}


@pytest.mark.asyncio
async def test_settlement_counts_followup_at_window_boundary(monkeypatch) -> None:
    """恰好落在 delivered_at + 90s 的消息仍在窗口内。"""
    exp.record_semantic_exposure(
        request_id="edge",
        bot_id=100,
        group_id=42,
        user_id=11,
        bucket=1,
        injection_types=[],
        source_ids=[],
        delivery_source="provider",
        bot_message_id=501,
        delivered_at=1000,
    )

    class Repo:
        async def list_group_messages_after(self, *_args, **_kwargs):
            return [
                SimpleNamespace(message_id=1, user_id=11, plain_text="想得美", raw_message="", time=1090),
            ]

    monkeypatch.setattr("pallas.core.foundation.db.make_message_repository", lambda: Repo())

    assert await exp.settle_pending_semantic_exposures(now=1200) == 1
    assert exp.experiment_status()["experiment"] == {
        "settled": 1,
        "target_followup": 1,
        "negative": 1,
    }


@pytest.mark.asyncio
async def test_settlement_loads_exposures_off_event_loop(monkeypatch) -> None:
    loop_thread = threading.get_ident()
    loader_threads: list[int] = []
    monkeypatch.setattr(exp, "_load_unsettled_exposures", lambda: loader_threads.append(threading.get_ident()) or [])

    assert await exp.settle_pending_semantic_exposures(now=1000) == 0

    assert loader_threads
    assert loader_threads[0] != loop_thread


@pytest.mark.asyncio
async def test_settlement_preserves_exposures_appended_while_query_is_pending(monkeypatch) -> None:
    exp.record_semantic_exposure(
        request_id="old",
        bot_id=100,
        group_id=42,
        user_id=11,
        bucket=1,
        injection_types=[],
        source_ids=[],
        delivery_source="provider",
        bot_message_id=501,
        delivered_at=100,
    )
    query_started = asyncio.Event()
    release_query = asyncio.Event()

    class Repo:
        async def list_group_messages_after(self, *_args, **_kwargs):
            query_started.set()
            await release_query.wait()
            return []

    monkeypatch.setattr("pallas.core.foundation.db.make_message_repository", lambda: Repo())
    settlement = asyncio.create_task(exp.settle_pending_semantic_exposures(now=1000))
    await query_started.wait()
    await asyncio.to_thread(
        exp.record_semantic_exposure,
        request_id="new",
        bot_id=100,
        group_id=42,
        user_id=12,
        bucket=1,
        injection_types=[],
        source_ids=[],
        delivery_source="provider",
        bot_message_id=502,
        delivered_at=990,
    )
    release_query.set()

    assert await settlement == 1
    assert [item["request_id"] for item in exp._load_unsettled_exposures()] == ["new"]

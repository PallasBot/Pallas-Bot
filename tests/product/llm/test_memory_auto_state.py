from __future__ import annotations

import time

import pytest

from pallas.product.llm.memory import auto_state


@pytest.fixture(autouse=True)
def _auto_state_tmp_path(monkeypatch, tmp_path):
    monkeypatch.setenv("PALLAS_MEMORY_AUTO_STATE_PATH", str(tmp_path / "memory_auto_state.json"))
    yield
    auto_state.clear_memory_auto_state_for_tests()


def test_cooldown_is_shared_by_scope_and_expires(monkeypatch) -> None:
    now = 10_000.0
    monkeypatch.setattr(auto_state.time, "time", lambda: now)
    assert auto_state.cooldown_ok(1, 2, cooldown_sec=60, scope="episode") is True
    auto_state.mark_cooldown(1, 2, scope="episode")
    assert auto_state.cooldown_ok(1, 2, cooldown_sec=60, scope="episode") is False
    assert auto_state.cooldown_ok(1, 2, cooldown_sec=60, scope="summary") is True
    assert auto_state.cooldown_ok(1, 2, cooldown_sec=0, scope="episode") is True
    now += 61
    assert auto_state.cooldown_ok(1, 2, cooldown_sec=60, scope="episode") is True


def test_summary_signature_and_inflight_lease() -> None:
    assert auto_state.summary_signature_matches(1, 2, "sig-a") is False
    auto_state.remember_summary_signature(1, 2, "sig-a")
    assert auto_state.summary_signature_matches(1, 2, "sig-a") is True
    assert auto_state.summary_signature_matches(1, 2, "sig-b") is False
    assert auto_state.summary_signature_matches(1, 3, "sig-a") is False

    assert auto_state.acquire_summary_inflight(1, 2, ttl_sec=60) is True
    assert auto_state.summary_inflight_active(1, 2) is True
    assert auto_state.acquire_summary_inflight(1, 2, ttl_sec=60) is False
    assert auto_state.acquire_summary_inflight(1, 3, ttl_sec=60) is True
    auto_state.release_summary_inflight(1, 2)
    assert auto_state.summary_inflight_active(1, 2) is False
    assert auto_state.acquire_summary_inflight(1, 2, ttl_sec=60) is True


def test_expired_inflight_lease_is_reclaimed(monkeypatch) -> None:
    now = 20_000.0
    monkeypatch.setattr(auto_state.time, "time", lambda: now)
    assert auto_state.acquire_summary_inflight(1, 2, ttl_sec=10) is True
    now += 11
    assert auto_state.summary_inflight_active(1, 2) is False
    assert auto_state.acquire_summary_inflight(1, 2, ttl_sec=10) is True
    snapshot = auto_state.auto_state_snapshot()
    assert snapshot["in_flight"] == 1


def test_corrupt_state_degrades_without_raising(tmp_path, monkeypatch) -> None:
    path = tmp_path / "memory_auto_state.json"
    path.write_text("{bad", encoding="utf-8")
    monkeypatch.setenv("PALLAS_MEMORY_AUTO_STATE_PATH", str(path))
    assert auto_state.cooldown_ok(1, 2, cooldown_sec=60) is True
    assert auto_state.summary_signature_matches(1, 2, "sig") is False
    assert time.time() > 0

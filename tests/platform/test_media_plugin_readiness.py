"""Effective plugin connection readiness without activating plugins or exposing their config."""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

from pallas.console.webui import media_plugin_readiness as readiness


@pytest.fixture
def plugin_runtime(monkeypatch):
    sing = SimpleNamespace(
        sing_endpoint="/api/sing",
        request_endpoint="/api/request",
        play_endpoint="/api/play",
        base="http://test-origin:9099",
    )
    tts = SimpleNamespace(tts_endpoint="/v1/tts", tts_route="sidecar", base=sing.base)
    monkeypatch.setitem(
        sys.modules,
        "pallas_plugin_sing.config",
        SimpleNamespace(get_sing_config=lambda: sing, sing_server_url=lambda cfg: cfg.base),
    )
    monkeypatch.setitem(
        sys.modules,
        "pallas_plugin_tts.config",
        SimpleNamespace(get_tts_config=lambda: tts, tts_server_url=lambda cfg: cfg.base),
    )
    monkeypatch.setattr(readiness, "loaded_extra_plugin_ids", lambda _: ["sing", "tts"])
    return sing, tts


def test_aligned_routes(plugin_runtime):
    rows = readiness.plugin_effective_connection_checks("http://TEST-ORIGIN:9099/")
    assert set(rows) == {"sing", "tts", "request", "play"}
    assert all(row.status == "ok" and row.required and row.action is None for row in rows.values())


def test_independent_connection(plugin_runtime):
    _, tts = plugin_runtime
    tts.base = "https://different-host:9099"
    rows = readiness.plugin_effective_connection_checks("http://test-origin:9099")
    assert rows["tts"].status == "failed"
    assert rows["tts"].action == "configure_runtime"
    assert "different-host" not in rows["tts"].reason
    assert all(rows[cap].status == "ok" for cap in ("sing", "request", "play"))


def test_unloaded_runtime_stays_unknown(plugin_runtime, monkeypatch):
    monkeypatch.setattr(readiness, "loaded_extra_plugin_ids", lambda _: ["tts"])
    rows = readiness.plugin_effective_connection_checks("http://test-origin:9099")
    assert rows["tts"].status == "ok"
    assert all(rows[cap].status == "unknown" for cap in ("sing", "request", "play"))


def test_missing_runtime_module(plugin_runtime, monkeypatch):
    monkeypatch.delitem(sys.modules, "pallas_plugin_tts.config")
    rows = readiness.plugin_effective_connection_checks("http://test-origin:9099")
    assert rows["tts"].status == "unknown"
    assert rows["sing"].status == "ok"


@pytest.mark.parametrize(
    "base", ["not a URL", "http://user:secret@test-origin:9099", "http://test-origin:9099?token=x"]
)
def test_invalid_expected_base(plugin_runtime, base):
    rows = readiness.plugin_effective_connection_checks(base)
    assert all(row.status == "unknown" for row in rows.values())
    assert "secret" not in str(rows)
    assert "token=x" not in str(rows)


def test_cloud_mode_fails_even_on_aligned_origin(plugin_runtime):
    _, tts = plugin_runtime
    tts.tts_route = "cloud"
    rows = readiness.plugin_effective_connection_checks("http://test-origin:9099")
    assert rows["tts"].status == "failed"
    assert rows["sing"].status == "ok"


@pytest.mark.parametrize("endpoint", ["v1/tts/", " /api/tts ", " ", ""])
def test_tts_normalized_direct_route(plugin_runtime, endpoint):
    _, tts = plugin_runtime
    tts.tts_endpoint = endpoint
    assert readiness.plugin_effective_connection_checks(tts.base)["tts"].status == "ok"


@pytest.mark.parametrize("endpoint", ["/api/request/", "api/request", "/custom/private-token", "/api/play"])
def test_unverified_raw_request_endpoint(plugin_runtime, endpoint):
    sing, _ = plugin_runtime
    sing.request_endpoint = endpoint
    rows = readiness.plugin_effective_connection_checks(sing.base)
    assert rows["request"].status == "unknown"
    assert "private-token" not in str(rows)
    assert rows["play"].status == rows["sing"].status == rows["tts"].status == "ok"


def test_actual_invalid_base_unknown(plugin_runtime):
    sing, _ = plugin_runtime
    sing.base = "http://secret@example.test"
    rows = readiness.plugin_effective_connection_checks("http://test-origin:9099")
    assert all(rows[cap].status == "unknown" for cap in ("sing", "request", "play"))
    assert "secret" not in str(rows)

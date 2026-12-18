"""Credential alignment is fill-only, local-only, redacted, and recoverable."""

from __future__ import annotations

import json
import os
import stat
from typing import TYPE_CHECKING

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from pallas.console.webui import media_token_sync as sync

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def managed(monkeypatch, tmp_path):
    root = tmp_path / "managed"
    root.mkdir()
    (root / ".env.example").write_text("# media\n# PALLAS_AI_API_TOKEN=\nUVICORN_PORT=9099\n", encoding="utf-8")
    (root / ".pallas-managed").touch()
    ext = tmp_path / "data" / "ai_extension.json"
    webui = tmp_path / "data" / "webui.json"
    export = tmp_path / "config" / "export.toml"
    ext.parent.mkdir()
    export.parent.mkdir()
    monkeypatch.setattr(sync, "managed_ai_root", lambda: root)
    monkeypatch.setattr(sync, "resolve_ai_repo_root", lambda: root)
    monkeypatch.setattr(sync, "is_managed_ai_root", lambda path: path == root)
    monkeypatch.setattr(sync, "running_in_docker", lambda: False)
    monkeypatch.setattr(sync, "resolve_configured_ai_endpoint", lambda: ("127.0.0.1", 9099))
    monkeypatch.setattr(sync, "resolve_ai_listen_port", lambda _root: 9099)
    monkeypatch.setattr(sync, "ai_extension_config_path", lambda: ext)
    monkeypatch.setattr(sync.repo_settings, "repo_webui_settings_path", lambda: webui)
    monkeypatch.setattr(sync, "repo_webui_export_toml_path", lambda: export)
    monkeypatch.setattr(sync.repo_settings, "repo_config_path", lambda: tmp_path / "config" / "pallas.toml")
    monkeypatch.setattr(sync.repo_settings, "repo_env_path", lambda: tmp_path / "legacy.env")
    monkeypatch.setattr(sync.secrets, "token_urlsafe", lambda _size: "generated-fixture")
    monkeypatch.setattr(sync, "service_running", lambda *_: False)

    def stopped(*_args, **_kwargs):
        raise ConnectionRefusedError

    monkeypatch.setattr(sync.socket, "create_connection", stopped)
    # Restore process env even when the implementation fills missing values.
    for key in (
        "TTS_API_TOKEN",
        "PALLAS_AI_API_TOKEN",
        "API_BEARER_TOKEN",
        "api_bearer_token",
        "AI_SERVER_HOST",
        "AI_SERVER_PORT",
    ):
        monkeypatch.setenv(key, "")
    return root, ext, webui, export


def assert_three_stores(paths, expected):
    root, ext, webui, _export = paths
    assert expected in sync.dotenv_tokens((root / ".env").read_text(), sync._AI_KEYS)
    assert json.loads(ext.read_text())["token"] == expected
    assert json.loads(webui.read_text())["env"]["TTS_API_TOKEN"] == expected
    assert os.environ["TTS_API_TOKEN"] == expected


def test_empty_managed_install_generates_once_and_fills_three_stores(managed):
    result = sync.align_managed_media_token()
    assert result.model_dump() == {"changed": True, "generated": True, "restart_required": True}
    assert "generated-fixture" not in result.model_dump_json()
    assert_three_stores(managed, "generated-fixture")
    root, ext, webui, export = managed
    if os.name != "nt":
        for path in (root / ".env", ext, webui, export):
            assert stat.S_IMODE(path.stat().st_mode) & 0o077 == 0
    repeat = sync.align_managed_media_token()
    assert repeat.model_dump() == {"changed": False, "generated": False, "restart_required": False}
    assert_three_stores(managed, "generated-fixture")


def test_preserves_existing_value_and_unrelated_config(managed):
    root, ext, webui, _export = managed
    (root / ".env").write_text(
        "API_BEARER_TOKEN=existing-Fixture\n# keep\nUVICORN_PORT=9099\nPALLAS_AI_API_TOKEN=\n", encoding="utf-8"
    )
    ext.write_text(json.dumps({"base_url": "http://localhost:9099", "api_prefix": "/v1", "extra": 12}))
    webui.write_text(json.dumps({"env": {"OTHER_SETTING": "keep"}, "unrelated": "value"}))
    result = sync.align_managed_media_token()
    assert result.changed
    assert not result.generated
    assert_three_stores(managed, "existing-Fixture")
    assert json.loads(ext.read_text())["extra"] == 12
    assert json.loads(ext.read_text())["api_prefix"] == "/v1"
    assert json.loads(webui.read_text())["env"]["OTHER_SETTING"] == "keep"
    assert json.loads(webui.read_text())["unrelated"] == "value"
    assert "# keep" in (root / ".env").read_text()
    assert "PALLAS_AI_API_TOKEN=existing-Fixture" in (root / ".env").read_text()


@pytest.mark.parametrize("external", [False, True])
def test_rejects_conflict_or_remote_target_without_overwrite(managed, external):
    root, ext, webui, export = managed
    sidecar = root / ".env"
    sidecar.write_text("PALLAS_AI_API_TOKEN=sidecar-Fixture\n")
    ext.write_text(
        json.dumps({
            "base_url": "http://remote.test:9099" if external else "http://localhost:9099",
            "token": "other-Fixture" if not external else "",
        })
    )
    originals = [p.read_bytes() for p in (sidecar, ext)]
    with pytest.raises(sync.MediaTokenSyncError) as failure:
        sync.align_managed_media_token()
    assert failure.value.status_code == 409
    assert "Fixture" not in str(failure.value)
    assert [p.read_bytes() for p in (sidecar, ext)] == originals
    assert not webui.exists()
    assert not export.exists()


def test_hidden_legacy_token_is_reused_not_replaced(managed):
    legacy = sync.repo_settings.repo_env_path()
    legacy.write_text("TTS_API_TOKEN=legacy-fixture\n")
    result = sync.align_managed_media_token()
    assert result.changed
    assert not result.generated
    assert_three_stores(managed, "legacy-fixture")


def test_atomic_write_failure_restores_all_files_and_retry_safe(managed, monkeypatch):
    root, ext, webui, export = managed
    ext.write_text('{"base_url":"http://127.0.0.1:9099","keep":true}\n')
    webui.write_text('{"env":{"OTHER":"keep"}}\n')
    export.write_text("# previous export\n")
    originals = [p.read_bytes() for p in (ext, webui, export)]
    original_write = sync.private_replace
    failed = False

    def fail_at_export(path: Path, content: bytes, mode=0o600):
        nonlocal failed
        if path == export and not failed:
            failed = True
            raise OSError("fixture secret not exposed")
        return original_write(path, content, mode)

    monkeypatch.setattr(sync, "private_replace", fail_at_export)
    with pytest.raises(sync.MediaTokenSyncError) as failure:
        sync.align_managed_media_token()
    assert failure.value.status_code == 503
    assert "fixture" not in str(failure.value)
    assert not (root / ".env").exists()
    assert [p.read_bytes() for p in (ext, webui, export)] == originals
    assert os.environ["TTS_API_TOKEN"] == ""
    result = sync.align_managed_media_token()
    assert result.changed
    assert_three_stores(managed, "generated-fixture")


def test_explicit_repair_route_returns_redacted_summary_and_conflict(managed, monkeypatch):
    from packages.pb_webui import ai_extension_api
    from packages.pb_webui.config import Config

    monkeypatch.setattr(ai_extension_api, "check_pallas_write_token", lambda *_args, **_kwargs: None)
    app = FastAPI()
    router = APIRouter()
    ai_extension_api.register_ai_extension_router(router, x="/api", plugin_config=Config())
    app.include_router(router)
    with TestClient(app) as client:
        response = client.post("/api/ai-extension/runtime/token/align")
        assert response.status_code == 200
        assert response.json()["data"] == {"changed": True, "generated": True, "restart_required": True}
        assert "generated-fixture" not in response.text
        _, ext, _, _ = managed
        raw = json.loads(ext.read_text())
        raw["token"] = "different-fixture"
        ext.write_text(json.dumps(raw))
        rejected = client.post("/api/ai-extension/runtime/token/align")
        assert rejected.status_code == 409
        assert "different-fixture" not in rejected.text
        assert "generated-fixture" not in rejected.text


@pytest.mark.parametrize("prepare_capabilities", [[], ["sing", "tts"]])
def test_opt_in_bootstrap_aligns_first_and_redacts_logs(managed, monkeypatch, prepare_capabilities):
    import time

    from packages.pb_webui import ai_extension_api
    from packages.pb_webui.config import Config
    from pallas.console.cli import ai_install, ai_ops, ai_supervisor
    from pallas.console.webui import (
        ai_install_progress,
        ai_install_writeback,
        media_capability_prepare,
        media_install_preflight,
    )
    from pallas.core.platform.ai_callback import ai_bearer

    async def prepare(job, chosen):
        assert job.result["runtime_verified"] is True
        assert chosen == prepare_capabilities
        job.result["capability_preparation"] = {"selected": chosen}
        job.push("running", "核对能力", step="capabilities")

    monkeypatch.setattr(media_capability_prepare, "prepare_media_capabilities", prepare)
    root, _extension, _webui, _export = managed
    monkeypatch.setattr(ai_extension_api, "check_pallas_write_token", lambda *_a, **_kw: None)
    monkeypatch.setattr(ai_install, "forbid_ai_clone", lambda: False)
    monkeypatch.setattr(ai_ops, "resolve_ai_repo_root", lambda: root)
    monkeypatch.setattr(
        media_install_preflight,
        "install_preflight",
        lambda **_kw: media_install_preflight.InstallPreflight([], ("fixture",)),
    )
    monkeypatch.setattr(ai_install_writeback, "apply_ai_install_connection_writeback", dict)
    monkeypatch.setattr(ai_bearer, "resolve_ai_bearer_token", lambda: os.environ["TTS_API_TOKEN"])
    monkeypatch.setattr(
        ai_supervisor,
        "ai_runtime_status",
        lambda **_kw: {"running": True, "health": {"ok": True, "body_preview": "generated-fixture"}},
    )

    def bootstrap(**kwargs):
        assert_three_stores(managed, "generated-fixture")
        kwargs["on_output_line"]("bootstrap log generated-fixture")
        return 0, "combined log generated-fixture"

    monkeypatch.setattr(ai_install, "run_ai_bootstrap_captured", bootstrap)
    app = FastAPI()
    router = APIRouter()
    ai_extension_api.register_ai_extension_router(router, x="/api", plugin_config=Config())
    app.include_router(router)
    try:
        with TestClient(app) as client:
            started = client.post(
                "/api/ai-extension/install",
                json={
                    "action": "bootstrap",
                    "prepare_media_token": True,
                    "prepare_capabilities": prepare_capabilities,
                },
            )
            assert started.status_code == 200
            job_id = started.json()["data"]["job_id"]
            for _ in range(200):
                response = client.get(f"/api/ai-extension/install/jobs/{job_id}")
                job = response.json()["data"]
                if job["phase"] in ("done", "failed"):
                    break
                time.sleep(0.005)
            assert job["phase"] == "done"
            assert job["result"]["token_alignment"]["generated"] is True
            if prepare_capabilities:
                assert job["result"]["capability_preparation"]["selected"] == prepare_capabilities
                assert job["step"] == "capabilities"
            else:
                assert "capability_preparation" not in job["result"]
            assert "generated-fixture" not in response.text
            events = client.get(f"/api/ai-extension/install/jobs/{job_id}/stream")
            assert "generated-fixture" not in events.text
            assert '"step": "token"' in events.text
    finally:
        if "job_id" in locals():
            ai_install_progress._JOBS.pop(job_id, None)


def test_running_service_never_gets_new_token_or_unverified_repair(managed, monkeypatch):
    monkeypatch.setattr(sync, "service_running", lambda *_: True)
    with pytest.raises(sync.MediaTokenSyncError) as failure:
        sync.align_managed_media_token()
    assert "先停止服务" in str(failure.value)
    root, ext, webui, export = managed
    assert not (root / ".env").exists()
    assert not ext.exists()
    assert not webui.exists()
    assert not export.exists()
    assert os.environ["TTS_API_TOKEN"] == ""


def test_running_service_must_prove_bearer_before_existing_token_alignment(managed, monkeypatch):
    import httpx

    class Connected:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

    root, ext, webui, _export = managed
    ext.write_text(json.dumps({"base_url": "http://127.0.0.1:9099", "token": "existing-fixture"}))
    monkeypatch.setattr(sync.socket, "create_connection", lambda *_args, **_kwargs: Connected())
    real_client = httpx.Client
    calls = []
    protected = False

    def handle(request):
        calls.append(request.headers.get("Authorization"))
        if not protected:
            return httpx.Response(200)  # old/unprotected endpoint is not proof
        return httpx.Response(401 if request.headers.get("Authorization") is None else 200)

    monkeypatch.setattr(
        sync.httpx, "Client", lambda **kwargs: real_client(**kwargs, transport=httpx.MockTransport(handle))
    )
    with pytest.raises(sync.MediaTokenSyncError, match="先停止服务"):
        sync.align_managed_media_token()
    assert calls == [None]
    assert not (root / ".env").exists()
    assert not webui.exists()
    protected = True
    result = sync.align_managed_media_token()
    assert result.changed
    assert not result.generated
    assert calls == [None, None, "Bearer existing-fixture"]
    assert_three_stores(managed, "existing-fixture")

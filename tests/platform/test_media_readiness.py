"""Media readiness uses observed evidence and does not turn unknown into missing/ready."""

from __future__ import annotations

from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from packages.pb_webui.ai_extension_api import register_ai_extension_router
from packages.pb_webui.console_read_cache import drop_read_cache
from pallas.console.webui import media_readiness as readiness
from pallas.console.webui import ai_install_progress
from pallas.product.llm import media_assets, media_models


@pytest.fixture
def facts(monkeypatch, tmp_path):
    root = tmp_path / "runtime"
    root.mkdir()
    runtime = {
        "health": {"ok": True},
        "services": {"media": {"running": True}, "fast": {"running": True}},
        "callback": {"aligned": True, "probe": {"ok": True}},
    }
    assets = {
        "ok": True,
        "status_code": 200,
        "download_allowed": True,
        "media_packages_enabled": {"sing": True, "tts": True},
        "assets": {
            "sing_pallas": {"ready": False},
            "sing_pretrain": {"ready": True},
            "tts": {"ready": True},
        },
    }
    monkeypatch.setattr(readiness, "runtime_snapshot", lambda: (False, root, runtime))
    monkeypatch.setattr(readiness, "resolve_ai_bearer_token", lambda: "fixture-token")
    monkeypatch.setattr(
        readiness,
        "plugin_snapshot",
        lambda: (
            {cap: readiness.check("extension", "Bot 插件", "ok", "已加载") for cap in ("sing", "tts")},
            "fixture-token",
        ),
    )
    monkeypatch.setattr(
        readiness, "redis_snapshot", lambda root: readiness.check("redis", "任务队列", "ok", "队列可达")
    )
    monkeypatch.setattr(
        readiness,
        "ncm_check",
        AsyncMock(return_value=readiness.check("ncm", "网易云", "missing", "未登录", required=False)),
    )
    monkeypatch.setattr(readiness, "fetch_media_assets_status", AsyncMock(return_value=assets))
    monkeypatch.setattr(readiness.shutil, "which", lambda _name: "/fixture/bin")
    monkeypatch.setattr(readiness, "resolve_bash", lambda: "/fixture/bash")
    monkeypatch.setattr(readiness, "local_port_check", lambda *_: readiness.check("port", "服务端口", "ok", "测试"))
    return runtime, assets, root


def capability(payload, id):
    return next(item for item in payload.capabilities if item.id == id)


def check_row(cap, id):
    return next(item for item in cap.checks if item.id == id)


@pytest.mark.asyncio
async def test_healthy_http_missing_sing_model_does_not_mark_all_capabilities_ready(facts):
    payload = await readiness.media_readiness()
    assert capability(payload, "sing").state == "missing"
    assert check_row(capability(payload, "sing"), "sing_pallas").action == "download_assets"
    assert capability(payload, "tts").state == "unknown"
    assert capability(payload, "request").state == "unknown"  # optional NCM login
    assert capability(payload, "play").state == "unknown"
    assert "fixture-token" not in payload.model_dump_json()


@pytest.mark.asyncio
async def test_remote_worker_and_assets_unverified_do_not_use_local_pid_or_tools(monkeypatch, facts):
    _runtime, assets, _root = facts
    monkeypatch.setattr(readiness, "runtime_snapshot", lambda: (True, None, {"health": {"ok": True}}))
    monkeypatch.setattr(
        readiness, "redis_snapshot", lambda root: readiness.check("redis", "任务队列", "unknown", "远端")
    )
    assets["assets"]["sing_pallas"]["ready"] = True
    payload = await readiness.media_readiness()
    assert payload.mode == "connect"
    assert capability(payload, "sing").state == "unknown"
    assert check_row(capability(payload, "sing"), "media_worker").status == "unknown"
    assert check_row(capability(payload, "sing"), "callback").status == "unknown"
    assert {item.id for item in payload.preflight} == {"platform", "deployment"}


@pytest.mark.asyncio
async def test_auth_error_never_changes_unknown_assets_to_missing(monkeypatch, facts):
    monkeypatch.setattr(
        readiness, "fetch_media_assets_status", AsyncMock(return_value={"ok": False, "status_code": 401})
    )
    payload = await readiness.media_readiness()
    sing = capability(payload, "sing")
    assert sing.state == "error"
    assert check_row(sing, "token").action == "configure_token"
    assert check_row(sing, "sing_pallas").status == "unknown"


@pytest.mark.asyncio
async def test_stopped_service_skips_remote_assets_and_login_checks(monkeypatch, facts):
    runtime, _assets, _root = facts
    runtime["health"] = {"ok": False}
    runtime["services"]["media"]["running"] = False
    assets_probe = AsyncMock()
    login_probe = AsyncMock()
    monkeypatch.setattr(readiness, "fetch_media_assets_status", assets_probe)
    monkeypatch.setattr(readiness, "ncm_check", login_probe)
    payload = await readiness.media_readiness()
    assert capability(payload, "tts").state == "stopped"
    assets_probe.assert_not_awaited()
    login_probe.assert_not_awaited()


@pytest.mark.asyncio
async def test_media_asset_read_and_write_share_bearer_and_do_not_replay(monkeypatch):
    requests = []

    def handle(request):
        requests.append(request)
        if request.method == "GET":
            return httpx.Response(401, json={"detail": "invalid token"})
        return httpx.Response(409, json={"detail": "denied"})

    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(handle)

    def client(*args, **kwargs):
        assert kwargs["follow_redirects"] is False
        assert kwargs["trust_env"] is False
        return real_client(*args, **kwargs, transport=transport)

    monkeypatch.setattr(media_assets.httpx, "AsyncClient", client)
    monkeypatch.setattr(media_assets, "ai_media_assets_base", lambda *_args: "http://example.test/api/media/assets")
    monkeypatch.setattr(media_assets, "ai_bearer_headers", lambda: {"Authorization": "Bearer fixture-token"})
    result = await media_assets.fetch_media_assets_status()
    assert result["ok"] is False and result["status_code"] == 401
    with pytest.raises(PermissionError, match="denied"):
        await media_assets.start_media_assets_download(assets=["tts"])
    with pytest.raises(PermissionError, match="denied"):
        await media_assets.delete_media_assets(assets=["tts"])
    assert [req.method for req in requests] == ["GET", "POST", "POST"]
    assert all(req.headers.get("Authorization") == "Bearer fixture-token" for req in requests)


def test_readiness_route_returns_typed_data(monkeypatch, facts):
    from packages.pb_webui.config import Config

    drop_read_cache(("ai_extension_readiness",))
    try:
        app = FastAPI()
        router = APIRouter()
        register_ai_extension_router(router, x="/api", plugin_config=Config())
        app.include_router(router)
        with TestClient(app) as client:
            response = client.get("/api/ai-extension/readiness")
        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is True
        assert body["data"]["capabilities"][0]["state"] == "missing"
        assert "fixture-token" not in response.text
    finally:
        drop_read_cache(("ai_extension_readiness",))


@pytest.mark.asyncio
async def test_install_job_sse_has_structured_failed_step():
    job = ai_install_progress.create_ai_install_job("bootstrap")
    try:

        def runner(job):
            job.push("running", "正在初始化", step="bootstrap")
            job.push("failed", error="依赖安装失败")

        await ai_install_progress.run_ai_install_job(job, runner)
        assert job.as_dict()["step"] == "bootstrap"
        stream = "".join([chunk async for chunk in ai_install_progress.iter_ai_install_job_sse(job.job_id)])
        assert '"step": "bootstrap"' in stream
        assert '"phase": "failed"' in stream
    finally:
        ai_install_progress._JOBS.pop(job.job_id, None)


def test_install_preflight_checks_only_needed_tools(monkeypatch, tmp_path):
    monkeypatch.setattr(readiness, "resolve_ai_repo_root", lambda: None)
    monkeypatch.setattr(readiness.shutil, "which", lambda name: "/fixture/git" if name == "git" else None)
    monkeypatch.setattr(readiness, "resolve_bash", lambda: None)
    clone_checks = readiness.installation_prerequisites("clone")
    assert [(item.id, item.status) for item in clone_checks] == [("git", "ok")]
    bootstrap_checks = readiness.installation_prerequisites("clone_and_bootstrap")
    assert {item.id for item in bootstrap_checks if item.status == "missing"} == {"uv", "bash"}


def test_install_preflight_failure_and_remote_guard_via_api(monkeypatch, tmp_path):
    import time
    from packages.pb_webui import ai_extension_api
    from packages.pb_webui.config import Config
    from pallas.console.cli import ai_install, ai_ops

    monkeypatch.setattr(ai_extension_api, "check_pallas_write_token", lambda *_a, **_kw: None)
    monkeypatch.setattr(ai_install, "forbid_ai_clone", lambda: False)
    monkeypatch.setattr(ai_ops, "resolve_ai_repo_root", lambda: tmp_path)
    monkeypatch.setattr(
        readiness,
        "installation_prerequisites",
        lambda _action: [readiness.check("uv", "依赖管理器", "missing", "没有 uv")],
    )

    # No bootstrap must be started if preflight failed.
    def fail_if_called(*_args, **_kwargs):
        pytest.fail("bootstrap should not start after preflight fails")

    monkeypatch.setattr(ai_install, "run_ai_bootstrap_captured", fail_if_called)
    app = FastAPI()
    router = APIRouter()
    register_ai_extension_router(router, x="/api", plugin_config=Config())
    app.include_router(router)
    try:
        with TestClient(app) as client:
            started = client.post("/api/ai-extension/install", json={"action": "bootstrap"})
            assert started.status_code == 200
            job_id = started.json()["data"]["job_id"]
            for _ in range(200):
                job = client.get(f"/api/ai-extension/install/jobs/{job_id}").json()["data"]
                if job["phase"] == "failed":
                    break
                time.sleep(0.005)
            assert job["phase"] == "failed"
            assert job["step"] == "preflight"
            assert job["result"]["preflight"][0]["id"] == "uv"
            monkeypatch.setattr(ai_install, "forbid_ai_clone", lambda: True)
            rejected = client.post("/api/ai-extension/install", json={"action": "bootstrap"})
            assert rejected.status_code == 409
    finally:
        if "job_id" in locals():
            ai_install_progress._JOBS.pop(job_id, None)


@pytest.mark.asyncio
async def test_voice_and_model_defaults_proxy_reuses_authenticated_request(monkeypatch):
    request = AsyncMock(return_value=httpx.Response(200, json={"voices": []}))
    monkeypatch.setattr(media_models, "media_asset_request", request)
    monkeypatch.setattr(media_models, "ai_media_models_base", lambda *_: "http://fixture/api/media/models")
    assert await media_models.fetch_tts_voices() == {"voices": []}
    request.assert_awaited_once_with("GET", "http://fixture/api/media/models/tts/voices", timeout_sec=12.0)
    request.reset_mock()
    await media_models.put_sing_defaults({"speaker": "fixture"})
    request.assert_awaited_once_with(
        "PUT", "http://fixture/api/media/models/sing/defaults", body={"speaker": "fixture"}, timeout_sec=12.0
    )


def test_install_snapshot_after_restart_never_replays_and_never_copies_logs(monkeypatch, tmp_path):
    snapshot = tmp_path / "install.json"
    monkeypatch.setattr(ai_install_progress, "_install_snapshot_path", lambda: snapshot)
    job = ai_install_progress.create_ai_install_job("bootstrap")
    try:
        job.push("running", "hidden input", step="bootstrap", line="hidden command line")
        assert "hidden" not in snapshot.read_text()
        ai_install_progress._JOBS.pop(job.job_id)
        restored = ai_install_progress.get_ai_install_job(job.job_id)
        assert restored is not None and restored.phase == "failed"
        assert restored.step == "bootstrap" and not restored.log_lines
        assert "重启" in restored.error
    finally:
        ai_install_progress._JOBS.pop(job.job_id, None)


def test_install_plan_revalidates_and_reuses_active_job(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from packages.pb_webui import ai_extension_api
    from packages.pb_webui.config import Config
    from pallas.console.cli import ai_install

    now = [100.0]
    rev = [(1,)]
    monkeypatch.setattr(ai_extension_api, "time", SimpleNamespace(monotonic=lambda: now[0], time=lambda: now[0]))
    monkeypatch.setattr(ai_extension_api, "_install_config_revision", lambda: rev[0])
    monkeypatch.setattr(ai_extension_api, "check_pallas_write_token", lambda *_a, **_kw: None)
    monkeypatch.setattr(ai_install, "forbid_ai_clone", lambda **_kw: False)
    monkeypatch.setattr(readiness, "installation_prerequisites", lambda _action: [])
    monkeypatch.setattr(ai_install_progress, "_JOBS", {})
    monkeypatch.setattr(ai_install_progress, "_install_snapshot_path", lambda: tmp_path / "install.json")
    monkeypatch.setattr(ai_install_progress, "run_ai_install_job", AsyncMock())

    app = FastAPI()
    router = APIRouter()
    register_ai_extension_router(router, x="/api", plugin_config=Config())
    app.include_router(router)
    base = "/api/ai-extension/install"
    options = {"action": "bootstrap", "no_start": True}

    with TestClient(app) as client:

        def preview():
            response = client.post(base + "/plan", json=options)
            assert response.status_code == 200
            return response.json()["data"]["plan_id"]

        expired = preview()
        assert not ai_install_progress._JOBS
        now[0] += 301
        assert client.post(base, json={**options, "plan_id": expired}).status_code == 409
        changed = preview()
        rev[0] = (2,)
        assert client.post(base, json={**options, "plan_id": changed}).status_code == 409
        valid = preview()
        first = client.post(base, json={**options, "plan_id": valid})
        again = client.post(base, json={**options, "plan_id": valid})
        assert first.status_code == again.status_code == 200
        assert first.json()["data"]["job_id"] == again.json()["data"]["job_id"]
        assert client.post(base, json={**options, "use_gpu": True}).status_code == 409

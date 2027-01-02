"""Media readiness uses observed evidence and does not turn unknown into missing/ready."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from packages.pb_webui.ai_extension_api import register_ai_extension_router
from packages.pb_webui.console_read_cache import drop_read_cache
from pallas.console.webui import ai_install_progress
from pallas.console.webui import media_readiness as readiness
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
async def test_fast_worker_logs_local_and_rolling_remote_tail(tmp_path, monkeypatch):
    import json

    from packages.pb_webui import ai_extension_api, extended_api
    from packages.pb_webui.config import Config
    from pallas.console.cli import ai_supervisor
    from pallas.console.web import ai_extension_logs as logs
    from pallas.console.web.ai_extension_log_read import read_ai_extension_logs_payload
    from pallas.console.web.ai_extension_log_remote import iter_remote_ai_extension_logs_sse
    from pallas.console.web.ai_log_sse import iter_ai_log_file_sse
    from pallas.console.webui.ai_install_writeback import writeback_ai_extension_if_empty

    def event(chunk):
        return json.loads(chunk.split("data: ", 1)[1]) if "data: " in chunk else {}

    mount = tmp_path / "mount"
    monkeypatch.setattr(logs, "DOCKER_AI_LOGS_MOUNT", mount)
    monkeypatch.delenv("PALLAS_AI_ROOT", raising=False)
    monkeypatch.setattr(ai_supervisor, "running_in_docker", lambda: False)
    root = tmp_path / "bot"
    ai = root / "data/runtimes/pallas-bot-ai"
    (ai / "logs").mkdir(parents=True)
    (ai / ".pallas-managed").touch()
    sibling = root.parent / "Pallas-Bot-AI" / "logs"
    sibling.mkdir(parents=True)
    mount.mkdir()
    fast = ai / "logs/celery-fast.log"
    fast.write_text("play\n")
    (sibling / "celery-fast.log").write_text("wrong-host\n")
    (mount / "celery-fast.log").write_text("wrong-deployment\n")
    (ai / "logs/uvicorn.log").write_text("api\n")
    (ai / "logs/celery-media.log").write_text("media\n")
    (ai / "logs/celery.log").write_text("legacy\n")
    paths = logs.normalize_ai_extension_log_paths({}, bot_repo_root=root)
    assert logs.resolve_log_path_for_kind(paths, "celery-fast") == str(fast)
    assert logs.resolve_log_path_for_kind(paths, "celery-media") != str(fast)
    assert logs.resolve_log_path_for_kind(paths, "uvicorn").endswith("logs/uvicorn.log")
    assert logs.resolve_log_path_for_kind(paths, "celery").endswith("logs/celery.log")
    assert not any(
        logs.normalize_ai_extension_log_paths({"base_url": "https://remote.test"}, bot_repo_root=root).values()
    )
    # Local explicit selection is legal and beats auto-discovery; a missing explicit
    # file must never silently fall back to a different deployment's file.
    explicit = sibling / "celery-fast.log"
    custom = logs.normalize_ai_extension_log_paths({"celery_fast_log_file": str(explicit)}, bot_repo_root=root)
    assert custom["celery_fast_log_file"] == str(explicit)
    absent = ai / "logs/absent.log"
    assert logs.normalize_ai_extension_log_paths({"celery_fast_log_file": str(absent)}, bot_repo_root=root)[
        "celery_fast_log_file"
    ] == str(absent)

    monkeypatch.setattr(ai_supervisor, "running_in_docker", lambda: True)
    compose = {"base_url": "http://pallasbot-ai:9099"}
    assert logs.normalize_ai_extension_log_paths(compose, bot_repo_root=root)["celery_fast_log_file"] == str(
        mount / "celery-fast.log"
    )
    for name in ("api", "media", "fast"):
        (mount / name).mkdir()
        (mount / name / "app.log").write_text(name + "\n")
    docker_paths = logs.normalize_ai_extension_log_paths(compose, bot_repo_root=root)
    assert docker_paths["uvicorn_log_file"] == str(mount / "api/app.log")
    assert docker_paths["celery_media_log_file"] == str(mount / "media/app.log")
    assert docker_paths["celery_fast_log_file"] == str(mount / "fast/app.log")
    (mount / "fast/app.log").unlink()
    assert logs.normalize_ai_extension_log_paths(compose, bot_repo_root=root)["celery_fast_log_file"] == str(
        mount / "fast/app.log"
    )
    monkeypatch.setattr(ai_supervisor, "running_in_docker", lambda: False)

    roots = logs.ai_extension_log_roots(root)
    allowed = lambda path: logs.is_allowed_log_path(path, roots)
    fetch = AsyncMock(
        return_value={
            "ok": True,
            "data": {"kind": "celery-fast", "path": "/remote/fast.log", "lines": ["remote"], "error": None},
        }
    )
    local = await read_ai_extension_logs_payload(paths, "celery-fast", 2, http_json=fetch, is_allowed_log_path=allowed)
    assert local["lines"] == ["play"] and local["source"] == "local"
    fetch.assert_not_awaited()
    fallback = await read_ai_extension_logs_payload(
        {"celery_fast_log_file": str(absent)}, "celery-fast", 2, http_json=fetch, is_allowed_log_path=allowed
    )
    assert fallback["lines"] == ["remote"] and fallback["source"] == "remote"
    secret = tmp_path / "outside-secret"
    secret.write_text("not-for-console\n")
    link = ai / "logs/unsafe.log"
    link.symlink_to(secret)
    blocked = await read_ai_extension_logs_payload(
        {"celery_fast_log_file": str(link)}, "celery-fast", 2, http_json=fetch, is_allowed_log_path=allowed
    )
    assert blocked["code"] == "path_denied" and not blocked["lines"]
    fetch.assert_awaited_once()
    # Resume ids must reflect real UTF-8 bytes and CRLF, not decoded lengths.
    fast.write_bytes("一\r\n二\n".encode())
    live = iter_ai_log_file_sse(fast, kind="celery-fast", allowed=allowed, poll_interval_sec=0)
    assert event(await anext(live))["source"] == "local"
    first = await anext(live)
    second = await anext(live)
    assert first.startswith("id: 5\n") and second.startswith("id: 9\n")
    assert event(second)["line"] == "二"
    with fast.open("ab") as fh:
        fh.write(b"next")
    assert await anext(live) == ": heartbeat\n\n"
    with fast.open("ab") as fh:
        fh.write(b"\n")
    assert (await anext(live)).startswith("id: 14\n")
    fast.rename(fast.with_suffix(".rotated"))
    fast.write_text("fresh after rotation, larger than old offset\n")
    assert event(await anext(live))["line"].startswith("fresh after rotation")
    fast.write_text("truncated\n")
    assert (await anext(live)).startswith("id: 10\n")
    fast.unlink()
    fast.symlink_to(secret)
    assert event(await anext(live))["code"] == "path_denied"
    with pytest.raises(StopAsyncIteration):
        await anext(live)
    fast.unlink()
    fast.write_text("play\n")
    resume = iter_ai_log_file_sse(fast, kind="celery-fast", last_event_id=5, allowed=allowed, poll_interval_sec=0)
    assert event(await anext(resume))["type"] == "ready"
    assert await anext(resume) == ": heartbeat\n\n"
    await resume.aclose()

    with fast.open("ab") as fh:
        fh.write(b"a" * 140_000 + b"\n" + b"b" * 140_000 + b"\n")
    burst = iter_ai_log_file_sse(fast, kind="celery-fast", last_event_id=5, allowed=allowed, poll_interval_sec=0)
    assert event(await anext(burst))["type"] == "ready"
    assert event(await anext(burst))["line"] == "a" * 140_000
    assert event(await anext(burst))["line"] == "b" * 140_000
    with fast.open("ab") as fh:
        fh.write(b"oversized" * 40_000 + b"\ncomplete\n")
    assert event(await anext(burst))["code"] == "window_gap"
    assert event(await anext(burst))["line"] == "complete"
    await burst.aclose()
    fast.write_text("play\n")

    # Verify full rolling, overlap, disjoint, repeated, empty and recovery windows.
    fetch = AsyncMock(
        side_effect=[
            {"ok": True, "data": {"lines": rows}}
            for rows in (
                ["a", "b"],
                ["b", "c"],
                ["d", "e"],
                ["d", "e"],
                [],
                ["new"],
            )
        ]
        + [{"ok": False, "status_code": 401, "error": "secret"}]
    )
    stream = iter_remote_ai_extension_logs_sse({}, "celery-fast", http_json=fetch, poll_interval_sec=0, poll_lines=2)
    events = [event(await anext(stream)) for _ in range(11)]
    with pytest.raises(StopAsyncIteration):
        await anext(stream)
    assert [item.get("line") for item in events if item.get("type") == "line"] == ["a", "b", "c", "d", "e", "new"]
    assert events[4]["type"] == "warning" and events[4]["code"] == "window_gap"
    assert events[-1]["code"] == "auth_failed" and events[-1]["retryable"] is False
    assert "kind=celery-fast" in fetch.await_args.kwargs["path"]
    switching_remote = AsyncMock(side_effect=[
        {"ok": True, "data": {"path": "/logs/uvicorn.log", "lines": []}},
        {"ok": True, "data": {"path": "/logs/api.log", "lines": ["started"]}},
    ])
    switching = iter_remote_ai_extension_logs_sse({}, "uvicorn", http_json=switching_remote, poll_interval_sec=0)
    assert event(await anext(switching))["path"] == "/logs/uvicorn.log"
    assert await anext(switching) == ": heartbeat\n\n"
    with pytest.raises(StopAsyncIteration):
        await anext(switching)

    for response, code, retryable in [
        ({"ok": False, "status_code": 422}, "unsupported_source", False),
        ({"ok": False, "error": "private upstream"}, "remote_unavailable", True),
        ({"ok": True, "data": {"lines": [], "error": "日志文件不存在"}}, "log_missing", False),
        ({"ok": True, "data": {"lines": [], "error": "private upstream", "code": "path_denied"}}, "path_denied", False),
    ]:
        remote = AsyncMock(return_value=response)
        payload = await read_ai_extension_logs_payload(
            {}, "celery-fast", 2, http_json=remote, is_allowed_log_path=allowed
        )
        assert (
            payload["code"] == code and payload["retryable"] is retryable and "private upstream" not in payload["error"]
        )
        flow = iter_remote_ai_extension_logs_sse({}, "celery-fast", http_json=remote, poll_interval_sec=0)
        assert event(await anext(flow))["code"] == code
        with pytest.raises(StopAsyncIteration):
            await anext(flow)

    # Through real HTTP history endpoint and config save: older clients omit fast.
    cfg_file = tmp_path / "ai_extension.json"
    monkeypatch.setattr(ai_extension_api, "_ai_extension_config_path", lambda: cfg_file)
    monkeypatch.setattr(ai_extension_api, "pallas_bot_repo_root", lambda: root)
    monkeypatch.setattr(ai_extension_api, "check_pallas_write_token", lambda *_a, **_kw: None)
    from pallas.console.webui import ai_install_writeback

    monkeypatch.setattr(ai_install_writeback, "sync_ai_server_from_extension_base_url", lambda *_a: True)
    monkeypatch.setattr(ai_install_writeback, "sync_tts_token_from_extension_token", lambda *_a: True)
    cfg_file.write_text(json.dumps({"celery_fast_log_file": str(fast)}))
    assert writeback_ai_extension_if_empty(path=cfg_file)
    assert json.loads(cfg_file.read_text())["celery_fast_log_file"] == str(fast)
    monkeypatch.setattr(extended_api, "_load_ai_extension_config", ai_extension_api._load_ai_extension_config)
    app = FastAPI()
    router = APIRouter()
    register_ai_extension_router(router, x="/api", plugin_config=Config())
    app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        saved = await client.put("/api/ai-extension/config", json={"base_url": "http://127.0.0.1:9099"})
        assert saved.status_code == 200
        assert saved.json()["data"]["celery_fast_log_file"] == str(fast)
        history = await client.get("/api/ai-extension/logs", params={"kind": "celery-fast"})
        assert history.status_code == 200 and history.json()["data"]["lines"] == ["play"]
        invalid = await client.get("/api/ai-extension/logs", params={"kind": "../secret"})
        assert invalid.status_code == 422
        cfg_file.write_text(json.dumps({"celery_fast_log_file": str(link)}))
        denied = await client.get("/api/ai-extension/logs/stream", params={"kind": "celery-fast"})
        assert event(denied.text)["code"] == "path_denied"

        cfg_file.write_text(json.dumps({"base_url": "https://remote.test", "token": "fixture-token"}))
        http = AsyncMock(return_value={"ok": False, "status_code": 401, "error": "private upstream"})
        monkeypatch.setattr(ai_extension_api, "ai_extension_http_json", http)
        failure = await client.get("/api/ai-extension/logs", params={"kind": "celery-fast"})
        assert failure.json()["data"]["code"] == "auth_failed"
        failure_stream = await client.get("/api/ai-extension/logs/stream", params={"kind": "celery-fast"})
        assert event(failure_stream.text)["code"] == "auth_failed" and '"type": "ready"' not in failure_stream.text
        assert all(call.kwargs["cfg"]["token"] == "fixture-token" for call in http.await_args_list)

    # Config GET's automatic paths remain automatic after an unchanged save; changing
    # connection address must not freeze an unrelated local log path.
    cfg_file.write_text("{}")
    automatic = ai_extension_api._load_ai_extension_config()
    assert automatic["celery_fast_log_file"] == str(fast)
    switched = ai_extension_api._save_ai_extension_config({**automatic, "base_url": "https://remote.test"})
    assert not switched["celery_fast_log_file"]
    assert not json.loads(cfg_file.read_text())["celery_fast_log_file"]


@pytest.mark.asyncio
async def test_native_api_log_alias_history_and_live_reconnect(tmp_path, monkeypatch):
    import asyncio
    import json

    import httpx
    from fastapi import APIRouter, FastAPI

    from packages.pb_webui import ai_extension_api, extended_api
    from packages.pb_webui.ai_extension_api import register_ai_extension_router
    from packages.pb_webui.config import Config
    from pallas.console.cli import ai_supervisor
    from pallas.console.web import ai_extension_logs as logs

    root = tmp_path / "bot"
    directory = tmp_path / "Pallas-Bot-AI" / "logs"
    directory.mkdir(parents=True)
    native = directory / "api.log"
    legacy = directory / "uvicorn.log"
    native.touch()
    legacy.touch()
    config = tmp_path / "ai_extension.json"
    monkeypatch.delenv("PALLAS_AI_ROOT", raising=False)
    monkeypatch.setattr(ai_supervisor, "running_in_docker", lambda: False)
    monkeypatch.setattr(ai_extension_api, "_ai_extension_config_path", lambda: config)
    monkeypatch.setattr(ai_extension_api, "pallas_bot_repo_root", lambda: root)
    monkeypatch.setattr(extended_api, "_load_ai_extension_config", ai_extension_api._load_ai_extension_config)
    assert logs.normalize_ai_extension_log_paths({}, bot_repo_root=root)["uvicorn_log_file"] == str(native)
    raw = {"uvicorn_log_file": str(legacy)}
    config.write_text(json.dumps(raw))
    app = FastAPI()
    router = APIRouter()
    register_ai_extension_router(router, x="/api", plugin_config=Config())
    app.include_router(router)

    # Start a real ASGI SSE request on the old empty standard file; simulated
    # launcher writes the native file after the ready event. The stream must end
    # to let the existing client renegotiate path/cursor, not keep heartbeating.
    received_request = False
    disconnected = asyncio.Event()
    chunks = []

    async def receive():
        nonlocal received_request
        if not received_request:
            received_request = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        body = message.get("body", b"")
        if body:
            chunks.append(body)
            if b'"type": "ready"' in body:
                native.write_text("API startup\n")
            if b'"type": "line"' in body:
                disconnected.set()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/api/ai-extension/logs/stream",
        "raw_path": b"/api/ai-extension/logs/stream",
        "query_string": b"kind=uvicorn",
        "headers": [],
        "client": ("127.0.0.1", 1234),
        "server": ("localhost", 80),
        "root_path": "",
    }
    await asyncio.wait_for(app(scope, receive, send), timeout=3)
    assert str(legacy).encode() in b"".join(chunks)
    assert b'"type": "line"' not in b"".join(chunks)
    received_request = False
    disconnected.clear()
    chunks.clear()
    await asyncio.wait_for(app(scope, receive, send), timeout=3)
    assert str(native).encode() in b"".join(chunks)
    assert b"API startup" in b"".join(chunks)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        result = (await client.get("/api/ai-extension/logs", params={"kind": "uvicorn"})).json()["data"]
        assert result["path"] == str(native)
        assert result["lines"] == ["API startup"]
        assert config.read_text() == json.dumps(raw)
        legacy.write_text("explicit old log\n")
        assert (await client.get("/api/ai-extension/logs")).json()["data"]["lines"] == ["explicit old log"]
        custom = directory / "custom.log"
        custom.touch()
        config.write_text(json.dumps({"uvicorn_log_file": str(custom)}))
        assert (await client.get("/api/ai-extension/logs")).json()["data"]["path"] == str(custom)
        assert not (await client.get("/api/ai-extension/logs")).json()["data"]["lines"]


@pytest.mark.asyncio
async def test_install_job_sse_has_structured_failed_step(monkeypatch, tmp_path):
    monkeypatch.setattr(ai_install_progress, "_install_snapshot_path", lambda: tmp_path / "install.json")
    monkeypatch.setattr(ai_install_progress, "_JOBS", {})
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


def test_install_preflight_failure_and_remote_guard_via_api(monkeypatch, tmp_path):
    with monkeypatch.context() as patch:
        patch.setattr(readiness, "resolve_ai_repo_root", lambda: None)
        patch.setattr(readiness.shutil, "which", lambda name: "/fixture/git" if name == "git" else None)
        patch.setattr(readiness, "resolve_bash", lambda: None)
        clone_checks = readiness.installation_prerequisites("clone")
        assert [(item.id, item.status) for item in clone_checks] == [("git", "ok")]
        bootstrap_checks = readiness.installation_prerequisites("clone_and_bootstrap")
        assert {item.id for item in bootstrap_checks if item.status == "missing"} == {"uv", "bash"}

    from packages.pb_webui import ai_extension_api
    from packages.pb_webui.config import Config
    from pallas.console.cli import ai_install
    from pallas.console.webui import media_install_preflight as preflight

    monkeypatch.setattr(ai_extension_api, "check_pallas_write_token", lambda *_a, **_kw: None)
    monkeypatch.setattr(preflight, "forbid_ai_clone", lambda **_kw: False)
    monkeypatch.setattr(preflight, "resolve_ai_repo_root", lambda: tmp_path)
    monkeypatch.setattr(
        preflight,
        "installation_prerequisites",
        lambda _action: [readiness.check("uv", "依赖管理器", "missing", "没有 uv")],
    )
    monkeypatch.setattr(
        preflight, "source_version", lambda *_: (readiness.check("source", "来源", "ok", "fixture"), None)
    )

    # No bootstrap may start after preflight failed.
    def fail_if_called(*_args, **_kwargs):
        pytest.fail("bootstrap should not start after preflight fails")

    monkeypatch.setattr(ai_install, "run_ai_bootstrap_captured", fail_if_called)
    app = FastAPI()
    router = APIRouter()
    register_ai_extension_router(router, x="/api", plugin_config=Config())
    app.include_router(router)
    with TestClient(app) as client:
        base = "/api/ai-extension/install"
        options = {"action": "bootstrap"}
        planned = client.post(base + "/plan", json=options).json()["data"]
        assert any(row["id"] == "uv" and row["status"] == "missing" for row in planned["preflight"])
        assert client.post(base, json=options).status_code == 409
        monkeypatch.setattr(preflight, "forbid_ai_clone", lambda **_kw: True)
        remote = client.post(base + "/plan", json=options).json()["data"]
        assert any(row["id"] == "ownership" and row["status"] == "failed" for row in remote["preflight"])
        assert client.post(base, json=options).status_code == 409


def test_python_ai_runtime_does_not_block_readiness_without_bash(monkeypatch, tmp_path):
    app = tmp_path / "app"
    app.mkdir()
    (app / "bootstrap.py").write_text("PALLAS_MANAGED_CONFIG_PREPARED_PROTOCOL = 1\n")
    (app / "bootstrap_runtime.py").write_text("PALLAS_SKIP_REDIS = True\n")
    (app / "cli.py").write_text("def main(): pass\n")
    (app / "runtime_ctl.py").write_text("def control(*args): pass\n")
    monkeypatch.setattr(readiness, "resolve_ai_repo_root", lambda: tmp_path)
    monkeypatch.setattr(readiness, "resolve_bash", lambda: None)
    monkeypatch.setattr(readiness.shutil, "which", lambda _name: None)
    monkeypatch.setattr(readiness, "local_port_check", lambda *_: readiness.check("port", "服务端口", "ok", "测试"))

    install_rows = readiness.installation_prerequisites("bootstrap")
    local_rows = readiness.local_preflight(tmp_path, connect=False, health_ok=False)

    install_bash = next(row for row in install_rows if row.id == "bash")
    local_bash = next(row for row in local_rows if row.id == "bash")
    assert not install_bash.required
    assert "纯 Python" in install_bash.reason
    assert not local_bash.required
    assert "纯 Python" in local_bash.reason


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
    from pallas.console.webui import media_install_preflight as preflight

    now = [100.0]
    rev = [(1,)]
    monkeypatch.setattr(ai_extension_api, "time", SimpleNamespace(monotonic=lambda: now[0], time=lambda: now[0]))
    monkeypatch.setattr(ai_extension_api, "_install_config_revision", lambda: rev[0])
    monkeypatch.setattr(ai_extension_api, "check_pallas_write_token", lambda *_a, **_kw: None)
    monkeypatch.setattr(ai_install, "forbid_ai_clone", lambda **_kw: False)
    monkeypatch.setattr(preflight, "install_preflight", lambda **_kw: preflight.InstallPreflight([], ("fixture",)))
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
        conflict = client.post(base, json={**options, "use_gpu": True})
        assert conflict.status_code == 409
        assert conflict.json()["detail"]["job_id"] == first.json()["data"]["job_id"]


def test_preflight_disk_shortage_and_dedup_selected_assets(monkeypatch, tmp_path):
    from pallas.console.webui import media_install_preflight as preflight

    manifest = {
        "manifest_version": 1,
        "revision": "test",
        "capabilities": {"tts": ["shared", "voice", "shared"], "sing": ["shared", "song"]},
        "assets": {
            "shared": {"download_bytes": 100, "installed_bytes": 200, "required_disk_bytes": 300},
            "voice": {"download_bytes": 200, "installed_bytes": 400, "required_disk_bytes": 600},
            "song": {"download_bytes": 99999, "installed_bytes": 99999, "required_disk_bytes": 99999},
        },
    }
    from types import SimpleNamespace

    monkeypatch.setattr(preflight.shutil, "disk_usage", lambda _path: SimpleNamespace(free=100))
    result = preflight.estimate_assets(tmp_path, manifest, ["tts"])
    assert result.download_bytes == 300
    assert result.disk_bytes >= 900
    assert result.check.status == "failed"
    assert result.check.reason_code == "disk_insufficient"
    assert result.volumes[0].free_bytes == 100


def test_install_execution_rechecks_preflight_under_mutex(monkeypatch, tmp_path):
    from packages.pb_webui import ai_extension_api
    from packages.pb_webui.config import Config
    from pallas.console.cli import ai_install
    from pallas.console.webui.media_install_preflight import InstallPreflight

    monkeypatch.setattr(ai_extension_api, "check_pallas_write_token", lambda *_a, **_kw: None)
    monkeypatch.setattr(ai_extension_api, "_install_config_revision", lambda: ("fixed",))
    monkeypatch.setattr(ai_install, "forbid_ai_clone", lambda **_kw: False)
    monkeypatch.setattr(ai_install_progress, "_JOBS", {})
    monkeypatch.setattr(ai_install_progress, "_install_snapshot_path", lambda: tmp_path / "install.json")
    start = AsyncMock()
    monkeypatch.setattr(ai_install_progress, "run_ai_install_job", start)
    changed = [False]
    from pallas.console.webui import media_install_preflight as preflight

    def preview(**_kwargs):
        checks = [readiness.check("port", "端口", "failed" if changed[0] else "ok", "fixture")]
        return InstallPreflight(checks=checks, revision=("port", changed[0]))

    monkeypatch.setattr(preflight, "install_preflight", preview)
    app = FastAPI()
    router = APIRouter()
    register_ai_extension_router(router, x="/api", plugin_config=Config())
    app.include_router(router)
    base = "/api/ai-extension/install"
    options = {"action": "bootstrap"}
    with TestClient(app) as client:
        data = client.post(base + "/plan", json=options).json()["data"]
        assert not ai_install_progress._JOBS and not (tmp_path / "install.json").exists()
        changed[0] = True
        assert client.post(base, json={**options, "plan_id": data["plan_id"]}).status_code == 409
        assert client.post(base, json=options).status_code == 409
        start.assert_not_called()
        assert not ai_install_progress._JOBS


def test_preflight_foreign_listener_rejected_even_inside_managed_root(monkeypatch, tmp_path):
    import os
    import socket

    from pallas.console.webui import media_install_preflight as preflight

    monkeypatch.setattr(preflight, "is_managed_ai_root", lambda _root: True)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "api.pid").write_text(str(os.getpid()))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        row, _revision = preflight.listener_check(tmp_path, sock.getsockname()[1], required=True)
        assert row.status == "failed"
        assert row.action == "release_port"


def test_preflight_unknown_manifest_and_unavailable_gpu(monkeypatch, tmp_path):
    import sys
    from types import SimpleNamespace

    from pallas.console.webui import media_install_preflight as preflight

    monkeypatch.setattr(preflight.shutil, "disk_usage", lambda _: SimpleNamespace(free=10**10))
    disk = preflight.estimate_assets(tmp_path, {}, ["tts"], device="gpu")
    assert disk.check.status == "unknown"
    assert disk.disk_bytes is None and disk.download_bytes is None
    monkeypatch.setitem(sys.modules, "pynvml", None)
    assert preflight.device_check(True, ["tts"]).status == "failed"
    assert preflight.device_check(False, ["tts"]).status == "ok"


def test_install_does_not_enter_step_when_durable_intent_fails(monkeypatch, tmp_path):
    monkeypatch.setattr(ai_install_progress, "_install_snapshot_path", lambda: tmp_path / "install.json")
    monkeypatch.setattr(ai_install_progress, "_JOBS", {})
    job = ai_install_progress.create_ai_install_job("bootstrap", input_digest="a" * 64)
    job.push("running", step="preflight")
    monkeypatch.setattr(
        ai_install_progress, "atomic_write_text", lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError())
    )
    with pytest.raises(ai_install_progress.InstallJournalError):
        job.push("running", step="bootstrap")
    assert job.step == "preflight"
    assert job.as_dict()["steps"][-1]["step"] == "preflight"


def test_install_step_journal_retains_latest_redacted_interruption(monkeypatch, tmp_path):
    monkeypatch.setattr(ai_install_progress, "_install_snapshot_path", lambda: tmp_path / "install.json")
    monkeypatch.setattr(ai_install_progress, "_JOBS", {})
    job = ai_install_progress.create_ai_install_job("bootstrap", input_digest="a" * 64, target_version="b" * 40)
    job.push("running", step="preflight")
    job.record_step_evidence(evidence={"passed": True}, artifact_ids=["c" * 64])
    job.push("running", step="bootstrap", line="credential-fixture")
    ai_install_progress._JOBS.clear()
    restored = ai_install_progress.get_latest_ai_install_job()
    assert restored is not None
    data = restored.as_dict()
    assert data["recovery_state"] == "requires_recheck"
    assert data["allowed_actions"] == ["recheck"]
    assert data["steps"][0]["status"] == "complete"
    assert data["steps"][1]["status"] == "intent"
    assert data["steps"][0]["evidence"] == {"passed": True}
    assert "credential-fixture" not in (tmp_path / "install.json").read_text()


def test_install_restarted_process_uses_child_identity_to_block_duplicate(monkeypatch, tmp_path):
    import subprocess
    import sys

    monkeypatch.setattr(ai_install_progress, "_install_snapshot_path", lambda: tmp_path / "install.json")
    monkeypatch.setattr(ai_install_progress, "_JOBS", {})
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        job = ai_install_progress.create_ai_install_job("bootstrap")
        job.push("running", step="bootstrap")
        job.mark_child_process(child.pid)
        ai_install_progress._JOBS.clear()
        restored = ai_install_progress.get_latest_ai_install_job()
        assert restored.recovery_blocked == "process_active"
        with pytest.raises(ai_install_progress.InstallJournalError):
            ai_install_progress.create_ai_install_job("bootstrap")
        child.terminate()
        child.wait(5)
        assert ai_install_progress.get_latest_ai_install_job().recovery_blocked is None
        assert ai_install_progress.get_active_ai_install_job() is None
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(5)


def test_corrupt_install_snapshot_cannot_authorize_new_install(monkeypatch, tmp_path):
    snapshot = tmp_path / "install.json"
    snapshot.write_text("{")
    monkeypatch.setattr(ai_install_progress, "_install_snapshot_path", lambda: snapshot)
    monkeypatch.setattr(ai_install_progress, "_JOBS", {})
    with pytest.raises(ai_install_progress.InstallJournalError):
        ai_install_progress.create_ai_install_job("bootstrap")
    assert snapshot.read_text() == "{"


@pytest.mark.asyncio
async def test_auto_assets_requires_confirmed_manifest_and_downloads_only_selected(monkeypatch, tmp_path):
    import hashlib
    import json
    from types import SimpleNamespace

    from pallas.console.webui import media_auto_assets
    from pallas.console.webui import media_capability_prepare

    sha = "a" * 64
    manifest = {
        "manifest_version": 1,
        "revision": "fixture",
        "assets": {
            "tts": {"sha256": sha, "download_bytes": 100, "revision": "rev"},
            "sing_pallas": {"sha256": sha, "download_bytes": 200, "revision": "rev"},
        },
    }
    raw = json.dumps(manifest).encode()
    path = tmp_path / "resource/media-assets-manifest.json"
    path.parent.mkdir()
    path.write_bytes(raw)
    digest = hashlib.sha256(raw).hexdigest()
    monkeypatch.setattr(media_capability_prepare, "managed_endpoint_verified", lambda *_: True)
    monkeypatch.setattr(media_auto_assets, "ai_media_assets_base", lambda: "http://fixture/api/media/assets")
    monkeypatch.setattr(
        media_auto_assets,
        "fetch_media_assets_status",
        AsyncMock(
            return_value={
                "ok": True,
                "assets": {"tts": {"ready": True}},
            }
        ),
    )
    job = SimpleNamespace(push=MagicMock(), record_step_evidence=MagicMock())
    live = {
        "revision": "fixture",
        "deploy_mode": "source",
        "safe_write": False,
        "asset_lock_version": 1,
        "assets": {"tts": {"ready": False, "automatic_download_allowed": True, **manifest["assets"]["tts"]}},
    }

    async def http(method, url, **kwargs):
        if url.endswith("/manifest?capabilities=tts"):
            return httpx.Response(200, json=live)
        if method == "POST":
            assert kwargs["body"] == {"assets": ["tts"], "automatic": True}
            return httpx.Response(200, json={"job_id": "b" * 32})
        assert url.endswith("/download/jobs/" + "b" * 32)
        return httpx.Response(200, json={"phase": "done", "restart_required": True})

    request = AsyncMock(side_effect=http)
    monkeypatch.setattr(media_auto_assets, "media_asset_request", request)
    outcome = {"required_assets": ["tts"], "missing_assets": ["tts"], "unknown_assets": [], "download_started": False}
    await media_auto_assets.prepare_confirmed_assets(
        job, tmp_path, ["tts"], outcome, confirmed_manifest_version="fixture", confirmed_manifest_digest="wrong"
    )
    request.assert_not_called()
    await media_auto_assets.prepare_confirmed_assets(
        job, tmp_path, ["tts"], outcome, confirmed_manifest_version="fixture", confirmed_manifest_digest=digest
    )
    assert request.await_count == 1 and not outcome["download_started"]
    live["safe_write"] = True
    await media_auto_assets.prepare_confirmed_assets(
        job, tmp_path, ["tts"], outcome, confirmed_manifest_version="fixture", confirmed_manifest_digest=digest
    )
    assert outcome["download_started"] and outcome["restart_required"]
    assert outcome["missing_assets"] == []
    job.record_step_evidence.assert_any_call(evidence={"asset_download_started": True}, artifact_ids=["b" * 32])


@pytest.mark.asyncio
async def test_probe_callback_requires_bot_issued_consumed_nonce(monkeypatch):
    import time
    from pallas.console.webui import media_probe_client
    from pallas.core.platform.ai_callback import media_probe

    monkeypatch.setattr(media_probe_client, "endpoint_identity", lambda: ("http://fixture/api/media/assets", "id"))
    monkeypatch.setattr(media_probe_client, "_last_probe", None)
    consume = [False]

    async def http(method, _url, **kwargs):
        if method == "POST":
            nonce = kwargs["body"]["callback_probe_id"]
            assert isinstance(nonce, str) and len(nonce) == 32
            if consume[0]:
                assert media_probe.consume_media_probe(nonce)
        now = time.time()
        return httpx.Response(
            200,
            json={
                "probe_version": 1,
                "checked_at": now,
                "expires_at": now + 30,
                "capabilities": {
                    "tts": {
                        "checks": {
                            "callback": {"status": "passed"},
                            "queue_consumer": {"status": "passed"},
                            "api_auth": {"status": "passed"},
                        }
                    }
                },
            },
        )

    monkeypatch.setattr(media_probe_client, "media_asset_request", http)
    proof = await media_probe_client.fetch_probe(selected=["tts"], explicit=True)
    assert proof["capabilities"]["tts"]["callback"] == "unknown"
    consume[0] = True
    proof = await media_probe_client.fetch_probe(selected=["tts"], explicit=True)
    assert proof["capabilities"]["tts"]["callback"] == "passed"
    assert (await media_probe_client.fetch_probe())["capabilities"]["tts"]["callback"] == "passed"


def test_automatic_asset_endpoint_requires_owned_listener(monkeypatch, tmp_path):
    from pallas.console.webui import media_capability_prepare as prepare, media_install_preflight as preflight

    monkeypatch.setattr(prepare, "_managed_root_matches", lambda _: True)
    monkeypatch.setattr(prepare, "resolve_ai_listen_port", lambda _: 9099)
    monkeypatch.setattr(
        preflight,
        "listener_check",
        lambda *_a, **_kw: (readiness.check("port", "port", "ok", "fixture"), (9099, "free")),
    )
    assert not prepare.managed_endpoint_verified(tmp_path, "http://127.0.0.1:9099/api/media/assets")
    monkeypatch.setattr(
        preflight,
        "listener_check",
        lambda *_a, **_kw: (readiness.check("port", "port", "ok", "fixture"), (9099, ((123, 1),), True)),
    )
    assert prepare.managed_endpoint_verified(tmp_path, "http://127.0.0.1:9099/api/media/assets")
    assert not prepare.managed_endpoint_verified(tmp_path, "http://127.0.0.1:1234/api/media/assets")
    assert not prepare.managed_endpoint_verified(tmp_path, "http://external:9099/api/media/assets")


def test_windows_connect_preflight_does_not_require_local_git_or_bash(monkeypatch, tmp_path):
    monkeypatch.setattr(readiness.platform, "system", lambda: "Windows")
    monkeypatch.setattr(readiness.shutil, "which", lambda _name: None)
    monkeypatch.setattr(readiness, "resolve_bash", lambda: None)
    monkeypatch.setattr(readiness, "local_port_check", lambda *_: readiness.check("port", "服务端口", "ok", "已运行"))

    rows = readiness.local_preflight(tmp_path, connect=True, health_ok=True)

    assert {row.id for row in rows} == {"platform", "deployment"}
    assert not any(row.required for row in rows)


def test_windows_local_prerequisites_explain_git_bash_and_external_redis(monkeypatch, tmp_path):
    monkeypatch.setattr(readiness.platform, "system", lambda: "Windows")
    monkeypatch.setattr(readiness, "resolve_ai_repo_root", lambda: None)
    monkeypatch.setattr(readiness.shutil, "which", lambda _name: None)
    monkeypatch.setattr(readiness, "resolve_bash", lambda: None)

    rows = readiness.installation_prerequisites("clone_and_bootstrap")

    assert {row.id for row in rows} == {"git", "uv", "bash"}
    assert "Git for Windows" in next(row.reason for row in rows if row.id == "git")
    assert "Git for Windows" in next(row.reason for row in rows if row.id == "bash")

    from pallas.console.cli.media_redis_install import MediaRedisPlan, media_redis_reason

    reason = media_redis_reason(MediaRedisPlan(source="external_required", reason_code="redis_external_required"))
    assert "Docker Desktop" in reason
    assert "WSL" in reason
    assert "REDIS_URL" in reason


@pytest.mark.parametrize("capability", ["request", "play"])
def test_request_and_play_do_not_block_without_ffmpeg_or_ffprobe(monkeypatch, tmp_path, capability):
    from pallas.console.cli.media_redis_install import MediaRedisDecision, MediaRedisPlan
    from pallas.console.webui import media_install_preflight as preflight

    monkeypatch.setattr(preflight, "forbid_ai_clone", lambda **_kw: False)
    monkeypatch.setattr(preflight, "resolve_ai_repo_root", lambda: tmp_path)
    monkeypatch.setattr(preflight, "managed_ai_root", lambda: tmp_path)
    monkeypatch.setattr(preflight, "is_managed_ai_root", lambda _: True)
    monkeypatch.setattr(preflight, "supports_managed_bootstrap_config", lambda _: True)
    monkeypatch.setattr(preflight, "installation_prerequisites", lambda *_a, **_kw: [])
    monkeypatch.setattr(
        preflight, "source_version", lambda *_: (readiness.check("source", "来源", "ok", "fixture"), None)
    )
    monkeypatch.setattr(preflight.shutil, "which", lambda _name: None)
    monkeypatch.setattr(
        preflight,
        "select_media_redis",
        lambda *_a, **_kw: MediaRedisDecision(
            public=MediaRedisPlan(source="external", reason_code="redis_external_configured"), revision=("fixture",)
        ),
    )

    result = preflight.install_preflight(
        action="bootstrap", use_gpu=False, no_start=True, prepare_capabilities=[capability]
    )

    rows = {row.id: row for row in result.checks}
    assert rows["ffmpeg"].status == "missing"
    assert not rows["ffmpeg"].required
    assert rows["ffprobe"].status == "missing"
    assert not rows["ffprobe"].required
    assert not result.blockers


@pytest.mark.parametrize("capability", ["sing", "tts"])
@pytest.mark.parametrize("missing", ["ffmpeg", "ffprobe"])
def test_sing_and_tts_block_when_required_audio_tool_is_missing(monkeypatch, tmp_path, capability, missing):
    from pallas.console.cli.media_redis_install import MediaRedisDecision, MediaRedisPlan
    from pallas.console.webui import media_install_preflight as preflight

    monkeypatch.setattr(preflight, "forbid_ai_clone", lambda **_kw: False)
    monkeypatch.setattr(preflight, "resolve_ai_repo_root", lambda: tmp_path)
    monkeypatch.setattr(preflight, "managed_ai_root", lambda: tmp_path)
    monkeypatch.setattr(preflight, "is_managed_ai_root", lambda _: True)
    monkeypatch.setattr(preflight, "supports_managed_bootstrap_config", lambda _: True)
    monkeypatch.setattr(preflight, "installation_prerequisites", lambda *_a, **_kw: [])
    monkeypatch.setattr(
        preflight, "source_version", lambda *_: (readiness.check("source", "来源", "ok", "fixture"), None)
    )
    monkeypatch.setattr(
        preflight.shutil,
        "which",
        lambda name: "/fixture/ffmpeg" if name == "ffmpeg" and missing == "ffprobe" else None,
    )
    monkeypatch.setattr(
        preflight,
        "select_media_redis",
        lambda *_a, **_kw: MediaRedisDecision(
            public=MediaRedisPlan(source="external", reason_code="redis_external_configured"), revision=("fixture",)
        ),
    )

    result = preflight.install_preflight(
        action="bootstrap", use_gpu=False, no_start=True, prepare_capabilities=[capability]
    )

    row = next(item for item in result.checks if item.id == missing)
    assert row.status == "missing"
    assert row.required
    assert row.reason in result.blockers


def test_prepared_bootstrap_requires_explicit_ai_redis_not_inherited(monkeypatch, tmp_path):
    from pallas.console.webui import media_install_preflight as preflight

    monkeypatch.setattr(preflight, "forbid_ai_clone", lambda **_kw: False)
    monkeypatch.setattr(preflight, "resolve_ai_repo_root", lambda: tmp_path)
    monkeypatch.setattr(preflight, "managed_ai_root", lambda: tmp_path)
    monkeypatch.setattr(preflight, "is_managed_ai_root", lambda _: True)
    monkeypatch.setattr(preflight, "supports_managed_bootstrap_config", lambda _: True)
    monkeypatch.setattr(preflight, "installation_prerequisites", lambda _: [])
    monkeypatch.setattr(
        preflight, "source_version", lambda *_: (readiness.check("source", "source", "ok", "fixture"), None)
    )
    monkeypatch.setattr(
        preflight,
        "listener_check",
        lambda *_a, **_kw: (readiness.check("port", "port", "ok", "fixture"), (9099, "free")),
    )
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:6379/99")
    from pallas.console.cli import media_redis_install

    ping = MagicMock(return_value=True)
    monkeypatch.setattr(media_redis_install, "ping_external", ping)
    monkeypatch.setattr(media_redis_install, "verified_platform_package", lambda: None)

    def run():
        return preflight.install_preflight(
            action="bootstrap", use_gpu=False, no_start=True, prepare_capabilities=[], prepare_media_token=True
        )

    result = run()
    row = next(x for x in result.checks if x.id == "redis")
    assert row.status == "missing" and row.required and row.reason_code == "redis_external_required"
    assert row.reason in result.blockers
    ping.assert_not_called()
    (tmp_path / ".env").write_text("REDIS_URL=redis://127.0.0.1:6379/98\n")
    result = run()
    row = next(x for x in result.checks if x.id == "redis")
    assert row.status == "ok" and row.required
    assert result.redis.source == "external"
    ping.assert_called_once_with("redis://127.0.0.1:6379/98")
    monkeypatch.setenv("REDIS_URL", "not a redis url")
    assert run().redis.reason_code == "redis_external_configured"
    decision = media_redis_install.select_media_redis(tmp_path, target=tmp_path, allow_managed=False, probe=False)
    assert decision.config_source == "ai_file"
    assert ping.call_count == 2
    parent_env = {"REDIS_URL": "not a redis url", "UNRELATED": "value"}
    child_env = media_redis_install.ai_redis_environment(parent_env, decision.connection)
    assert child_env["REDIS_URL"] == child_env["PALLAS_REDIS_URL"] == "redis://127.0.0.1:6379/98"
    assert parent_env == {"REDIS_URL": "not a redis url", "UNRELATED": "value"}
    ping.reset_mock()
    monkeypatch.setenv("PALLAS_REDIS_URL", "redis://127.0.0.1:6379/99")
    result = run()
    assert result.redis.reason_code == "redis_configuration_conflict"
    assert result.redis.conflict_sources == ["ai_file", "environment"]
    ping.assert_not_called()
    monkeypatch.setenv("PALLAS_REDIS_URL", "redis://127.0.0.1:6379/98")
    assert run().redis.source == "external"
    (tmp_path / ".env").unlink()
    assert run().redis.source == "external"
    (tmp_path / ".pallas-managed").write_text("managed-by=pallas-bot\n")
    monkeypatch.delenv("PALLAS_REDIS_URL")
    monkeypatch.delenv("REDIS_URL")
    result = run()
    assert result.redis.source == "external_required"
    assert result.redis.reason_code == "redis_package_unavailable"
    assert ".pallas-media-redis" not in [p.name for p in tmp_path.iterdir()]


@pytest.mark.asyncio
async def test_models_require_loaded_generation_and_tts_config(monkeypatch, facts):
    import time
    from pallas.console.webui import media_plugin_readiness, media_probe_client

    monkeypatch.setattr(
        media_plugin_readiness,
        "plugin_effective_connection_checks",
        lambda _: {
            cap: readiness.check("plugin_connection", "插件连接", "ok", "fixture")
            for cap in ("sing", "tts", "play", "request")
        },
    )
    now = time.time()
    checks = {
        key: {"status": "passed"}
        for key in ("api_auth", "queue_consumer", "capability_registered", "callback", "audio_tools", "device", "voice")
    }
    checks["asset_generation"] = {"status": "failed"}
    checks["model_config"] = {"status": "unknown"}
    checks["model_inference"] = {"status": "unknown"}

    def payload():
        return media_probe_client.normalize_probe({
            "probe_version": 1,
            "checked_at": now,
            "expires_at": now + 30,
            "capabilities": {"tts": {"checks": checks}},
        })

    tts = capability(await readiness.media_readiness(probe_data=payload()), "tts")
    assert check_row(tts, "asset_generation").status == "failed"
    assert check_row(tts, "asset_generation").action == "restart_runtime"
    assert check_row(tts, "model_config").status == "unknown"
    assert tts.state != "ready"
    checks["asset_generation"] = {"status": "passed"}
    checks["model_config"] = {"status": "passed"}
    tts = capability(await readiness.media_readiness(probe_data=payload()), "tts")
    assert tts.state == "ready"
    assert check_row(tts, "model_inference").status == "unknown" and not check_row(tts, "model_inference").required


@pytest.mark.asyncio
async def test_probe_proof_survives_readonly_refresh_only_until_fresh_failure_or_revision(monkeypatch):
    from pallas.console.webui import media_probe_client as probe
    from pallas.core.platform.ai_callback import media_probe

    now = [100.0]
    local = ["local-a"]
    remote = ["remote-a"]
    failed = [False]
    monkeypatch.setattr(probe.time, "time", lambda: now[0])
    monkeypatch.setattr(probe, "endpoint_identity", lambda: ("http://fixture", "bearer-hash", local[0]))
    monkeypatch.setattr(probe, "_last_probe", None)

    async def http(method, _url, **kwargs):
        if method == "POST":
            assert media_probe.consume_media_probe(kwargs["body"]["callback_probe_id"])
        return httpx.Response(
            200,
            json={
                "probe_version": 1,
                "checked_at": now[0],
                "expires_at": now[0] + 30 if method == "POST" else None,
                "evidence_revision": remote[0],
                "capabilities": {
                    "tts": {
                        "checks": {
                            "api_auth": {"status": "passed"},
                            "assets": {"status": "passed"},
                            "model_config": {"status": "failed" if failed[0] else "passed"},
                            "callback": {"status": "passed" if method == "POST" else "unknown"},
                            "queue_consumer": {"status": "passed" if method == "POST" else "unknown"},
                        }
                    }
                },
            },
        )

    monkeypatch.setattr(probe, "media_asset_request", http)
    assert (await probe.fetch_probe(selected=["tts"], explicit=True))["expires_at"] == 130
    now[0] += 5
    retained = await probe.fetch_probe()
    assert retained["capabilities"]["tts"]["queue_consumer"] == "passed"
    assert retained["expires_at"] == 130
    failed[0] = True
    stale = await probe.fetch_probe()
    assert stale["capabilities"]["tts"]["model_config"] == "failed"
    assert "queue_consumer" not in stale["capabilities"]["tts"]
    failed[0] = False
    assert "queue_consumer" not in (await probe.fetch_probe())["capabilities"]["tts"]
    await probe.fetch_probe(selected=["tts"], explicit=True)
    local[0] = "local-b"
    assert "queue_consumer" not in (await probe.fetch_probe())["capabilities"]["tts"]
    await probe.fetch_probe(selected=["tts"], explicit=True)
    remote[0] = "remote-b"
    assert "queue_consumer" not in (await probe.fetch_probe())["capabilities"]["tts"]
    await probe.fetch_probe(selected=["tts"], explicit=True)
    now[0] += 31
    assert "queue_consumer" not in (await probe.fetch_probe())["capabilities"]["tts"]


def test_preflight_recognizes_native_ai_ctl_process_identity(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from pallas.console.webui import media_install_preflight as preflight

    monkeypatch.setattr(preflight, "is_managed_ai_root", lambda _: True)
    (tmp_path / "logs").mkdir()
    for service in ("api", "media", "fast"):
        pidfile = tmp_path / "logs" / f"{service}.pid"
        pidfile.write_text("123")
        args = (
            ["python", "-m", "app.run_api_with_pid", str(pidfile)]
            if service == "api"
            else ["celery", "-A", "app.core.celery", "worker", "-Q", service, f"--pidfile={pidfile}"]
        )
        proc = SimpleNamespace(
            pid=123, cwd=lambda: str(tmp_path), create_time=lambda: pidfile.stat().st_mtime - 1, cmdline=lambda: args
        )
        assert preflight.owned_service_process(tmp_path, service, proc)
        args[-1] = str(tmp_path / "foreign.pid")
        assert not preflight.owned_service_process(tmp_path, service, proc)


def test_verified_recheck_keeps_uncertain_history_and_rejects_stale_result(monkeypatch, tmp_path):
    monkeypatch.setattr(ai_install_progress, "_install_snapshot_path", lambda: tmp_path / "install.json")
    monkeypatch.setattr(ai_install_progress, "_JOBS", {})
    job = ai_install_progress.create_ai_install_job(
        "bootstrap", requested_options={"prepare_capabilities": ["tts"], "token": "never-save"}
    )
    job.push("running", step="bootstrap")
    ai_install_progress._JOBS.clear()
    restored = ai_install_progress.get_latest_ai_install_job()
    with pytest.raises(ai_install_progress.InstallJournalError):
        ai_install_progress.save_install_recheck(job.job_id, restored.updated_at - 1, code="verified", verified=True)
    checked = ai_install_progress.save_install_recheck(job.job_id, restored.updated_at, code="verified", verified=True)
    assert checked.phase == "done" and checked.recovery_state == "complete"
    assert checked.steps[-2]["status"] == "intent"
    assert checked.steps[-1]["step"] == "verify" and checked.steps[-1]["evidence"] == {"passed": True}
    assert checked.requested_options["prepare_capabilities"] == ["tts"]
    assert "never-save" not in (tmp_path / "install.json").read_text()


def test_config_recovery_action_cannot_run_without_durable_intent(monkeypatch, tmp_path):
    from unittest.mock import Mock

    monkeypatch.setattr(ai_install_progress, "_install_snapshot_path", lambda: tmp_path / "install.json")
    monkeypatch.setattr(ai_install_progress, "_JOBS", {})
    job = ai_install_progress.create_ai_install_job("bootstrap")
    job.push("failed")
    finalize = Mock()
    monkeypatch.setattr(ai_install_progress, "atomic_write_text", lambda *_a, **_kw: (_ for _ in ()).throw(OSError()))
    with pytest.raises(ai_install_progress.InstallJournalError):
        ai_install_progress.save_install_recheck(
            job.job_id, job.updated_at, code="config_recovered", verified=False, finalize=finalize
        )
    finalize.assert_not_called()


def test_install_latest_and_recheck_require_actual_fresh_capability_evidence(monkeypatch, tmp_path):
    import time

    from packages.pb_webui import ai_extension_api
    from packages.pb_webui.config import Config
    from pallas.console.webui import (
        media_capability_prepare,
        media_install_recovery,
        media_probe_client,
        media_token_sync,
    )

    monkeypatch.setattr(ai_extension_api, "check_pallas_write_token", lambda *_a, **_kw: None)
    monkeypatch.setattr(ai_install_progress, "_install_snapshot_path", lambda: tmp_path / "install.json")
    monkeypatch.setattr(ai_install_progress, "_JOBS", {})
    monkeypatch.setattr(media_install_recovery, "resolve_ai_repo_root", lambda: tmp_path)
    monkeypatch.setattr(media_install_recovery, "target_matches", lambda *_a: True)
    monkeypatch.setattr(media_capability_prepare, "managed_endpoint_verified", lambda *_a: True)
    state = {"pending": False, "can_rollback": False, "can_finish": False}
    monkeypatch.setattr(media_install_recovery, "media_token_recovery_status", lambda **_kw: state)
    monkeypatch.setattr(media_token_sync, "media_token_recovery_status", lambda **_kw: state)
    proof = {"api_auth": "passed", "queue_consumer": "passed", "capability_registered": "passed", "callback": "unknown"}
    probe = AsyncMock(return_value={"expires_at": time.time() + 60, "capabilities": {"tts": proof}})
    monkeypatch.setattr(media_probe_client, "fetch_probe", probe)
    ready = readiness.MediaReadinessData(
        mode="local",
        capabilities=[readiness.MediaCapabilityReadiness(id="tts", label="语音", state="ready", checks=[])],
        preflight=[],
    )
    monkeypatch.setattr(readiness, "media_readiness", AsyncMock(return_value=ready))
    job = ai_install_progress.create_ai_install_job(
        "bootstrap", target_version="a" * 40, requested_options={"prepare_capabilities": ["tts"]}
    )
    job.push("running", step="bootstrap", line="private-fixture")
    ai_install_progress._JOBS.clear()
    app = FastAPI()
    router = APIRouter()
    register_ai_extension_router(router, x="/api", plugin_config=Config())
    app.include_router(router)
    base = "/api/ai-extension/install/jobs"
    with TestClient(app) as client:
        latest = client.get(base + "/latest").json()["data"]
        assert latest["job_id"] == job.job_id and latest["phase"] == "failed"
        assert latest["requested_options"]["prepare_capabilities"] == ["tts"]
        assert "private-fixture" not in str(latest)
        first = client.post(f"{base}/{job.job_id}/recheck", json={}).json()["data"]
        assert first["phase"] == "failed" and first["recheck_code"] == "not_ready"
        proof["callback"] = "passed"
        second = client.post(f"{base}/{job.job_id}/recheck", json={}).json()["data"]
        assert second["phase"] == "done" and second["recheck_code"] == "verified"
        assert second["steps"][-2]["status"] == "intent"
        assert client.get(base + "/latest").json()["data"]["phase"] == "done"
        probe.assert_awaited_with(selected=["tts"], explicit=True)

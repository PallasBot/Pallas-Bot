"""Credential alignment is fill-only, local-only, redacted, and recoverable."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from pallas.console.webui import media_token_sync as sync


def test_cli_can_read_recovery_and_migrate_legacy_data_without_loading_nonebot_plugins(tmp_path):
    root = tmp_path / "bot"
    scripts = root / "scripts"
    scripts.mkdir(parents=True)
    (root / "bot.py").touch()
    (scripts / "run_unified_bot.sh").touch()
    (root / "pyproject.toml").write_text('[project]\nname = "pallas-bot"\n', encoding="utf-8")
    source = Path(__file__).resolve().parents[2]
    snippet = textwrap.dedent("""
        import sys
        from pallas.console.webui.ai_install_writeback import ai_extension_config_path
        from pallas.console.webui.media_token_sync import media_token_recovery_status

        old = ai_extension_config_path(read_only=True).parent.with_name("pallas_webui")
        old.mkdir(parents=True)
        (old / "ai_extension.json").write_text("{}", encoding="utf-8")
        assert ai_extension_config_path(read_only=True).parent == old
        assert old.is_dir()
        assert not media_token_recovery_status(recovery_id="")["pending"]
        new = ai_extension_config_path()
        assert new.parent.name == "pb_webui"
        assert new.read_text(encoding="utf-8") == "{}"
        assert not old.exists()
        assert "packages.pb_webui" not in sys.modules
    """)
    result = subprocess.run(
        [sys.executable, "-c", snippet],
        cwd=root,
        env={**os.environ, "PYTHONPATH": str(source)},
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.fixture
def managed(monkeypatch, tmp_path):
    from pallas.console.webui import ai_install_progress

    monkeypatch.setattr(ai_install_progress, "_install_snapshot_path", lambda: tmp_path / "install.json")
    root = tmp_path / "managed"
    root.mkdir()
    (root / ".env.example").write_text("# media\n# PALLAS_AI_API_TOKEN=\nUVICORN_PORT=9099\n", encoding="utf-8")
    (root / ".pallas-managed").touch()
    ext = tmp_path / "data" / "ai_extension.json"
    webui = tmp_path / "data" / "webui.json"
    export = tmp_path / "config" / "export.toml"
    ext.parent.mkdir()
    export.parent.mkdir()
    monkeypatch.setattr(sync, "token_recovery_root", lambda: tmp_path / "private-recovery")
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
    from threading import Event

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

    finished = Event()
    run_install = ai_install_progress.run_ai_install_job

    async def run_and_signal(*args, **kwargs):
        try:
            await run_install(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(ai_install_progress, "run_ai_install_job", run_and_signal)

    async def prepare(job, chosen, **_kwargs):
        assert job.result["runtime_verified"] is True
        assert chosen == prepare_capabilities
        job.result["capability_preparation"] = {"selected": chosen}
        job.push("running", "核对能力", step="capabilities")

    monkeypatch.setattr(media_capability_prepare, "prepare_media_capabilities", prepare)
    from pallas.product.llm import media_assets
    from unittest.mock import AsyncMock

    monkeypatch.setattr(media_capability_prepare, "managed_endpoint_verified", lambda *_: True)
    monkeypatch.setattr(media_assets, "fetch_media_assets_status", AsyncMock(return_value={"ok": True}))
    root, _extension, _webui, _export = managed
    (root / "scripts").mkdir(exist_ok=True)
    (root / "scripts" / "ai_bootstrap.sh").write_text("PALLAS_MANAGED_CONFIG_PREPARED_PROTOCOL=1\n")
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
            assert finished.wait(timeout=15), "媒体安装任务未在超时前结束"
            response = client.get(f"/api/ai-extension/install/jobs/{job_id}")
            job = response.json()["data"]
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


@pytest.mark.skipif(os.name != "posix", reason="fork-based crash test")
@pytest.mark.parametrize("store", ["sidecar", "webui", "extension"])
def test_token_transaction_survives_process_exit_without_regeneration(managed, monkeypatch, store, tmp_path):
    import multiprocessing

    root, ext, webui, export = managed
    targets = {"sidecar": root / ".env", "webui": webui, "extension": ext}
    counter = tmp_path / "generations"

    def generate(_size):
        with counter.open("a") as file:
            file.write("once\n")
        return "generated-fixture"

    monkeypatch.setattr(sync.secrets, "token_urlsafe", generate)
    original = sync.private_replace

    def abrupt(path, content, mode=0o600):
        original(path, content, mode)
        if path == targets[store]:
            os._exit(73)

    def child():
        sync.private_replace = abrupt
        sync.align_managed_media_token()

    process = multiprocessing.get_context("fork").Process(target=child)
    process.start()
    process.join(15)
    assert process.exitcode == 73
    journal = sync.token_recovery_path(ext)
    assert journal.is_file()
    assert stat.S_IMODE(journal.stat().st_mode) == 0o600
    result = sync.align_managed_media_token()
    assert result.changed
    assert_three_stores(managed, "generated-fixture")
    assert counter.read_text() == "once\n"
    assert not journal.exists()
    assert export.exists()


def test_deferred_install_token_rollback_refuses_manual_change(managed):
    root, ext, webui, export = managed
    original = '{"env":{"OTHER":"original"}}\n'
    webui.write_text(original)
    sync.align_managed_media_token(recovery_id="fixture-job")
    journal = sync.token_recovery_path(ext)
    assert journal.exists()
    original_written = webui.read_bytes()
    webui.write_text('{"env":{"OTHER":"manual"}}\n')
    with pytest.raises(sync.MediaTokenSyncError) as failure:
        sync.recover_media_token_sync(recovery_id="fixture-job")
    assert "generated-fixture" not in str(failure.value)
    assert webui.read_text() == '{"env":{"OTHER":"manual"}}\n'
    assert (root / ".env").exists()
    webui.write_bytes(original_written)
    sync.recover_media_token_sync(recovery_id="fixture-job")
    assert webui.read_text() == original
    assert not (root / ".env").exists()
    assert not ext.exists() and not export.exists() and not journal.exists()
    assert os.environ["TTS_API_TOKEN"] == ""


def test_deferred_install_token_finish_removes_private_recovery_data(managed):
    _root, ext, *_ = managed
    sync.align_managed_media_token(recovery_id="fixture-job")
    assert sync.token_recovery_path(ext).exists()
    sync.finish_media_token_sync(recovery_id="fixture-job")
    assert not sync.token_recovery_path(ext).exists()
    assert_three_stores(managed, "generated-fixture")


def test_token_recovery_journal_unwritable_blocks_all_target_writes(managed, monkeypatch):
    root, extension, webui, export = managed
    original = sync.private_replace

    def no_journal(path, content, mode=0o600):
        if path == sync.token_recovery_path(extension):
            raise OSError("unwritable private material")
        original(path, content, mode)

    monkeypatch.setattr(sync, "private_replace", no_journal)
    with pytest.raises(sync.MediaTokenSyncError):
        sync.align_managed_media_token()
    assert not any(path.exists() for path in (root / ".env", extension, webui, export))
    assert os.environ["TTS_API_TOKEN"] == ""


def test_deferred_rollback_refuses_changed_process_and_wrong_owner(managed, monkeypatch):
    root, extension, webui, _ = managed
    sync.align_managed_media_token(recovery_id="fixture-job")
    data = webui.read_bytes()
    with pytest.raises(sync.MediaTokenSyncError):
        sync.recover_media_token_sync(recovery_id="other-job")
    monkeypatch.setattr(sync, "service_running", lambda *_args: True)
    with pytest.raises(sync.MediaTokenSyncError):
        sync.recover_media_token_sync(recovery_id="fixture-job")
    assert webui.read_bytes() == data
    assert (root / ".env").exists() and sync.token_recovery_path(extension).exists()


def test_prepared_bootstrap_config_journal_and_old_ai_guard(managed, monkeypatch):
    root, extension, *_ = managed
    script = root / "scripts" / "ai_bootstrap.sh"
    script.parent.mkdir()
    script.write_text("# old bootstrap\n")
    with pytest.raises(sync.MediaTokenSyncError):
        sync.align_managed_media_token(recovery_id="fixture", prepare_bootstrap_config=True)
    assert not (root / ".env").exists() and not sync.token_recovery_path(extension).exists()
    script.write_text("PALLAS_MANAGED_CONFIG_PREPARED_PROTOCOL=1\n")
    monkeypatch.setattr(sync, "default_bot_callback_port", lambda: 8765)
    broker = "redis://:private-broker-fixture@127.0.0.1:17777/0"
    sync.align_managed_media_token(recovery_id="fixture", prepare_bootstrap_config=True, redis_url=broker)
    content = (root / ".env").read_text()
    from pallas.console.cli.media_redis_install import configured_ai_redis

    assert configured_ai_redis(root) == broker
    assert "REDIS_URL" not in json.loads(managed[2].read_text())["env"]
    assert os.environ.get("REDIS_URL") != broker
    assert "CALLBACK_PORT=8765" in content
    assert "CALLBACK_HOST=127.0.0.1" in content
    assert "CELERY_TASK_PACKAGES=all" in content
    # A human Redis config edit happens after transaction; recovery must not overwrite.
    (root / ".env").write_text(content.replace("private-broker-fixture", "manual-edit"))
    with pytest.raises(sync.MediaTokenSyncError):
        sync.recover_media_token_sync(recovery_id="fixture")
    assert "manual-edit" in (root / ".env").read_text()
    (root / ".env").write_text(content)
    sync.recover_media_token_sync(recovery_id="fixture")
    assert not (root / ".env").exists()


def test_restarted_install_config_recovery_route_refuses_manual_changes(managed, monkeypatch, tmp_path):
    from packages.pb_webui import ai_extension_api
    from packages.pb_webui.config import Config
    from pallas.console.webui import ai_install_progress

    root, extension, webui, export = managed
    monkeypatch.setattr(ai_extension_api, "check_pallas_write_token", lambda *_a, **_kw: None)
    monkeypatch.setattr(ai_install_progress, "_install_snapshot_path", lambda: tmp_path / "install.json")
    monkeypatch.setattr(ai_install_progress, "_JOBS", {})
    job = ai_install_progress.create_ai_install_job("bootstrap")
    job.push("running", step="token")
    sync.align_managed_media_token(recovery_id=job.job_id)
    original = webui.read_bytes()
    ai_install_progress._JOBS.clear()
    app = FastAPI()
    router = APIRouter()
    ai_extension_api.register_ai_extension_router(router, x="/api", plugin_config=Config())
    app.include_router(router)
    base = "/api/ai-extension/install"
    with TestClient(app) as client:
        latest = client.get(base + "/jobs/latest").json()["data"]
        assert latest["recovery_blocked"] == "config_pending"
        assert "recover_config" in latest["allowed_actions"]
        assert "generated-fixture" not in str(latest)
        # Block all new installs before clone/update/bootstrap can execute.
        denied = client.post(base, json={"action": "bootstrap"})
        assert denied.status_code == 409 and denied.json()["detail"]["code"] == "config_pending"
        webui.write_text('{"env":{"OTHER":"manual"}}')
        endpoint = f"{base}/jobs/{job.job_id}/recover-config"
        failed = client.post(endpoint, json={})
        assert failed.status_code == 409
        assert webui.read_text() == '{"env":{"OTHER":"manual"}}'
        webui.write_bytes(original)
        response = client.post(endpoint, json={})
        assert response.status_code == 200, response.text
        result = response.json()["data"]
        assert result["phase"] == "failed"
        assert result["recheck_code"] == "config_recovered" and result["recovery_blocked"] is None
        assert not sync.token_recovery_path(extension).exists()
        assert not any(path.exists() for path in (root / ".env", extension, webui, export))
        assert "generated-fixture" not in response.text


def test_redis_settings_route_rejects_invalid_credentials_and_unauthorized_probe(monkeypatch):
    from fastapi import HTTPException

    from packages.pb_webui import ai_extension_api
    from packages.pb_webui.config import Config
    from packages.pb_webui.console_api_errors import register_console_api_exception_handlers
    from pallas.console.webui import media_redis_settings as settings

    def require_header(_config, *, x_pallas_token, token):
        assert token is None
        if x_pallas_token != "test-admin":
            raise HTTPException(403, "missing_write_access")

    monkeypatch.setattr(ai_extension_api, "check_pallas_write_token", require_header)
    monkeypatch.setattr(
        settings, "candidate_probe", lambda *_: pytest.fail("untrusted request must not reach Redis")
    )
    app = FastAPI()
    router = APIRouter()
    ai_extension_api.register_ai_extension_router(router, x="/api", plugin_config=Config())
    register_console_api_exception_handlers(app, api_prefix="/api")
    app.include_router(router)
    path = "/api/ai-extension/redis/test"
    with TestClient(app) as client:
        assert client.post(path, json={}).status_code == 403
        response = client.post(path, json={"url": "credential-example" * 4096}, headers={"X-Pallas-Token": "test-admin"})
        assert response.status_code == 422
        assert "credential-example" not in response.text


def test_redis_save_rechecks_and_writes_only_ai_file(managed, monkeypatch, tmp_path):
    from contextlib import nullcontext

    from pallas.console.cli import media_redis_install, media_redis_runtime
    from pallas.console.webui import media_redis_settings as settings

    root, ext, webui, _export = managed
    original = b"# keep\r\nREDIS_URL='redis://localhost/1' # inline\r\nTOKEN=existing\r\n"
    path = root / ".env"
    path.write_bytes(original)
    path.chmod(0o640)
    new_url = "redis://:candidate-example@localhost/2"
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1/0")
    monkeypatch.delenv("PALLAS_REDIS_URL", raising=False)
    for other in (ext, webui):
        other.write_text("{}")
    monkeypatch.setattr(settings, "local_settings_root", lambda: (root, ""))
    monkeypatch.setattr(settings, "runtime_running", lambda _: False)
    monkeypatch.setattr(settings, "ai_extension_config_path", lambda **_: ext)
    monkeypatch.setattr(settings, "media_token_config_lock", nullcontext)
    monkeypatch.setattr(media_redis_install, "media_redis_operation_lock", nullcontext)
    monkeypatch.setattr(media_redis_install, "resolve_ai_repo_root", lambda: root, raising=False)
    from pallas.console.cli import ai_supervisor

    monkeypatch.setattr(ai_supervisor, "running_in_docker", lambda: False)
    monkeypatch.setattr(ai_supervisor, "resolve_configured_ai_endpoint", lambda **_: ("127.0.0.1", 9099))
    monkeypatch.setattr(settings, "list_media_tasks", lambda **kw: {"total": 0})
    monkeypatch.setattr(settings, "broker_client", lambda *_a, **_kw: nullcontext(object()))
    monkeypatch.setattr(media_redis_runtime, "verify_media_redis_drained", lambda _client, **kw: None)
    probes = []
    monkeypatch.setattr(
        settings, "probe_redis_connection",
        lambda url, *, candidate: probes.append((url, candidate)) or settings.RedisProbeResult(
            ok=True, reason_code="redis_external_configured",
        ),
    )
    current = settings.read_settings().snapshot
    assert current.source == "file" and current.endpoint.db == 1 and current.editable
    monkeypatch.setattr(settings, "runtime_running", lambda _: True)
    with pytest.raises(media_redis_runtime.MediaRedisError, match="redis_runtime_running"):
        settings.save_connection(new_url, current.revision)
    assert path.read_bytes() == original
    monkeypatch.setattr(settings, "runtime_running", lambda _: False)
    saved = settings.save_connection(new_url, current.revision)
    assert saved.endpoint.db == 2 and saved.endpoint.has_auth and saved.restart_required
    assert "candidate-example" not in saved.model_dump_json()
    assert probes == [(new_url, True)]
    assert path.read_bytes() == original.replace(b"redis://localhost/1", new_url.encode())
    assert ext.read_text() == webui.read_text() == "{}"
    assert os.environ["REDIS_URL"] == "redis://127.0.0.1/0"
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o640
    with pytest.raises(media_redis_runtime.MediaRedisError, match="redis_revision_stale"):
        settings.save_connection(new_url, current.revision)
    if os.name == "posix":
        import shutil
        import tempfile
        from pathlib import Path

        base = Path(tempfile.mkdtemp(dir="/tmp"))
        shared = base / "Pallas-Bot-AI"
        try:
            shared.mkdir()
            shared.chmod(0o777)
            base.chmod(0o755)
            assert not settings.local_directory_trusted(shared)
            base.chmod(0o700)
            assert settings.local_directory_trusted(shared)
            shared.chmod(0o755)
            assert settings.local_directory_trusted(shared)
        finally:
            base.chmod(0o700)
            shutil.rmtree(base, ignore_errors=True)


@pytest.mark.parametrize("url", [
    "redis://host.example.test/1", "redis://169.254.169.254/1", "redis://localhost/1?db=0",
    "redis://localhost/1?ssl_cert_reqs=none", "unix:///tmp/private.sock",
])
def test_redis_candidate_target_is_fixed_to_authorized_addresses(monkeypatch, url):
    from pallas.console.webui import media_redis_settings as settings

    monkeypatch.delenv("PALLAS_MEDIA_REDIS_ALLOWED_IPS", raising=False)
    assert settings.candidate_target("redis://localhost/1")[0] == "127.0.0.1"
    with pytest.raises(settings.MediaRedisError, match="redis_target_forbidden|redis_config_invalid"):
        settings.candidate_target(url)


def test_redis_env_failed_write_rolls_back_and_symlink_is_rejected(monkeypatch, tmp_path):
    from pallas.console.webui import media_redis_settings as settings

    path = tmp_path / ".env"
    path.write_bytes(b"REDIS_URL=redis://localhost/1\n")
    before = settings.EnvFile.read(path)

    attempted = False
    def fail_once(_):
        nonlocal attempted
        if not attempted:
            attempted = True
            raise OSError("fsync failed")

    monkeypatch.setattr(settings, "sync_parent_directory", fail_once)
    with pytest.raises(settings.MediaRedisError, match="redis_write_recheck"):
        settings.write_env(path, before, b"REDIS_URL=redis://localhost/2\n")
    assert path.read_bytes() == before.content
    other = tmp_path / "other"
    other.write_bytes(b"untouched")
    path.unlink()
    try:
        path.symlink_to(other)
    except OSError:
        pytest.skip("symlinks not supported")
    with pytest.raises(settings.MediaRedisError, match="redis_config_invalid"):
        settings.EnvFile.read(path)
    assert other.read_bytes() == b"untouched"

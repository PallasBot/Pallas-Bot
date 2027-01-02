"""Exercise official release assets over a local HTTP transport, with real filesystem switches."""

import hashlib
import io
import json
import os
import tarfile
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from pallas.console.cli import ai_install, ai_management, ai_ops, ai_supervisor, media_redis_install
from pallas.console.webui import media_install_preflight as preflight
from pallas.console.webui import media_install_recovery as recovery
from pallas.console.webui import media_readiness
from pallas.console.webui.ai_install_progress import AiInstallJob
from pallas.core.shared.utils import update_network

COMMIT = "a" * 40
MANIFEST = "resource/media-assets-manifest.json"
REPO = "PallasBot/Pallas-Bot-AI"


def make_archive(tag, commit, bad=None):
    prefix = f"pallas-bot-ai-{tag}/"
    buffer = io.BytesIO()
    receipt = {"schema_version": 1, "tag": tag, "commit": commit, "submodules": {}}
    files = {
        ".pallas-ai-release.json": json.dumps(receipt),
        "pyproject.toml": '[project]\nname="pallas-bot-ai"',
        "app/bootstrap.py": "PALLAS_MANAGED_CONFIG_PREPARED_PROTOCOL = 1",
        "app/bootstrap_runtime.py": "PALLAS_SKIP_REDIS = True",
        "app/cli.py": "",
        "app/runtime_ctl.py": "",
        MANIFEST: json.dumps({"manifest_version": 1, "revision": tag}),
    }
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, content in files.items():
            info = tarfile.TarInfo(prefix + name)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content.encode()))
        if bad:
            name, kind = bad
            info = tarfile.TarInfo(name if name.startswith("/") else prefix + name)
            info.type = kind
            info.linkname = "app/cli.py"
            archive.addfile(info)
    return buffer.getvalue()


@pytest.fixture
def official(tmp_path, monkeypatch):
    state = SimpleNamespace(tag="v1.0.0", commit=COMMIT, missing="", corrupt=False, redirect="")
    monkeypatch.delenv("PALLAS_AI_ROOT", raising=False)
    monkeypatch.setattr(ai_ops, "DATA_ROOT", tmp_path)
    monkeypatch.setattr(ai_ops, "PROJECT_ROOT", tmp_path / "Bot")
    monkeypatch.setattr(ai_supervisor, "running_in_docker", lambda: False)
    monkeypatch.setattr(recovery, "running_in_docker", lambda: False)
    monkeypatch.setattr(ai_supervisor, "ai_runtime_status", lambda **kw: {})
    monkeypatch.setattr(media_readiness, "resolve_bash", lambda: None)
    monkeypatch.setattr(
        preflight, "listener_check", lambda *a, **kw: (preflight.check("port", "端口", "ok", "空闲"), ())
    )
    monkeypatch.setattr(ai_install.shutil, "which", lambda k: None if k in {"git", "bash"} else "/tool")
    monkeypatch.setattr(media_redis_install, "ping_external", lambda url: True)
    monkeypatch.setenv("PALLAS_REDIS_URL", "redis://localhost:9999/2")
    monkeypatch.setattr(update_network, "update_github_token", lambda: "private-example")
    monkeypatch.setattr(update_network, "load_update_network", lambda: {"mode": "direct", "proxy_url": ""})

    def respond(request):
        tag = state.tag
        name = f"pallas-bot-ai-{tag}.tar.gz"
        base = f"https://github.com/{REPO}/releases/download/{tag}/"
        if request.url.host == "api.github.com":
            assert request.headers["authorization"] == "Bearer private-example"
            if request.url.path == f"/repos/{REPO}/commits/{tag}":
                return httpx.Response(200, json={"sha": state.commit})
            assert request.url.path == f"/repos/{REPO}/releases/latest"
            assets = [
                {"name": n, "browser_download_url": base + n} for n in [name, "SHA256SUMS.txt"] if n != state.missing
            ]
            return httpx.Response(200, json={"tag_name": tag, "assets": assets, "draft": False, "prerelease": False})
        assert "authorization" not in request.headers
        if request.url.host == "raw.githubusercontent.com":
            return httpx.Response(200, json={"manifest_version": 1, "revision": tag})
        if request.url.host == "github.com" and state.redirect:
            return httpx.Response(302, headers={"Location": state.redirect})
        assert request.url.host in {"github.com", "release-assets.githubusercontent.com"}
        if request.url.path.endswith("SHA256SUMS.txt"):
            digest = hashlib.sha256(state.payload).hexdigest()
            return httpx.Response(200, text=state.sums if state.sums is not None else f"{digest}  {name}\n")
        return httpx.Response(200, content=state.payload + (b"bad" if state.corrupt else b""))

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    state.payload = make_archive(state.tag, state.commit)
    state.sums = None
    return state


def plan(action):
    return preflight.install_preflight(action=action, use_gpu=False, no_start=False, prepare_capabilities=[])


def test_gitless_install_update_and_recovery(official, monkeypatch):
    from pallas.console.cli import ai_release_archive as archive

    assert ai_install.ai_install_status()["can_clone"]
    preview = plan("clone_and_bootstrap")
    assert not preview.blockers
    assert not any(
        row.required and row.status == "missing" for row in media_readiness.local_preflight(None, False, False)
    )
    assert preview.source_kind == "release_archive"
    assert preview.archive.sha256 == hashlib.sha256(official.payload).hexdigest()
    root = archive.install_ai_release_archive(preview.archive)
    assert ai_management.trusted_target(root)
    assert ai_install.ai_install_status()["can_update"]
    assert preflight.source_version(root, "bootstrap")[1] == COMMIT
    assert not plan("bootstrap").blockers
    job = AiInstallJob(job_id="test", action="clone", target_version=COMMIT)
    job.input_digest = recovery.install_input_digest(root, job.action, {}, release_tag=official.tag)
    assert recovery.target_matches(job, root)
    receipt = root / ".pallas-ai-release.json"
    receipt.chmod(0o600)
    original = receipt.read_text()
    receipt.write_text(original.replace(official.tag, "v1.0.1"))
    assert not recovery.target_matches(job, root)
    receipt.write_text(original)
    (root / ".env").write_text("LOCAL=1")
    for folder in ("resource/models", ".venv", "logs", "data", ".pallas-media-redis"):
        (root / folder).mkdir(parents=True, exist_ok=True)
        (root / folder / "saved").write_text("preserved")
    official.tag, official.commit = "v2.0.0", "b" * 40
    official.payload = make_archive(official.tag, official.commit)
    update = archive.probe_ai_release_archive()
    rename = Path.rename

    def fail_switch(path, target):
        if target == root and (path / MANIFEST).read_text().find(official.tag) >= 0:
            raise OSError("private-example")
        return rename(path, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", fail_switch)
        with pytest.raises(archive.ArchiveError) as error:
            archive.update_ai_release_archive(root, update)
        assert "private-example" not in str(error.value)
    assert recovery.target_matches(job, root)
    assert len(list(root.rglob("saved"))) == 5
    assert (root / ".env").read_text() == "LOCAL=1"
    archive.update_ai_release_archive(root, update)
    assert not recovery.target_matches(job, root)
    assert (root / ".env").read_text() == "LOCAL=1"
    assert len(list(root.rglob("saved"))) == 5
    assert json.loads((root / MANIFEST).read_text())["revision"] == official.tag
    assert preflight.source_version(root, "bootstrap")[1] == official.commit


@pytest.mark.parametrize(
    "bad",
    [
        ("../escape", tarfile.REGTYPE),
        ("/escape", tarfile.REGTYPE),
        ("C:\\escape", tarfile.REGTYPE),
        ("evil", tarfile.SYMTYPE),
        ("evil", tarfile.LNKTYPE),
        ("evil", tarfile.FIFOTYPE),
        (".git/config", tarfile.REGTYPE),
        (".env", tarfile.REGTYPE),
    ],
)
def test_unsafe_member_never_published(official, bad):
    from pallas.console.cli import ai_release_archive as archive

    official.payload = make_archive(official.tag, official.commit, bad)
    with pytest.raises(archive.ArchiveError):
        archive.install_ai_release_archive(archive.probe_ai_release_archive())
    assert not ai_ops.default_ai_root().exists()


def test_digest_and_receipt_must_match_confirmed_release(official):
    from pallas.console.cli import ai_release_archive as archive

    preview = plan("clone")
    official.corrupt = True
    with pytest.raises(archive.ArchiveError):
        archive.install_ai_release_archive(preview.archive)
    official.corrupt = False
    official.payload = make_archive(official.tag, "f" * 40)
    changed = plan("clone")
    assert changed.revision != preview.revision
    for target in [preview.archive, changed.archive]:
        with pytest.raises(archive.ArchiveError):
            archive.install_ai_release_archive(target)
    assert not ai_ops.default_ai_root().exists()


def test_no_bare_tarball_or_untrusted_redirect(official):
    for name in ("SHA256SUMS.txt", "pallas-bot-ai-v1.0.0.tar.gz"):
        official.missing = name
        assert "官方尚未发布自包含归档包，当前需先安装 Git" in plan("clone").blockers
    official.missing = ""
    for sums in ["", "0" * 64 + "  other.tar.gz", "x" * 65537]:
        official.sums = sums
        assert plan("clone").blockers
    official.sums = None
    for url in ("https://outside.invalid/leak", "http://github.com/insecure", "https://user@github.com/"):
        official.redirect = url
        assert plan("clone").blockers
    official.redirect = "https://release-assets.githubusercontent.com/example/SHA256SUMS.txt"
    assert not plan("clone").blockers


@pytest.mark.parametrize("mode", ["custom", "direct", "environment"])
def test_controlled_manifest_and_git_proxy(monkeypatch, mode):
    proxy = "http://localhost:9876" if mode == "custom" else ""
    monkeypatch.setattr(update_network, "load_update_network", lambda: {"mode": mode, "proxy_url": proxy})
    monkeypatch.setenv("HTTPS_PROXY", "http://user:private@localhost:3128")
    monkeypatch.setenv("no_proxy", "localhost")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setattr(preflight.shutil, "which", lambda k: "/git")
    client = httpx.Client
    requests = []

    def transport(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(200, json={"manifest_version": 1, "revision": "stable"})
        if len(requests) == 2:
            return httpx.Response(302, headers={"Location": "https://outside.invalid"})
        return httpx.Response(200, content=b" " * 1024**2 + b'{"manifest_version":1,"revision":"oversize"}')

    def open_client(**kw):
        assert kw.get("trust_env", True) == (mode == "environment")
        assert kw.pop("proxy", "") == proxy
        assert kw["follow_redirects"] is False
        return client(transport=httpx.MockTransport(transport), **kw)

    def run(cmd, *, env, **kwargs):
        assert env["GIT_CONFIG_NOSYSTEM"] == "1"
        assert env["GIT_CONFIG_GLOBAL"] == os.devnull
        assert "credential.helper=" in cmd
        assert "http.followRedirects=false" in cmd
        assert "GIT_CONFIG_COUNT" not in env
        assert ("HTTPS_PROXY" in env and "no_proxy" in env) == (mode == "environment")
        assert (f"http.proxy={proxy}" in cmd) == (mode != "environment")
        return SimpleNamespace(returncode=0, stdout=COMMIT)

    monkeypatch.setattr(httpx, "Client", open_client)
    monkeypatch.setattr(preflight.subprocess, "run", run)
    assert preflight.source_version(None, "clone")[1] == COMMIT
    assert preflight.fetch_manifest(COMMIT)[1] == "stable"
    assert preflight.fetch_manifest(COMMIT)[1] is None
    assert preflight.fetch_manifest(COMMIT)[1] is None
    assert len(requests) == 3


def test_invalid_archive_provenance_blocks_execution(official):
    from pallas.console.cli import ai_release_archive as archive

    release = archive.probe_ai_release_archive()
    root = archive.install_ai_release_archive(release)
    receipt = root / archive.RECEIPT
    receipt.chmod(0o600)
    original = receipt.read_bytes()
    for invalid in [
        original + b" " * 65536,
        original.replace(b'"schema_version": 1', b'"schema_version": true'),
        original.replace(COMMIT.encode(), b"A" * 40),
        original.replace(b"v1.0.0", b"../tag"),
    ]:
        receipt.write_bytes(invalid)
        assert not ai_management.trusted_target(root)
        assert preflight.source_version(root, "bootstrap")[0].status == "failed"
    receipt.write_bytes(original)
    backup = receipt.rename(root / "copy")
    receipt.symlink_to(backup)
    assert not ai_management.trusted_target(root)
    receipt.unlink()
    assert preflight.source_version(root, "bootstrap")[0].status == "failed"
    backup.rename(receipt)
    (root / ".pallas-managed").unlink()
    assert not ai_supervisor.is_managed_ai_root(root)
    assert preflight.source_version(root, "bootstrap")[0].status == "failed"
    with pytest.raises(archive.ArchiveError):
        archive.update_ai_release_archive(root, release)


def test_archive_api_rejects_stale_plan_and_updates_with_external_redis(official, monkeypatch, tmp_path, webui_modules):
    from threading import Event

    from fastapi import APIRouter, FastAPI
    from fastapi.testclient import TestClient

    from packages.pb_webui import ai_extension_api
    from packages.pb_webui.config import Config
    from pallas.console.webui import ai_install_progress, ai_install_writeback

    monkeypatch.setattr(ai_extension_api, "check_pallas_write_token", lambda *_a, **_kw: None)
    monkeypatch.setattr(ai_install_progress, "_JOBS", {})
    monkeypatch.setattr(ai_install_progress, "_install_snapshot_path", lambda: tmp_path / "job.json")
    monkeypatch.setattr(ai_install_writeback, "apply_ai_install_connection_writeback", dict)
    monkeypatch.setattr(ai_install, "run_ai_bootstrap_captured", lambda **kw: (0, "private-example"))
    finished = Event()
    original = ai_install_progress.run_ai_install_job

    async def signal(*args, **kwargs):
        try:
            await original(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(ai_install_progress, "run_ai_install_job", signal)
    app = FastAPI()
    router = APIRouter()
    ai_extension_api.register_ai_extension_router(router, x="/api", plugin_config=Config())
    app.include_router(router)
    base = "/api/ai-extension/install"
    with TestClient(app) as client:
        options = {"action": "clone_and_bootstrap", "no_start": True}
        plan_id = client.post(base + "/plan", json=options).json()["data"]["plan_id"]
        official.payload += b"\0"
        assert client.post(base, json={**options, "plan_id": plan_id}).status_code == 409
        assert not ai_ops.default_ai_root().exists()
        for action in ("clone_and_bootstrap", "update"):
            options["action"] = action
            if action == "update":
                official.tag, official.commit = "v2.0.0", "c" * 40
                official.payload = make_archive(official.tag, official.commit)
                monkeypatch.setattr(ai_install.shutil, "which", lambda tool: "/tool")
            finished.clear()
            preview = client.post(base + "/plan", json=options).json()["data"]
            assert not preview["blocked_reasons"]
            result = client.post(base, json={**options, "plan_id": preview["plan_id"]})
            assert result.status_code == 200
            assert finished.wait(10)
            job = ai_install_progress.get_ai_install_job(result.json()["data"]["job_id"])
            assert job.phase == "done", job.as_dict()
            assert "private-example" not in str(job.as_dict())
            assert "redis://" not in str(job.as_dict())
            assert recovery.target_matches(job, ai_ops.default_ai_root())
            assert job.target_version == official.commit


def test_git_clone_and_update_do_not_expose_subprocess_errors(monkeypatch, tmp_path):
    proxy = "http://localhost:8765"
    monkeypatch.setattr(update_network, "load_update_network", lambda: {"mode": "custom", "proxy_url": proxy})
    monkeypatch.setenv("https_proxy", "http://private-example@localhost:3000")
    root = tmp_path / "runtime"
    monkeypatch.setattr(ai_install, "default_ai_clone_target", lambda: root)
    monkeypatch.setattr(ai_install.shutil, "which", lambda *_: "/git")
    monkeypatch.setattr(ai_install, "forbid_ai_clone", lambda: False)
    monkeypatch.setattr(ai_supervisor, "is_managed_ai_root", lambda *_: True)

    def run(cmd, *, env, **kw):
        assert f"http.proxy={proxy}" in cmd
        assert "https_proxy" not in env
        if "rev-parse" in cmd:
            return SimpleNamespace(returncode=0, stdout=COMMIT)
        return SimpleNamespace(returncode=1, stderr="private-example", stdout="")

    monkeypatch.setattr(ai_install.subprocess, "run", run)
    with pytest.raises(RuntimeError) as clone:
        ai_install.clone_ai_repo()
    assert "private-example" not in str(clone.value)
    (root / ".git").mkdir(parents=True)
    (root / "scripts").mkdir()
    (root / "scripts/ai_bootstrap.sh").touch()
    assert "private-example" not in str(ai_install.probe_ai_repo_update(root))
    with pytest.raises(RuntimeError) as update:
        ai_install.update_ai_repo(ai_root=root)
    assert "private-example" not in str(update.value)

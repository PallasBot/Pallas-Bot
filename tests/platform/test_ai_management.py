import shutil
import subprocess

import pytest

from pallas.console.cli import ai_install, ai_ops, ai_supervisor


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.delenv("PALLAS_AI_ROOT", raising=False)
    monkeypatch.setattr(ai_ops, "DATA_ROOT", tmp_path / "data")
    monkeypatch.setattr(ai_ops, "PROJECT_ROOT", tmp_path / "Bot")
    monkeypatch.setattr(ai_install, "forbid_ai_clone", lambda **kwargs: False)
    monkeypatch.setattr(ai_supervisor, "ai_runtime_status", lambda **kwargs: {"services": {}})
    root = ai_ops.sibling_ai_root()
    (root / "scripts").mkdir(parents=True)
    for name in ("ai_bootstrap.sh", "ctl.sh"):
        (root / "scripts" / name).touch()
    (root / "pyproject.toml").write_text('[project]\nname="pallas-bot-ai"')
    for args in (
        ["init", "-b", "dev"],
        ["add", "."],
        ["-c", "user.name=test", "-c", "user.email=test@example.org", "commit", "-m", "init"],
        ["remote", "add", "origin", "."],
        ["push", "-u", "origin", "dev"],
    ):
        subprocess.run(["git", *args], cwd=root, check=True)
    return root


def test_read_only_version(repo):
    status = ai_install.ai_install_status()
    assert status["has_update"] is False
    assert status["installed_ref"] == status["latest_ref"]
    assert not status["can_update"]
    assert not (repo / ".git/FETCH_HEAD").exists()


def test_management(repo, monkeypatch):
    from pallas.console.cli.ai_management import change_management, register_root

    other = repo.parent / "custom"
    shutil.copytree(repo, other)
    with pytest.raises(ValueError, match="未登记"):
        change_management(str(other), True, str(repo))
    register_root(other)
    change_management(str(repo), True, str(repo))
    assert ai_supervisor.is_managed_ai_root(repo)
    change_management(str(repo), False, str(repo))
    assert not ai_supervisor.is_managed_ai_root(repo)
    monkeypatch.setattr(ai_supervisor, "service_running", lambda *_: True)
    with pytest.raises(ValueError, match="停止"):
        change_management(str(other), True, str(repo))
    monkeypatch.setattr(ai_supervisor, "service_running", lambda *_: False)
    change_management(str(other), True, str(repo))
    assert ai_ops.resolve_ai_repo_root() == other
    assert ai_supervisor.is_managed_ai_root(other)
    assert not (other / ".pallas-managed").exists()
    with pytest.raises(ValueError, match="当前目录"):
        change_management(str(repo), True, str(repo))


def test_custom_install_target(repo):
    from pallas.console.cli.ai_management import change_management, register_root

    target = repo.parent / "new-runtime"
    register_root(target)
    change_management(str(target), True, str(repo))
    assert ai_ops.resolve_ai_repo_root() is None
    assert ai_install.default_ai_clone_target() == target
    assert ai_install.ai_install_status()["can_clone"]
    assert not target.exists()


def test_directory_api(repo, monkeypatch, webui_modules):
    from fastapi import APIRouter, FastAPI, HTTPException
    from fastapi.testclient import TestClient

    from packages.pb_webui import ai_extension_api
    from packages.pb_webui.config import Config

    def denied(*args, **kwargs):
        raise HTTPException(status_code=403)

    app = FastAPI()
    router = APIRouter()
    ai_extension_api.register_ai_extension_router(router, x="/api", plugin_config=Config())
    app.include_router(router)
    route = "/api/ai-extension/directory"
    with TestClient(app) as client:
        payload = {"action": "browse", "path": str(repo.parent)}
        monkeypatch.setattr(ai_extension_api, "check_pallas_write_token", denied)
        assert client.post(route, json=payload).status_code == 403
        monkeypatch.setattr(ai_extension_api, "check_pallas_write_token", lambda *args, **kwargs: None)
        entries = client.post(route, json=payload).json()["data"]["entries"]
        assert any(entry["path"] == str(repo) for entry in entries)
        link = repo.parent / "link"
        link.symlink_to(repo, target_is_directory=True)
        assert client.post(route, json={"action": "register", "path": str(link)}).status_code == 409
        payload = {"action": "manage", "path": str(repo), "expected": str(repo), "installed": True}
        assert client.post(route, json=payload).status_code == 409
        assert not ai_supervisor.is_managed_ai_root(repo)
        assert client.post(route, json={**payload, "confirm": True}).status_code == 200
        assert ai_supervisor.is_managed_ai_root(repo)


def test_read_only_version_local_ahead(repo):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

    git("branch", "upstream")
    git("branch", "--set-upstream-to=upstream")
    git("-c", "user.name=test", "-c", "user.email=test@example.org", "commit", "--allow-empty", "-m", "ahead")
    assert ai_install.read_ai_refs(repo)["has_update"] is False
    git("checkout", "upstream")
    git("branch", "--set-upstream-to=dev")
    assert ai_install.read_ai_refs(repo)["has_update"] is True
    git("-c", "user.name=test", "-c", "user.email=test@example.org", "commit", "--allow-empty", "-m", "fork")
    diverged = ai_install.read_ai_refs(repo)
    assert diverged["has_update"] is None
    remote = repo.parent / "remote"
    git("clone", "--bare", ".", str(remote))
    git("remote", "set-url", "origin", str(remote))
    git("branch", "--set-upstream-to=origin/dev")
    new = git(
        "--git-dir",
        str(remote),
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.org",
        "commit-tree",
        "dev^{tree}",
        "-p",
        "dev",
        "-m",
        "remote",
    )
    git("--git-dir", str(remote), "update-ref", "refs/heads/dev", new)
    unknown = ai_install.read_ai_refs(repo)
    assert unknown["has_update"] is None
    assert unknown["error"] != diverged["error"]
    assert not (repo / ".git/FETCH_HEAD").exists()


@pytest.mark.parametrize("text", ["{", "[]", '{"roots":[1]}', '{"selected":false}', '{"managed":"false"}'])
def test_invalid_management_does_not_fall_back(repo, text):
    path = ai_ops.management_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    with pytest.raises(ValueError, match="管理配置"):
        ai_ops.resolve_ai_repo_root()


def test_switch_checks_target_health(repo, monkeypatch):
    from pallas.console.cli.ai_management import check_switch

    target = repo.parent / "other"
    monkeypatch.setattr(ai_supervisor, "ai_runtime_status", lambda *, ai_root: {"health": {"ok": ai_root == target}})
    with pytest.raises(ValueError, match="停止"):
        check_switch(repo, target)


def test_detach_keeps_running_managed_redis(repo, monkeypatch):
    from types import SimpleNamespace
    from pallas.console.cli import media_redis_install
    from pallas.console.cli.ai_management import change_management

    change_management(str(repo), True, str(repo))
    choice = SimpleNamespace(public=SimpleNamespace(source="managed", reason_code="redis_managed_verified"))
    monkeypatch.setattr(media_redis_install, "local_media_redis", lambda *a, **kw: choice)
    with pytest.raises(ValueError, match="Redis"):
        change_management(str(repo), False, str(repo))
    assert ai_supervisor.is_managed_ai_root(repo)


def test_recheck_requires_original_install_directory(repo, monkeypatch):
    from pallas.console.webui import media_install_recovery as recovery
    from pallas.console.webui.ai_install_progress import AiInstallJob

    monkeypatch.setattr(recovery, "managed_ai_root", lambda: repo)
    monkeypatch.setattr(recovery, "running_in_docker", lambda: False)
    monkeypatch.setattr(recovery, "is_managed_ai_root", lambda root: True)
    job = AiInstallJob(job_id="test", action="clone", target_version=recovery.git_read(repo, "rev-parse", "HEAD"))
    assert not recovery.target_matches(job, repo)
    job.input_digest = recovery.install_input_digest(repo.parent / "old", job.action, {})
    assert not recovery.target_matches(job, repo)
    job.input_digest = recovery.install_input_digest(repo, job.action, {})
    assert recovery.target_matches(job, repo)

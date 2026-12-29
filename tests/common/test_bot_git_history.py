import subprocess
from pathlib import Path

import pytest


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
        cwd=repo,
        text=True,
        stderr=subprocess.PIPE,
    ).strip()


def commit(repo: Path, name: str) -> str:
    (repo / name).write_text(name, encoding="utf-8")
    git(repo, "add", name)
    git(repo, "commit", "-m", name)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def git_history(tmp_path, monkeypatch, webui_modules):
    from packages.pb_webui import bot_git_manage as manage
    from packages.pb_webui import manager

    monkeypatch.setattr(manager, "pb_webui_data_dir", lambda: tmp_path)

    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-b", "dev")
    older = commit(origin, "older")
    middle = commit(origin, "middle")
    git(origin, "checkout", "-b", "side", older)
    divergent = commit(origin, "divergent")
    git(origin, "checkout", "dev")
    git(origin, "merge", "--no-ff", "side", "-m", "merge")
    latest = git(origin, "rev-parse", "HEAD")
    local = tmp_path / "local"
    git(tmp_path, "clone", str(origin), str(local))
    git(local, "checkout", "--detach", middle)
    monkeypatch.setattr(manage, "bot_repo_root", lambda: local)
    monkeypatch.setattr(manage, "inspect_bot_deployment", lambda: {"git_available": True})
    monkeypatch.setattr(manage, "resolve_bot_upstream_ref", lambda **_: "origin/dev")
    monkeypatch.setattr(manage, "get_bot_current_version", lambda: {"commit": git(local, "rev-parse", "HEAD")})
    return manage, local, older, middle, divergent, latest


def test_detached_update_prefers_stable_branch_over_remote_default(git_history, monkeypatch):
    from pallas.console.webui import update_manager

    manage, local, older, *_ = git_history
    assert manage.normalize_bot_git_track_branch("") == manage.require_bot_git_track_branch("") == ""
    assert manage.normalize_bot_git_track_branch("dev") == manage.require_bot_git_track_branch("dev") == "dev"
    monkeypatch.setattr(update_manager, "_BOT_ROOT", local)
    git(local, "update-ref", "refs/remotes/origin/main", older)
    assert update_manager.resolve_bot_upstream_ref() == "origin/main"
    assert update_manager.resolve_bot_upstream_ref(preferred_branch="dev") == "origin/dev"
    git(local, "checkout", "dev")
    assert update_manager.resolve_bot_upstream_ref() == "origin/dev"


@pytest.mark.asyncio
async def test_history_compares_ancestry_not_log_order(git_history):
    manage, _local, older, middle, divergent, latest = git_history
    payload = await manage.load_bot_git_history_payload(mode="commit", branch="dev", fetch=False)
    assert {item["ref"]: item["relation"] for item in payload["items"]} == {
        latest: "descendant",
        middle: "current",
        divergent: "unknown",
        older: "ancestor",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("mask_exit_code", [False, True])
async def test_conflicting_stash_stops_update_and_keeps_local_edit(git_history, monkeypatch, mask_exit_code):
    manage, local, older, *_ = git_history
    spawn = manage.asyncio.create_subprocess_exec

    async def wrapped_git(*args, **kwargs):
        proc = await spawn(*args, **kwargs)
        if args[1:3] == ("stash", "apply"):
            from types import SimpleNamespace

            return SimpleNamespace(communicate=proc.communicate, returncode=0)
        return proc

    if mask_exit_code:
        monkeypatch.setattr(manage.asyncio, "create_subprocess_exec", wrapped_git)
    (local / "middle").write_text("local edit")
    with pytest.raises(manage.BotGitUpdateError, match="stash") as failure:
        await manage.apply_bot_git_target(mode="commit", preferred_branch="dev", target_ref=older)
    assert failure.value.status_code == 409
    assert failure.value.error_code == "git_stash_conflict"
    assert failure.value.recovery_ref.startswith("refs/pallas/updates/")
    assert git(local, "rev-parse", failure.value.recovery_ref) == git(local, "rev-parse", "refs/stash^1")
    assert failure.value.stash_sha == git(local, "rev-parse", "refs/stash")
    assert failure.value.stash_sha in failure.value.detail
    assert failure.value.conflict_files == ("middle",)
    assert git(local, "show", "refs/stash:middle") == "local edit"
    assert git(local, "diff", "--name-only", "--diff-filter=U") == "middle"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operation", "error_code"), [("push", "git_stash_push_failed"), ("apply", "git_stash_restore_failed")]
)
async def test_interrupted_stash_reports_safe_recovery_point(git_history, monkeypatch, operation, error_code):
    manage, local, older, middle, *_ = git_history
    spawn = manage.asyncio.create_subprocess_exec

    async def interrupt_stash(*args, **kwargs):
        if args[1:3] == ("stash", operation):
            if operation == "push":
                proc = await spawn(*args, **kwargs)
                await proc.communicate()
                assert proc.returncode == 0
            raise OSError(f"Cannot access {local}/ghp_secret")
        return await spawn(*args, **kwargs)

    monkeypatch.setattr(manage.asyncio, "create_subprocess_exec", interrupt_stash)
    (local / "middle").write_text("local edit")
    with pytest.raises(manage.BotGitUpdateError) as failure:
        await manage.apply_bot_git_target(mode="commit", preferred_branch="dev", target_ref=older)
    error = failure.value
    assert error.error_code == error_code
    assert git(local, "rev-parse", error.recovery_ref) == middle
    assert error.stash_sha == git(local, "rev-parse", "refs/stash")
    assert error.conflict_files == ()
    assert "ghp_secret" not in error.detail
    assert str(local) not in error.detail


@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [False, True])
async def test_git_update_failure_record_survives_reload(git_history, monkeypatch, tmp_path, batch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    import httpx
    from fastapi import APIRouter, FastAPI

    from packages.pb_webui import manager, update_api, webui_auto_update
    from pallas.console.cli import bot_process
    from pallas.console.webui import update_apply_progress as jobs

    _, local, older, middle, *_ = git_history
    (local / "middle").write_text("local edit")
    monkeypatch.setattr(jobs, "history_path", lambda: tmp_path / "jobs.json")
    monkeypatch.setattr(update_api, "check_pallas_write_token", lambda *args, **kwargs: None)
    monkeypatch.setattr(manager, "inspect_bot_deployment", lambda: {"git_available": True, "docker": False})
    monkeypatch.setattr(bot_process, "bot_lifecycle_available", lambda: True)
    schedule = Mock()
    monkeypatch.setattr(bot_process, "schedule_bot_restart", schedule)
    completed = asyncio.Queue()
    run_job = jobs.run_update_apply_job

    async def run_test_job(job, runner):
        await run_job(job, runner)
        await completed.put(job)

    monkeypatch.setattr(jobs, "run_update_apply_job", run_test_job)
    config = SimpleNamespace(pallas_bot_auto_update_enabled=True, pallas_plugins_auto_update_enabled=True)
    if batch:
        error = manager.BotGitUpdateError(
            "恢复本地改动存在冲突，已保留 stash。",
            error_code="git_stash_conflict",
            recovery_ref="refs/pallas/updates/" + "a" * 32,
            stash_sha="b" * 40,
            conflict_files=("middle", "/private/secret", "src/ghp_secret"),
        )
        monkeypatch.setattr(webui_auto_update, "apply_bot_update", AsyncMock(side_effect=error))
        monkeypatch.setattr(webui_auto_update, "bot_auto_update_eligibility", lambda *args: (True, ""))
        monkeypatch.setattr(
            webui_auto_update, "_load_bot_check", AsyncMock(return_value={"has_update": True, "latest_tag": "v9"})
        )
        monkeypatch.setattr(webui_auto_update, "_run_plugins_target", AsyncMock(return_value={"result": "applied"}))
        monkeypatch.setattr(webui_auto_update, "notify_superusers_auto_update", AsyncMock())
        monkeypatch.setattr(webui_auto_update, "_patch_target", lambda *args: None)
        monkeypatch.setattr(webui_auto_update, "save_auto_update_state", lambda *args: None)
        monkeypatch.setattr(webui_auto_update, "auto_update_status_payload", lambda config: {})

    app = FastAPI()
    router = APIRouter()
    update_api.register_update_router(router, x="/api", plugin_config=config)
    app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/update/auto/run-once" if batch else "/api/update/git/bot/apply",
            json=None if batch else {"mode": "commit", "branch": "dev", "ref": older, "restart": True},
        )
        assert response.status_code == 200
        job = await asyncio.wait_for(completed.get(), 5)
        route = f"/api/update/jobs/{job.job_id}"
        live = job.as_dict()
        assert (await client.get(route)).json()["data"] == live
        jobs.clear_update_apply_jobs_for_tests()
        assert (await client.get(route)).json()["data"]["result"] == jobs.update_history()[0]["result"]
        persisted = (await client.get("/api/update/jobs/history")).json()["data"][0]
        for row in (live, persisted):
            assert row["phase"] == "failed"
            assert row["restart"] is False
            assert row["result"]["restart_scheduled"] is False
            failure = row["result"]["tick"]["targets"]["bot"] if batch else row["result"]
            assert failure["error_code"] == "git_stash_conflict"
            assert failure["conflict_files"] == ["middle"]
            if batch:
                assert row["result"]["tick"]["targets"]["plugins"]["restart_scheduled"] is False
                assert failure["restart_scheduled"] is False
                assert failure["recovery_ref"] == "refs/pallas/updates/" + "a" * 32
                assert failure["stash_sha"] == "b" * 40
            else:
                assert git(local, "rev-parse", failure["recovery_ref"]) == middle
                assert failure["stash_sha"] == git(local, "rev-parse", "refs/stash")
        schedule.assert_not_called()


@pytest.mark.asyncio
async def test_latest_release_from_branch_checks_out_exact_tag(git_history, monkeypatch):
    from unittest.mock import AsyncMock

    manage, local, older, _, _, latest = git_history
    git(local, "checkout", "dev")
    git(local.parent / "origin", "tag", "--no-sign", "-a", "v1.2.3", "-m", "release", older)
    git(local, "branch", "v1.2.3", latest)
    monkeypatch.setattr(manage, "fetch_latest_bot_release", AsyncMock(return_value={"tag": "v1.2.3"}))
    await manage.apply_bot_git_target(mode="release")
    assert git(local, "rev-parse", "HEAD") == older
    assert git(local, "rev-parse", "dev") == latest


@pytest.mark.asyncio
async def test_unavailable_dependency_blocks_git_switch_and_keeps_recovery_ref(git_history):
    manage, local, older, middle, *_ = git_history
    git(local, "checkout", "-b", "test-build", older)
    (local / "pyproject.toml").write_text('[project]\ndependencies=["pallas-unavailable-test>=5"]')
    git(local, "add", "pyproject.toml")
    target = commit(local, "bad")
    git(local, "checkout", "--detach", middle)
    with pytest.raises(manage.BotGitUpdateError, match="pallas-unavailable-test"):
        await manage.apply_bot_git_target(mode="commit", preferred_branch="dev", target_ref=target, strategy="force")
    assert git(local, "rev-parse", "HEAD") == middle
    result = await manage.apply_bot_git_target(mode="commit", preferred_branch="dev", target_ref=older)
    assert git(local, "rev-parse", result["recovery_ref"]) == middle
    assert result["target_commit"] == older


@pytest.mark.asyncio
async def test_automatic_update_rechecks_dirty_tree_before_switch(git_history):
    manage, local, older, middle, *_ = git_history
    (local / "middle").write_text("edit during fetch")
    with pytest.raises(manage.DirtyWorktreeError):
        await manage.apply_bot_git_target(mode="commit", preferred_branch="dev", target_ref=older, require_clean=True)
    assert git(local, "rev-parse", "HEAD") == middle
    assert not git(local, "stash", "list")


@pytest.mark.asyncio
async def test_safe_commit_selection_preserves_branches_and_restores_local_changes(git_history):
    manage, local, older, middle, _divergent, latest = git_history
    git(local, "checkout", "dev")
    (local / "unsaved").write_text("user data", encoding="utf-8")
    result = await manage.apply_bot_git_target(mode="commit", preferred_branch="dev", target_ref=older)
    assert git(local, "rev-parse", "HEAD") == older
    assert git(local, "rev-parse", "dev") == latest
    assert git(local, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
    assert (local / "unsaved").read_text(encoding="utf-8") == "user data"
    assert "原有分支保持不变" in result["message"]

    # Return to latest without resetting the named branch; then demonstrate
    # an actual fast forward when targeting an intermediate newer commit.
    await manage.apply_bot_git_target(mode="commit", preferred_branch="dev")
    assert git(local, "rev-parse", "HEAD") == latest
    assert git(local, "rev-parse", "--abbrev-ref", "HEAD") == "dev"
    git(local, "checkout", "-b", "main", older)
    git(local, "branch", "-D", "dev")
    git(local, "checkout", "-b", "dev", older)
    await manage.apply_bot_git_target(mode="commit", preferred_branch="dev", target_ref=middle)
    assert git(local, "rev-parse", "dev") == middle
    assert git(local, "rev-parse", "--abbrev-ref", "HEAD") == "dev"

    # A locally divergent named branch should never be reset by the "safe"
    # path. The remote target is checked out detached instead.
    local_commit = commit(local, "local-only")
    await manage.apply_bot_git_target(mode="commit", preferred_branch="dev")
    assert git(local, "rev-parse", "HEAD") == latest
    assert git(local, "rev-parse", "dev") == local_commit
    assert (local / "unsaved").read_text(encoding="utf-8") == "user data"

    # Unreferenced commits made on detached HEAD are not abandoned silently.
    detached_only = commit(local, "detached-only")
    with pytest.raises(manage.BotGitUpdateError, match="尚未归属任何分支"):
        await manage.apply_bot_git_target(mode="commit", preferred_branch="dev", target_ref=older)
    assert git(local, "rev-parse", "HEAD") == detached_only


def test_runtime_overlay_precedes_image_for_plugins(tmp_path, monkeypatch):
    import pallas
    from pallas.console.webui.plugin_version_control import compatibility_for_min
    from pallas.core.foundation import bot_version

    monkeypatch.setenv("PALLAS_BOT_VERSION", "v4.8.0")
    monkeypatch.setattr(bot_version, "pallas_bot_repo_root", lambda: tmp_path)
    bot_version.write_runtime_overlay_version("v4.8.2")
    assert pallas.package_version() == "4.8.2"
    assert compatibility_for_min("4.8.2") == "compatible"
    assert compatibility_for_min("4.8.3") == "incompatible"
    bot_version.write_runtime_overlay_version("bad")
    assert pallas.package_version() == "4.8.0"


@pytest.mark.asyncio
async def test_concurrent_worktree_stash_is_neither_applied_nor_dropped(git_history, monkeypatch):
    manage, local, older, *_ = git_history
    other = local.parent / "other"
    git(local, "worktree", "add", "--detach", str(other))
    (other / "foreign").write_text("foreign")
    (local / "mine").write_text("mine")
    spawn = manage.asyncio.create_subprocess_exec

    async def interleave(*args, **kwargs):
        proc = await spawn(*args, **kwargs)
        if args[1:3] == ("stash", "push"):
            await proc.wait()
            git(other, "stash", "push", "-u", "-m", "foreign")
        return proc

    monkeypatch.setattr(manage.asyncio, "create_subprocess_exec", interleave)
    result = await manage.apply_bot_git_target(mode="commit", preferred_branch="dev", target_ref=older)
    assert (local / "mine").read_text() == "mine"
    assert not (local / "foreign").exists()
    assert git(local, "stash", "list", "-1").endswith("foreign")
    assert git(local, "rev-parse", "stash@{1}") in result["message"]


@pytest.mark.parametrize(
    ("metadata", "installed", "expected"),
    [
        ('[tool.pallas.update]\nrecommended-nonebot = "2.6.0"', "2.5.0", "manual_sync_needed"),
        ('[tool.pallas.update]\nrecommended-nonebot = "2.6.0"', "2.6.0", "ready"),
        ('[tool.pallas.update]\nrecommended-nonebot = "2.6.0"', "2.6.1", "ready"),
        ('[tool.pallas.update]\nrecommended-nonebot = "2.6.0"', "unknown", "unknown"),
        ('[tool.pallas.update]\nrecommended-nonebot = "garbage"', "2.5.0", "invalid"),
        ('[tool.pallas.update]\nrecommended-nonebot = ""', "2.5.0", "invalid"),
        ('[tool.pallas.update]\nrecommended-nonebot = "2.6.0rc1"', "2.5.0", "invalid"),
        ("[tool.pallas.update]\nrecommended-nonebot = 260", "2.5.0", "invalid"),
        ('[tool.pallas.update]\nrecommended-nonebot = "2.3.0"', "2.5.0", "invalid"),
        ('[tool.pallas]\nupdate = "invalid"', "2.5.0", "invalid"),
        ("", "2.5.0", "not_declared"),
    ],
)
def test_source_dependency_recommendation_only_uses_valid_target_metadata(metadata, installed, expected):
    from pallas.core.shared.utils.update_preflight import source_dependency_notice, source_dependency_status

    text = '[project]\ndependencies=["nonebot2[fastapi]>=2.4.4"]\n' + metadata
    status = source_dependency_status(text, installed)
    assert status["status"] == expected
    assert status["automatic_sync"] is False
    if expected == "manual_sync_needed":
        assert status["installed_version"] == "2.5.0"
        assert status["recommended_version"] == "2.6.0"
        assert "--inexact" in status["manual_sync"]
        assert "nonebot2==2.6.0" in status["manual_sync"]
        assert "--dry-run" in status["preview"]
        assert status["requires_stop"] is True
        assert "未同步依赖" in source_dependency_notice(status)
    else:
        assert "manual_sync" not in status
        assert not source_dependency_notice(status)


def test_source_dependency_recommendation_with_unknown_install_or_bad_specifier(monkeypatch):
    from pallas.core.shared.utils import update_preflight

    def missing_package(_name):
        raise update_preflight.importlib.metadata.PackageNotFoundError("nonebot2")

    monkeypatch.setattr(update_preflight.importlib.metadata, "version", missing_package)
    metadata = '[tool.pallas.update]\nrecommended-nonebot = "2.6.0"'
    status = update_preflight.source_dependency_status('[project]\ndependencies=["nonebot2>=2.4.4"]\n' + metadata)
    assert status["status"] == "unknown"
    assert "manual_sync" not in status
    status = update_preflight.source_dependency_status(
        '[project]\ndependencies=["nonebot2>=broken@"]\n' + metadata, "2.5.0"
    )
    assert status["status"] == "invalid"
    assert "manual_sync" not in status


@pytest.mark.asyncio
async def test_git_updates_report_stale_dependency_then_ready_and_rollback(git_history, monkeypatch):
    from pallas.core.shared.utils import update_preflight

    manage, local, _older, _middle, _divergent, _latest = git_history
    origin = local.parent / "origin"
    project = '[project]\ndependencies=["nonebot2>=2.4.4"]\n'
    (origin / "pyproject.toml").write_text(project, encoding="utf-8")
    git(origin, "add", "pyproject.toml")
    previous = commit(origin, "before-recommendation")
    (origin / "pyproject.toml").write_text(
        project + '[tool.pallas.update]\nrecommended-nonebot="2.6.0"\n',
        encoding="utf-8",
    )
    git(origin, "add", "pyproject.toml")
    target = commit(origin, "recommended")
    actual_version = "2.5.0"
    status_fn = update_preflight.source_dependency_status

    def installed_status(text):
        return status_fn(text, actual_version)

    # Keep the real fetch, target resolution, requirements preflight and Git
    # switch; inject only the installed-version observation and startup probe.
    monkeypatch.setattr(update_preflight, "source_dependency_status", installed_status)
    monkeypatch.setattr(manage, "check_runtime", lambda root: None)
    result = await manage.apply_bot_git_target(mode="commit", preferred_branch="dev", target_ref=target)
    assert git(local, "rev-parse", "HEAD") == target
    assert result["source_dependencies"]["status"] == "manual_sync_needed"
    assert "未同步依赖" in result["message"]

    actual_version = "2.6.0"
    result = await manage.apply_bot_git_target(mode="commit", preferred_branch="dev", target_ref=target)
    assert result["source_dependencies"]["status"] == "ready"
    assert "未同步依赖" not in result["message"]

    actual_version = "2.5.0"
    result = await manage.apply_bot_git_target(mode="commit", preferred_branch="dev", target_ref=previous)
    assert git(local, "rev-parse", "HEAD") == previous
    assert result["source_dependencies"]["status"] == "not_declared"
    assert "NoneBot" not in result["message"]

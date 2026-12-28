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
async def test_conflicting_stash_stops_update_and_keeps_local_edit(git_history):
    manage, local, older, *_ = git_history
    (local / "middle").write_text("local edit")
    with pytest.raises(manage.BotGitUpdateError, match="stash") as failure:
        await manage.apply_bot_git_target(mode="commit", preferred_branch="dev", target_ref=older)
    assert failure.value.status_code == 409
    assert git(local, "rev-parse", "refs/stash") in failure.value.detail
    assert git(local, "show", "refs/stash:middle") == "local edit"
    assert git(local, "diff", "--name-only", "--diff-filter=U") == "middle"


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
    assert (local / "mine").read_text() == "mine" and not (local / "foreign").exists()
    assert git(local, "stash", "list", "-1").endswith("foreign")
    assert git(local, "rev-parse", "stash@{1}") in result["message"]

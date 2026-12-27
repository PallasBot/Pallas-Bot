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

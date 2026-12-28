"""Native Windows coverage of the legacy Git updater and managed-mode boundary.

The Git fixtures do not contact remote services or change the CI virtualenv.
The updater, uv command, Python interpreter and filesystem are real.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from packaging.version import Version


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
        cwd=root,
        text=True,
        encoding="utf-8",
        stderr=subprocess.PIPE,
    ).strip()


def installed_packages(root: Path) -> list[dict]:
    raw = subprocess.check_output(
        ["uv", "pip", "list", "--python", sys.executable, "--format", "json"],
        cwd=root,
        encoding="utf-8",
    )
    return sorted(json.loads(raw), key=lambda package: package["name"])


def nonebot_fingerprint() -> str:
    metadata = importlib.metadata.distribution("nonebot2").read_text("METADATA")
    assert metadata is not None
    return hashlib.sha256(metadata.encode()).hexdigest()


@pytest.fixture
def legacy_git_fixture(tmp_path, monkeypatch, webui_modules):
    from packages.pb_webui import bot_git_manage as manage
    from packages.pb_webui import manager

    origin = tmp_path / "local origin"
    origin.mkdir()
    git(origin, "init", "-b", "dev")
    (origin / "bot.py").write_text("# old bot\n", encoding="utf-8")
    (origin / ".gitignore").write_text(".venv/\ndata/\n", encoding="utf-8")
    installed = Version(importlib.metadata.version("nonebot2"))
    # Make the recommendation deliberately newer without claiming it exists upstream.
    recommended = f"{installed.major + 1}.0.0"
    (origin / "pyproject.toml").write_text(
        '[project]\nname = "test-deployment"\nversion = "0.1.0"\n'
        'requires-python = ">=3.12"\ndependencies = ["nonebot2>=2.4.4"]\n',
        encoding="utf-8",
    )
    git(origin, "add", ".")
    git(origin, "commit", "--no-gpg-sign", "-m", "old")
    old = git(origin, "rev-parse", "HEAD")
    with (origin / "pyproject.toml").open("a", encoding="utf-8") as stream:
        stream.write(f'\n[tool.pallas.update]\nrecommended-nonebot = "{recommended}"\n')
    (origin / "bot.py").write_text("# new bot\n", encoding="utf-8")
    git(origin, "add", ".")
    git(origin, "commit", "--no-gpg-sign", "-m", "new")
    target = git(origin, "rev-parse", "HEAD")
    (origin / "pyproject.toml").write_text(
        '[project]\nname = "test-deployment"\nversion = "0.1.0"\n'
        'requires-python = ">=3.12"\ndependencies = ["pallas-unavailable-windows-test>=1"]\n',
        encoding="utf-8",
    )
    git(origin, "add", ".")
    git(origin, "commit", "--no-gpg-sign", "-m", "unsatisfied dependencies")
    invalid = git(origin, "rev-parse", "HEAD")
    deployment = tmp_path / "legacy deployment 测试"
    git(tmp_path, "clone", origin.as_posix(), deployment.as_posix())
    git(deployment, "checkout", "--detach", old)
    test_repo = Path(__file__).resolve().parents[2]
    # The real subprocess runtime import check can import Pallas from the checkout
    # even if the test interpreter was installed without an editable project.
    monkeypatch.setenv("PYTHONPATH", str(test_repo))
    monkeypatch.delenv("PALLAS_SOURCE_SUPERVISOR", raising=False)
    monkeypatch.setattr(manager, "pb_webui_data_dir", lambda: tmp_path)
    monkeypatch.setattr(manage, "bot_repo_root", lambda: deployment)
    monkeypatch.setattr(manage, "resolve_bot_upstream_ref", lambda **_: "origin/dev")
    monkeypatch.setattr(manage, "get_bot_current_version", lambda: {"commit": git(deployment, "rev-parse", "HEAD")})
    return manage, deployment, test_repo, old, target, invalid, recommended


@pytest.mark.asyncio
async def test_legacy_git_update_does_not_mutate_python_environment(legacy_git_fixture):
    manage, deployment, test_repo, old, target, invalid, recommended = legacy_git_fixture
    before = installed_packages(test_repo)
    fingerprint = nonebot_fingerprint()
    assert not (deployment / ".venv").exists()
    # The real Git preflight must reject unavailable dependencies before changing HEAD.
    with pytest.raises(manage.BotGitUpdateError, match="pallas-unavailable-windows-test"):
        await manage.apply_bot_git_target(mode="commit", preferred_branch="dev", target_ref=invalid)
    assert git(deployment, "rev-parse", "HEAD") == old
    result = await manage.apply_bot_git_target(mode="commit", preferred_branch="dev", target_ref=target)
    assert git(deployment, "rev-parse", "HEAD") == target
    assert git(deployment, "rev-parse", result["recovery_ref"]) == old
    assert result["source_dependencies"]["status"] == "manual_sync_needed"
    assert result["source_dependencies"]["recommended_version"] == recommended
    assert result["source_dependencies"]["automatic_sync"] is False
    assert result["source_dependencies"]["requires_stop"] is True
    assert installed_packages(test_repo) == before
    assert nonebot_fingerprint() == fingerprint
    assert not (deployment / ".venv").exists()
    assert not (deployment / "data" / "pallas_source_update").exists()


@pytest.mark.skipif(sys.platform != "win32", reason="native Windows boundary")
def test_windows_legacy_uv_python_command_uses_existing_venv(monkeypatch):
    from pallas.console.cli.process_util import uv_run_python_cmd

    monkeypatch.delenv("PALLAS_SOURCE_SUPERVISOR", raising=False)
    root = Path(__file__).resolve().parents[2]
    command = uv_run_python_cmd("-c", "import sys; print(sys.executable)")
    actual = subprocess.check_output(command, cwd=root, text=True, encoding="utf-8").strip()
    assert Path(actual).samefile(sys.executable)
    assert Path(actual).parent.name.casefold() == "scripts"


@pytest.mark.skipif(sys.platform != "win32", reason="native Windows boundary")
@pytest.mark.asyncio
async def test_windows_managed_source_refuses_without_side_effects(legacy_git_fixture):
    from pallas.console.cli import source_supervisor as supervisor

    manage, deployment, _, old, target, _, _ = legacy_git_fixture
    script = Path(supervisor.__file__).resolve()
    completed = subprocess.run(
        [sys._base_executable, str(script), "run"],
        cwd=deployment,
        env={**os.environ, "PYTHONUTF8": "1"},
        capture_output=True,
        encoding="utf-8",
        timeout=20,
        check=False,
    )
    assert completed.returncode == 1
    assert "仅支持 Linux" in completed.stderr
    assert not supervisor.state_dir(deployment).exists()
    assert not supervisor.request_restart(deployment)
    # Even if a deployment copied a Linux journal, Windows must refuse rather
    # than falling through to a destructive source or environment switch.
    state_dir = supervisor.state_dir(deployment)
    state_dir.mkdir(parents=True)
    journal = state_dir / "state.json"
    journal.write_text('{"phase":"prepared","session":"fixture"}', encoding="utf-8")
    before = journal.read_bytes()
    with pytest.raises(manage.BotGitUpdateError, match="未验证受管会话"):
        await manage.apply_bot_git_target(mode="commit", preferred_branch="dev", target_ref=target)
    assert git(deployment, "rev-parse", "HEAD") == old
    assert journal.read_bytes() == before
    assert list(state_dir.iterdir()) == [journal]
    assert not (deployment / ".venv").exists()

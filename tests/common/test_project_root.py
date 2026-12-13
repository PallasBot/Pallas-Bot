from __future__ import annotations

from pathlib import Path

from pallas.core.foundation.paths import is_pallas_bot_root, resolve_project_root


def test_is_pallas_bot_root_for_repo() -> None:
    root = Path(__file__).resolve().parents[2]
    assert is_pallas_bot_root(root)


def test_is_pallas_bot_root_rejects_empty_dir(tmp_path: Path) -> None:
    assert not is_pallas_bot_root(tmp_path)


def test_is_pallas_bot_root_accepts_package_entrypoint_without_root_scripts(tmp_path: Path) -> None:
    module = tmp_path / "pallas" / "core" / "platform" / "hub_process.py"
    module.parent.mkdir(parents=True)
    module.touch()
    sharded_script = tmp_path / "scripts" / "run_sharded_bot.sh"
    sharded_script.parent.mkdir()
    sharded_script.touch()
    (tmp_path / "pyproject.toml").write_text('name = "pallas-bot"\n', encoding="utf-8")

    assert not (tmp_path / "bot_hub.py").exists()
    assert is_pallas_bot_root(tmp_path)


def test_resolve_project_root_from_repo_file() -> None:
    root = resolve_project_root(prefer_cwd=False)
    assert is_pallas_bot_root(root)
    assert (root / "pallas/core/platform/hub_process.py").is_file()


def test_resolve_project_root_prefers_cwd(monkeypatch, tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    sub = repo_root / "data" / "test_project_root_cwd"
    sub.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(sub)
    resolved = resolve_project_root(prefer_cwd=True)
    assert resolved == repo_root

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from pallas.console.cli.main import main

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_author_commands_are_available_from_module_entrypoint(tmp_path: Path) -> None:
    index = tmp_path / "index.json"
    index.write_text('{"version":1,"plugins":[]}', encoding="utf-8")
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT)

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pallas.console.cli",
            "plugin",
            "community",
            "author",
            "validate-index",
            str(index),
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "✓ index.json：0 条插件" in result.stdout


def test_legacy_script_delegates_to_pallas_cli(tmp_path: Path) -> None:
    index = tmp_path / "index.json"
    index.write_text('{"version":1,"plugins":[]}', encoding="utf-8")

    result = subprocess.run(
        [sys.executable, str(REPO_ROOT / "tools" / "community_plugin_author.py"), "validate-index", str(index)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "✓ index.json：0 条插件" in result.stdout


def test_author_help_does_not_run_command_or_write_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as exc_info:
        main(["plugin", "community", "author", "--help"])

    assert exc_info.value.code == 0
    output = capsys.readouterr().out
    assert "metadata" in output
    assert "validate-index" in output
    assert list(tmp_path.iterdir()) == []


def test_installed_cli_path_does_not_import_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    index = tmp_path / "index.json"
    index.write_text('{"version":1,"plugins":[]}', encoding="utf-8")
    monkeypatch.setitem(sys.modules, "tools", None)

    assert main(["plugin", "community", "author", "validate-index", str(index)]) == 0


def test_validate_index_defaults_to_main_repository_index() -> None:
    assert main(["plugin", "community", "author", "validate-index"]) == 0

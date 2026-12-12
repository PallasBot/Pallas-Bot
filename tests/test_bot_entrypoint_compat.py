from __future__ import annotations

import importlib
import os
import runpy
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
ENTRYPOINTS = (
    ("bot_embed_aux.py", "pallas.product.llm.knowledge.embed_aux"),
    ("bot_hub.py", "pallas.core.platform.hub_process"),
    ("bot_work_aux.py", "pallas.core.platform.work_jobs.entrypoint"),
    ("bot_worker.py", "pallas.core.platform.worker_process"),
)


@pytest.mark.parametrize(("filename", "module_name"), ENTRYPOINTS)
def test_legacy_script_runs_packaged_main_with_legacy_argv(
    filename: str, module_name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    entrypoint = ROOT / filename
    source = entrypoint.read_text(encoding="utf-8")
    assert "import_module(" in source

    imported: list[str] = []
    argv0: list[str] = []
    implementation = SimpleNamespace(main=lambda: argv0.append(Path(sys.argv[0]).name))

    def import_implementation(name: str):
        imported.append(name)
        return implementation

    monkeypatch.setattr(importlib, "import_module", import_implementation)
    runpy.run_path(str(entrypoint), run_name="__main__")

    assert imported == [module_name]
    assert argv0 == [filename]


def test_legacy_work_aux_import_is_packaged_module() -> None:
    legacy = importlib.import_module("bot_work_aux")
    implementation = importlib.import_module("pallas.core.platform.work_jobs.entrypoint")

    assert legacy is implementation


def test_worker_registry_path_uses_project_root_not_module_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pallas.core.platform import worker_config

    package_root = tmp_path / "pallas"
    registry = package_root.parent / "data" / "pallas_shard" / "registry.json"
    registry.parent.mkdir(parents=True)
    registry.write_text('{"shards": [{"id": 7, "port": 8797}]}', encoding="utf-8")
    monkeypatch.setattr(worker_config, "PACKAGE_ROOT", package_root)
    monkeypatch.setenv("PALLAS_SHARD_ID", "7")
    monkeypatch.setenv("PORT", "8000")

    worker_config.pin_worker_listen_port()

    assert worker_config.os.environ["PORT"] == "8797"


def test_worker_registry_path_ignores_another_pallas_root_as_cwd(tmp_path: Path) -> None:
    other_root = tmp_path / "other-pallas"
    (other_root / "scripts").mkdir(parents=True)
    (other_root / "bot_hub.py").touch()
    (other_root / "scripts" / "run_sharded_bot.sh").touch()
    (other_root / "pyproject.toml").write_text('name = "pallas-bot"\n', encoding="utf-8")
    registry = other_root / "data" / "pallas_shard" / "registry.json"
    registry.parent.mkdir(parents=True)
    registry.write_text('{"shards": [{"id": 7, "port": 8797}]}', encoding="utf-8")

    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(ROOT), env.get("PYTHONPATH", ""))))
    env["PALLAS_EXPECTED_CODE_ROOT"] = str(tmp_path / "installed-code")
    env["PALLAS_SHARD_ID"] = "7"
    env["PORT"] = "8000"
    script = """
import os
from pathlib import Path

from pallas.core.foundation import paths

paths.PACKAGE_ROOT = Path(os.environ["PALLAS_EXPECTED_CODE_ROOT"]) / "pallas"
from pallas.core.platform.worker_config import pin_worker_listen_port

pin_worker_listen_port()
assert os.environ["PORT"] == "8000", os.environ["PORT"]
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=other_root,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr


def test_worker_process_sets_role_before_loading_repo_settings() -> None:
    source = (ROOT / "pallas/core/platform/worker_process.py").read_text(encoding="utf-8")
    settings_import = source.index(
        "from pallas.core.foundation.config.repo_settings import apply_repo_settings_to_environ"
    )
    role_defaults = (
        source.index('os.environ.setdefault("PALLAS_SHARD_ENABLED"'),
        source.index('os.environ.setdefault("PALLAS_BOT_ROLE"'),
    )

    assert max(role_defaults) < settings_import
    assert settings_import < source.index("apply_repo_settings_to_environ()")

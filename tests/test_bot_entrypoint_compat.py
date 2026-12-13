from __future__ import annotations

import ast
import importlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ENTRYPOINTS = (
    ("bot_embed_aux.py", "pallas.product.llm.knowledge.embed_aux"),
    ("bot_hub.py", "pallas.core.platform.hub_process"),
    ("bot_work_aux.py", "pallas.core.platform.work_jobs.entrypoint"),
    ("bot_worker.py", "pallas.core.platform.worker_process"),
)


def test_unified_root_entrypoint_remains() -> None:
    assert (ROOT / "bot.py").is_file()


@pytest.mark.parametrize(("filename", "module_name"), ENTRYPOINTS)
def test_root_bot_script_removed_and_package_module_is_executable(filename: str, module_name: str) -> None:
    assert not (ROOT / filename).exists()
    module_file = ROOT.joinpath(*module_name.split(".")).with_suffix(".py")
    assert module_file.is_file()
    tree = ast.parse(module_file.read_text(encoding="utf-8"))
    assert any(isinstance(node, ast.FunctionDef) and node.name == "main" for node in tree.body)
    assert any(
        isinstance(node, ast.If)
        and isinstance(node.test, ast.Compare)
        and isinstance(node.test.left, ast.Name)
        and node.test.left.id == "__name__"
        and any(isinstance(value, ast.Constant) and value.value == "__main__" for value in node.test.comparators)
        and any(isinstance(call, ast.Expr) and isinstance(call.value, ast.Call) for call in node.body)
        for node in tree.body
    )


def test_work_aux_import_uses_package_module() -> None:
    implementation = importlib.import_module("pallas.core.platform.work_jobs.entrypoint")

    assert callable(implementation.main)


def test_worker_registry_path_uses_package_root_not_module_file(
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
    module_dir = other_root / "pallas" / "core" / "platform"
    module_dir.mkdir(parents=True)
    (module_dir / "hub_process.py").touch()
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

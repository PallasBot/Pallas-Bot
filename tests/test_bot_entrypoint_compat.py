from __future__ import annotations

import ast
import importlib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ENTRYPOINTS = (
    ("bot_embed_aux.py", "pallas.product.llm.knowledge.embed_aux"),
    ("bot_work_aux.py", "pallas.core.platform.work_jobs.entrypoint"),
)


def test_unified_root_entrypoint_remains() -> None:
    assert (ROOT / "bot.py").is_file()


def test_bot_arena_limit_respects_deployment(monkeypatch) -> None:
    import ctypes
    import sys
    from types import SimpleNamespace

    from pallas.core.runtime.boot import limit_bot_malloc_arenas

    calls = []
    libc = SimpleNamespace(gnu_get_libc_version=object(), mallopt=lambda key, value: calls.append((key, value)) or 1)
    monkeypatch.setattr(ctypes, "CDLL", lambda _: libc)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delenv("MALLOC_ARENA_MAX", raising=False)
    monkeypatch.setenv("GLIBC_TUNABLES", "glibc.malloc.trim_threshold=65536")
    limit_bot_malloc_arenas()
    assert calls == [(-8, 4)]
    monkeypatch.setenv("GLIBC_TUNABLES", "glibc.malloc.trim_threshold=65536:glibc.malloc.arena_max=2")
    limit_bot_malloc_arenas()
    monkeypatch.delenv("GLIBC_TUNABLES")
    monkeypatch.setenv("MALLOC_ARENA_MAX", "0")
    limit_bot_malloc_arenas()
    monkeypatch.delenv("MALLOC_ARENA_MAX")
    del libc.gnu_get_libc_version
    limit_bot_malloc_arenas()
    assert len(calls) == 1


def test_root_bot_entrypoint_uses_runtime_boot() -> None:
    tree = ast.parse((ROOT / "bot.py").read_text(encoding="utf-8"))

    assert any(
        isinstance(node, ast.ImportFrom)
        and node.module == "pallas.core.runtime"
        and any(alias.name == "boot" for alias in node.names)
        for node in tree.body
    )
    assert any(
        isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Name)
        and node.value.func.id == "boot"
        for node in tree.body
    )


def test_runtime_boot_refuses_legacy_shards_before_nonebot_initialization(monkeypatch) -> None:
    runtime_boot = importlib.import_module("pallas.core.runtime.boot")
    monkeypatch.setattr(runtime_boot, "guard_legacy_shard_processes", lambda: True, raising=False)

    def unexpected_init() -> None:
        raise AssertionError("NoneBot must not initialize when a legacy shard process is detected")

    monkeypatch.setattr(runtime_boot.nonebot, "init", unexpected_init)
    with pytest.raises(SystemExit) as exc_info:
        runtime_boot.boot()

    assert exc_info.value.code == 1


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


def test_sharded_process_entrypoints_and_lifecycle_are_removed() -> None:
    paths = (
        ROOT / "pallas/core/platform/hub_process.py",
        ROOT / "pallas/core/platform/worker_process.py",
        ROOT / "pallas/core/platform/worker_config.py",
        ROOT / "pallas/console/cli/shard_lifecycle.py",
        ROOT / "pallas/console/cli/shard_guard.py",
        ROOT / "pallas/console/cli/shard_redis_check.py",
    )

    assert all(not path.exists() for path in paths)

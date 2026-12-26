#!/usr/bin/env python3
"""测试总量预算观察：统计测试文件数与 pytest 收集用例数，超线仅预警。"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TESTS = ROOT / "tests"
PYPROJECT = ROOT / "pyproject.toml"


def load_budget() -> tuple[int, int]:
    data = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    budget = data.get("tool", {}).get("test_budget")
    if not isinstance(budget, dict):
        raise ValueError("pyproject.toml 缺少 [tool.test_budget] 配置")
    warn_files = int(budget["warn_files"])
    warn_collected = int(budget["warn_collected"])
    return warn_files, warn_collected


def count_test_files() -> int:
    return sum(1 for _ in TESTS.rglob("test_*.py"))


def count_collected_tests() -> int:
    env = os.environ.copy()
    env.pop("PYTEST_ADDOPTS", None)
    env.pop("PG_TEST_DSN", None)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            "-p",
            "no:nonebug",
            "-p",
            "no:cacheprovider",
            "tests",
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        print(result.stdout, file=sys.stderr)
        print(result.stderr, file=sys.stderr)
        raise RuntimeError("pytest 收集失败，无法统计测试预算")
    match = re.search(r"(\d+) tests collected", result.stdout)
    if match is None:
        raise RuntimeError(f"无法从 pytest 输出解析收集数量：{result.stdout[-500:]}")
    return int(match.group(1))


def main() -> int:
    warn_files, warn_collected = load_budget()
    files = count_test_files()
    collected = count_collected_tests()
    print(f"测试总量：{files}/{warn_files} 文件，{collected}/{warn_collected} 项（预警线）")
    warnings: list[str] = []
    if files > warn_files:
        warnings.append(f"测试文件数 {files} 超过预警线 {warn_files}")
    if collected > warn_collected:
        warnings.append(f"收集用例数 {collected} 超过预警线 {warn_collected}")
    if warnings:
        prefix = "::warning title=Test budget::" if os.environ.get("GITHUB_ACTIONS") == "true" else "测试预算预警："
        print(prefix + "；".join(warnings) + "。请审查重复覆盖与实际耗时，无需为单次变更调整预算。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

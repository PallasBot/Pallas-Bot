#!/usr/bin/env python3
"""测试总量预算检查：限制测试文件数与 pytest 收集用例数。"""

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
    max_files = int(budget["max_files"])
    max_collected = int(budget["max_collected"])
    return max_files, max_collected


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
    max_files, max_collected = load_budget()
    files = count_test_files()
    collected = count_collected_tests()
    errors: list[str] = []
    if files > max_files:
        errors.append(f"测试文件数 {files} 超过预算 {max_files}")
    if collected > max_collected:
        errors.append(f"收集用例数 {collected} 超过预算 {max_collected}")
    if errors:
        print("测试预算超限：", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        print(
            "请优先删除、合并或参数化旧测试；若确需提高预算，必须在同一 PR 修改 "
            "pyproject.toml 的 [tool.test_budget] 并说明原因。",
            file=sys.stderr,
        )
        return 1
    print(f"✓ 测试预算通过：{files}/{max_files} 文件，{collected}/{max_collected} 项")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

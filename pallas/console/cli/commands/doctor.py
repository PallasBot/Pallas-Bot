from __future__ import annotations

import argparse  # noqa: TC003
import shutil
import sys

from pallas.console.cli.bot_process import bot_lifecycle_available
from pallas.console.cli.runtime_mode import runtime_instance_summary
from pallas.core.foundation.config.repo_settings import repo_config_path
from pallas.core.foundation.paths import PROJECT_ROOT


def register(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("doctor", help="环境与健康检查")
    parser.set_defaults(handler=run)


def run(_args: argparse.Namespace) -> int:
    issues = 0
    if shutil.which("uv") is None:
        print("未找到 uv（PATH）", file=sys.stderr)
        issues += 1
    else:
        print("uv: ok")

    if not (PROJECT_ROOT / "pyproject.toml").is_file():
        print(f"缺少 {PROJECT_ROOT / 'pyproject.toml'}", file=sys.stderr)
        issues += 1
    else:
        print(f"pyproject.toml: ok ({PROJECT_ROOT})")

    config_path = repo_config_path()
    if not config_path.is_file():
        print(
            f"未找到 {config_path}（可复制 config/pallas.example.toml）",
            file=sys.stderr,
        )
        issues += 1
    else:
        print(f"config: ok ({config_path})")

    if bot_lifecycle_available():
        print("lifecycle unified: ok (Python)")
    else:
        print("lifecycle unified: 不可用", file=sys.stderr)
        issues += 1

    summary = runtime_instance_summary()
    if summary["running_instances"]:
        print("bot runtime: 运行中 (unified)")
    else:
        print("bot runtime: 未运行")

    return 1 if issues else 0

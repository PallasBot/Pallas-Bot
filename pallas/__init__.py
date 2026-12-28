"""Pallas Bot 内核包（pallas-core）。"""

import os
import re
import subprocess
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path


def runtime_overlay_version() -> str:
    from pallas.core.foundation.bot_version import get_runtime_overlay_version

    if not (Path(__file__).resolve().parents[1] / "pyproject.toml").is_file():
        return ""
    try:
        overlay = get_runtime_overlay_version().removeprefix("v")
    except UnicodeDecodeError:
        return ""
    return overlay if re.fullmatch(r"\d+\.\d+\.\d+", overlay) else ""


def package_version() -> str:
    root = Path(__file__).resolve().parents[1]
    if (root / "pyproject.toml").is_file():
        if overlay := runtime_overlay_version():
            return overlay
        image = os.getenv("PALLAS_BOT_VERSION", "").removeprefix("v")
        if re.fullmatch(r"\d+\.\d+\.\d+", image):
            return image
        # 切换源码标签不一定重装 editable 包，优先读取当前检出的版本。
        if (root / ".git").exists():
            try:
                tag = subprocess.check_output(
                    ["git", "describe", "--tags", "--exact-match", "--match", "v[0-9]*"],
                    cwd=root,
                    text=True,
                    stderr=subprocess.DEVNULL,
                    timeout=3,
                ).strip()
                if re.fullmatch(r"v\d+\.\d+\.\d+", tag):
                    return tag[1:]
            except (OSError, subprocess.SubprocessError):
                pass
    for name in ("pallas-bot", "pallas-core"):
        try:
            return version(name)
        except PackageNotFoundError:
            continue
    return "0.0.0.dev0"


__version__ = package_version()

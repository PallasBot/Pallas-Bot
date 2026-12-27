"""更新写入前的磁盘、制品和运行环境检查。"""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet


def require_space(path: Path, size: int = 0) -> None:
    while not path.exists():
        path = path.parent
    free = shutil.disk_usage(path).free
    required = size + 64 * 1024**2
    if free < required:
        raise ValueError(f"磁盘空间不足：{path} 需要 {required // 1024**2} MiB，可用 {free // 1024**2} MiB")


def verify_digest(path: Path, digest: str) -> None:
    if not digest:
        return
    with path.open("rb") as stream:
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
    if digest.lower() != f"sha256:{actual}":
        raise ValueError("发布文件 SHA-256 与发布记录不一致")


def check_requirements(text: str, installed: dict[str, str] | None = None) -> None:
    project = tomllib.loads(text)["project"]
    if not SpecifierSet(project.get("requires-python", "")).contains(".".join(map(str, sys.version_info[:3]))):
        raise ValueError("当前 Python 版本不满足目标版本要求")
    missing = []
    for entry in project.get("dependencies", []):
        req = Requirement(entry)
        if req.marker and not req.marker.evaluate():
            continue
        try:
            version = installed[req.name] if installed is not None else importlib.metadata.version(req.name)
            if req.specifier.contains(version, prereleases=True):
                continue
        except (KeyError, importlib.metadata.PackageNotFoundError):
            pass
        missing.append(entry)
    if missing:
        raise ValueError("目标依赖未满足：" + "、".join(missing) + "。请先在独立环境同步目标依赖后再更新")


def check_runtime(root: Path) -> None:
    if not (root / "pyproject.toml").is_file():
        return
    probe = """
import sys, json, tomllib, importlib.metadata
from pathlib import Path
deps = Path('.pallas-deps')
if deps.is_dir():
    sys.path.insert(1, str(deps.resolve()))
from packaging.requirements import Requirement
compile(Path('bot.py').read_bytes(), 'bot.py', 'exec')
import nonebot, fastapi, pallas.core.runtime, pallas.console.cli.bot_process
project = tomllib.loads(Path('pyproject.toml').read_text(encoding='utf-8'))['project']
versions = {}
for entry in project.get('dependencies', []):
    name = Requirement(entry).name
    try:
        versions[name] = importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        pass
print(json.dumps(versions))
"""
    try:
        result = subprocess.run(
            [sys.executable, "-B", "-c", probe], cwd=root, capture_output=True, timeout=60, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError("无法在当前 Python 环境验证启动条件") from exc
    if result.returncode:
        detail = result.stderr.decode(errors="replace").strip().splitlines()
        raise ValueError("启动检查失败：" + (detail[-1][:400] if detail else "导入失败"))
    check_requirements(
        (root / "pyproject.toml").read_text(encoding="utf-8"), json.loads(result.stdout.splitlines()[-1])
    )


def check_git_target(root: Path, target: str) -> bool:
    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", *args], cwd=root, stderr=subprocess.PIPE, timeout=60, text=True, errors="replace"
        )

    require_space(Path(tempfile.gettempdir()))
    tree = git("ls-tree", "-rl", target)
    sizes = [row.partition("\t")[0].split()[-1] for row in tree.splitlines()]
    require_space(root, sum(int(size) for size in sizes if size.isdigit()))
    changed = bool(git("diff", "--name-only", "HEAD", target, "--", "pyproject.toml", "uv.lock"))
    if git("ls-tree", target, "--", "pyproject.toml"):
        check_requirements(git("show", f"{target}:pyproject.toml"))
    elif (root / "pyproject.toml").exists():
        raise ValueError("目标缺少 pyproject.toml")
    return changed

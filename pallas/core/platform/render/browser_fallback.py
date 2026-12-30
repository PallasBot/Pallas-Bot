"""Playwright 浏览器运行时兜底解析。

当已安装的 ``playwright`` 期望的精确 revision 在存储目录中不存在时（例如
``linux/arm64`` 镜像使用系统 ``chromium`` 包，或 Docker 容器内热更新升级了
``playwright`` 版本但镜像内仍是旧 revision），自动回退到同目录已存在的
Chromium 可执行文件或系统已安装的 Chromium 系浏览器，避免帮助菜单与出图
插件无谓触发在线下载或直接降级。
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping, MutableMapping, Sequence

_BROWSER_NAMES = ("chromium", "chromium-headless-shell")
_REVISION_RE = re.compile(r"-(\d+)$")
_EXPLICIT_PLAYWRIGHT_KEYS = (
    "RENDER_PLAYWRIGHT__EXECUTABLE_PATH",
    "RENDER_PLAYWRIGHT__CHANNEL",
    "RENDER_PLAYWRIGHT__CONNECT_CDP__ENDPOINT",
    "RENDER_PLAYWRIGHT__CONNECT_WS__ENDPOINT",
)
_DOCKER_PLAYWRIGHT_DIR = Path("/opt/pallas-playwright")


def playwright_browsers_json_path() -> Path | None:
    """定位已安装 playwright 包内的 ``browsers.json`` 路径。"""
    spec = importlib.util.find_spec("playwright")
    if spec is None or not spec.origin:
        return None
    candidate = Path(spec.origin).resolve().parent / "driver" / "package" / "browsers.json"
    return candidate if candidate.is_file() else None


def expected_playwright_chromium_dirs(browsers_json: Path | None = None) -> tuple[tuple[str, ...], ...]:
    """返回当前 playwright 包对 Chromium 期望的目录名分组。"""
    path = browsers_json or playwright_browsers_json_path()
    if path is None or not path.is_file():
        return ()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ()
    browsers = data.get("browsers") if isinstance(data, dict) else None
    if not isinstance(browsers, list):
        return ()
    groups: list[tuple[str, ...]] = []
    for item in browsers:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        revision = item.get("revision")
        if name not in _BROWSER_NAMES or not isinstance(revision, str):
            continue
        revisions = [revision]
        overrides = item.get("revisionOverrides")
        if isinstance(overrides, dict):
            revisions.extend(v for v in overrides.values() if isinstance(v, str))
        prefix = name.replace("-", "_")
        groups.append(tuple(dict.fromkeys(f"{prefix}-{rev}" for rev in revisions)))
    return tuple(groups)


def has_matching_playwright_chromium(
    search_dirs: Sequence[Path],
    *,
    platform: str = sys.platform,
    expected_groups: Sequence[Sequence[str]] | None = None,
) -> bool:
    """检查任一存储目录是否已包含与当前 playwright 精确匹配且可执行文件完好的 Chromium。"""
    groups = expected_playwright_chromium_dirs() if expected_groups is None else expected_groups
    if not groups:
        return False
    for base in search_dirs:
        if not base.is_dir():
            continue
        if all(
            any(
                (base / dirname).is_dir()
                and any(
                    candidate.is_file()
                    for candidate in playwright_executable_candidates(base / dirname, platform=platform)
                )
                for dirname in group
            )
            for group in groups
        ):
            return True
    return False


def effective_playwright_storage_dir(env: Mapping[str, str]) -> Path | None:
    """返回 htmlrender 实际使用的 Playwright 存储目录。"""
    raw = (env.get("RENDER_STORAGE_PATH") or env.get("PLAYWRIGHT_BROWSERS_PATH") or "").strip()
    return Path(raw).expanduser() if raw else None


def playwright_engine(env: Mapping[str, str]) -> str:
    """读取扁平或 JSON 形式的 Playwright engine 配置。"""
    value = (env.get("RENDER_PLAYWRIGHT__ENGINE") or "").strip().lower()
    if value:
        return value
    raw = (env.get("RENDER_PLAYWRIGHT") or "").strip()
    if raw:
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict):
            return str(payload.get("engine") or "").strip().lower()
    return "chromium"


def playwright_executable_candidates(browser_dir: Path, *, platform: str = sys.platform) -> tuple[Path, ...]:
    """列出单个 Playwright Chromium 目录内的可执行文件候选路径。"""
    if platform == "win32":
        return (
            browser_dir / "chrome-win" / "chrome.exe",
            browser_dir / "chrome-win64" / "chrome.exe",
            browser_dir / "chrome-headless-shell-win64" / "chrome-headless-shell.exe",
            browser_dir / "chrome-headless-shell-win32" / "chrome-headless-shell.exe",
            browser_dir / "chrome-headless-shell" / "headless_shell.exe",
        )
    if platform == "darwin":
        return (
            browser_dir
            / "chrome-mac-arm64"
            / "Google Chrome for Testing.app"
            / "Contents"
            / "MacOS"
            / "Google Chrome for Testing",
            browser_dir
            / "chrome-mac-x64"
            / "Google Chrome for Testing.app"
            / "Contents"
            / "MacOS"
            / "Google Chrome for Testing",
            browser_dir / "chrome-mac" / "Chromium.app" / "Contents" / "MacOS" / "Chromium",
            browser_dir / "chrome-headless-shell-mac-arm64" / "chrome-headless-shell",
            browser_dir / "chrome-headless-shell-mac-x64" / "chrome-headless-shell",
        )
    return (
        browser_dir / "chrome-linux" / "chrome",
        browser_dir / "chrome-linux64" / "chrome",
        browser_dir / "chrome-headless-shell-linux64" / "chrome-headless-shell",
        browser_dir / "chrome-linux" / "headless_shell",
    )


def browser_dir_sort_key(path: Path) -> tuple[int, int, str]:
    name = path.name.lower()
    is_full = 1 if name.startswith("chromium-") else 0
    match = _REVISION_RE.search(name)
    revision = int(match.group(1)) if match else 0
    return (is_full, revision, name)


def find_any_playwright_chromium_executable(
    search_dirs: Sequence[Path],
    *,
    platform: str = sys.platform,
) -> Path | None:
    """在缓存目录中查找任意已安装的 Chromium 可执行文件（忽略 revision 限制）。"""
    for base in search_dirs:
        if not base.is_dir():
            continue
        try:
            entries = [
                entry
                for entry in base.iterdir()
                if entry.is_dir() and entry.name.lower().startswith(("chromium-", "chromium_headless_shell-"))
            ]
        except OSError:
            continue
        for entry in sorted(entries, key=browser_dir_sort_key, reverse=True):
            for candidate in playwright_executable_candidates(entry, platform=platform):
                if candidate.is_file():
                    return candidate
    return None


def find_system_chromium_executable(
    *,
    platform: str = sys.platform,
    env: Mapping[str, str] | None = None,
) -> Path | None:
    """查找系统已安装的 Chromium / Edge / Chrome 可执行文件。"""
    source_env = os.environ if env is None else env
    if platform == "win32":
        pf86 = source_env.get("ProgramFiles(x86)") or r"C:\Program Files (x86)"
        pf = source_env.get("ProgramFiles") or source_env.get("PROGRAMFILES") or r"C:\Program Files"
        local = source_env.get("LOCALAPPDATA") or ""
        candidates = [
            Path(pf86) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
            Path(pf) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
            Path(pf) / "Google" / "Chrome" / "Application" / "chrome.exe",
            Path(pf86) / "Google" / "Chrome" / "Application" / "chrome.exe",
        ]
        if local:
            candidates.extend([
                Path(local) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                Path(local) / "Google" / "Chrome" / "Application" / "chrome.exe",
            ])
    elif platform == "darwin":
        candidates = [
            Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
            Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
        ]
    else:
        candidates = [
            Path("/usr/bin/chromium"),
            Path("/usr/bin/chromium-browser"),
            Path("/usr/bin/google-chrome"),
            Path("/usr/bin/google-chrome-stable"),
            Path("/usr/bin/microsoft-edge"),
        ]
        for binary in ("chromium", "chromium-browser", "google-chrome", "microsoft-edge"):
            found = shutil.which(binary)
            if found:
                candidates.append(Path(found))

    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def default_playwright_cache_dirs(*, platform: str = sys.platform, env: Mapping[str, str] | None = None) -> list[Path]:
    """返回各平台下 htmlrender localstore 与 Playwright 默认缓存目录。"""
    source_env = os.environ if env is None else env
    home = Path.home()
    if platform == "win32":
        local = Path(source_env.get("LOCALAPPDATA") or (home / "AppData" / "Local"))
        return [
            local / "nonebot2" / "nonebot_plugin_htmlrender",
            local / "ms-playwright",
        ]
    if platform == "darwin":
        return [
            home / "Library" / "Application Support" / "nonebot2" / "nonebot_plugin_htmlrender",
            home / "Library" / "Caches" / "ms-playwright",
        ]
    data_home = Path(source_env.get("XDG_DATA_HOME") or (home / ".local" / "share"))
    return [
        data_home / "nonebot2" / "nonebot_plugin_htmlrender",
        home / ".cache" / "ms-playwright",
    ]


def collect_playwright_search_dirs(
    env: Mapping[str, str],
    *,
    platform: str = sys.platform,
    include_system_defaults: bool = True,
) -> list[Path]:
    """收集环境变量、Docker 默认路径与本地默认缓存中的 Playwright 存储目录。"""
    raw_dirs = [
        (env.get("RENDER_STORAGE_PATH") or "").strip(),
        (env.get("PLAYWRIGHT_BROWSERS_PATH") or "").strip(),
    ]
    dirs: list[Path] = []
    seen: set[str] = set()

    def add(path: Path) -> None:
        key = str(path)
        if key not in seen:
            seen.add(key)
            dirs.append(path)

    for raw in raw_dirs:
        if raw:
            add(Path(raw).expanduser())
    if include_system_defaults:
        if _DOCKER_PLAYWRIGHT_DIR.is_dir():
            add(_DOCKER_PLAYWRIGHT_DIR)
        for default_dir in default_playwright_cache_dirs(platform=platform, env=env):
            if default_dir.is_dir():
                add(default_dir)
    return dirs


def resolve_fallback_chromium_executable(
    env: Mapping[str, str],
    *,
    platform: str = sys.platform,
    expected_groups: Sequence[Sequence[str]] | None = None,
    include_system_defaults: bool = True,
) -> Path | None:
    """当 Playwright 精确 revision 缺失时，解析可复用的本地浏览器可执行路径。"""
    if (env.get("RENDER_BACKEND") or "").strip().lower() != "playwright":
        return None
    if playwright_engine(env) != "chromium":
        return None
    if any((env.get(key) or "").strip() for key in _EXPLICIT_PLAYWRIGHT_KEYS):
        return None

    search_dirs = collect_playwright_search_dirs(
        env,
        platform=platform,
        include_system_defaults=include_system_defaults,
    )
    storage_dir = effective_playwright_storage_dir(env)
    if storage_dir is not None and has_matching_playwright_chromium(
        [storage_dir], platform=platform, expected_groups=expected_groups
    ):
        return None

    cached = find_any_playwright_chromium_executable(search_dirs, platform=platform)
    if cached is not None:
        return cached
    return find_system_chromium_executable(platform=platform, env=env)


def apply_playwright_browser_fallback_to_environ(
    env: MutableMapping[str, str] | None = None,
    *,
    platform: str = sys.platform,
) -> Path | None:
    """在未显式配置且精确 revision 缺失时，向环境注入可复用的本地浏览器路径。"""
    target_env = os.environ if env is None else env
    executable = resolve_fallback_chromium_executable(target_env, platform=platform)
    if executable is None:
        return None

    if env is None:
        from pallas.core.foundation.config.repo_settings import original_repo_env_value

        original_repo_env_value("RENDER_PLAYWRIGHT__EXECUTABLE_PATH")
        original_repo_env_value("RENDER_PLAYWRIGHT__SKIP_BROWSER_INSTALL")

    target_env["RENDER_PLAYWRIGHT__EXECUTABLE_PATH"] = str(executable)
    if not (target_env.get("RENDER_PLAYWRIGHT__SKIP_BROWSER_INSTALL") or "").strip():
        target_env["RENDER_PLAYWRIGHT__SKIP_BROWSER_INSTALL"] = "true"
    return executable

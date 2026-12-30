"""Playwright 浏览器运行时兜底解析测试。"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from pallas.core.platform.render import browser_fallback as bf

if TYPE_CHECKING:
    from pathlib import Path


def _touch(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")
    return path


def test_expected_playwright_chromium_dirs_parses_browsers_json(tmp_path: Path) -> None:
    browsers_json = tmp_path / "browsers.json"
    browsers_json.write_text(
        json.dumps({
            "browsers": [
                {"name": "chromium", "revision": "1259", "revisionOverrides": {"debian": "1260"}},
                {"name": "chromium-headless-shell", "revision": "1259"},
                {"name": "firefox", "revision": "1500"},
            ]
        }),
        encoding="utf-8",
    )
    groups = bf.expected_playwright_chromium_dirs(browsers_json)
    assert groups == (("chromium-1259", "chromium-1260"), ("chromium_headless_shell-1259",))


def test_resolve_fallback_skips_when_exact_revision_matches(tmp_path: Path) -> None:
    storage = tmp_path / "pw"
    _touch(storage / "chromium-1259" / "chrome-linux" / "chrome")
    _touch(storage / "chromium_headless_shell-1259" / "chrome-headless-shell-linux64" / "chrome-headless-shell")

    env = {"RENDER_BACKEND": "playwright", "RENDER_STORAGE_PATH": str(storage)}
    result = bf.resolve_fallback_chromium_executable(
        env,
        platform="linux",
        expected_groups=(("chromium-1259",), ("chromium_headless_shell-1259",)),
        include_system_defaults=False,
    )
    assert result is None


def test_resolve_fallback_does_not_trust_empty_matching_revision_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "pw"
    (storage / "chromium-1259").mkdir(parents=True)
    (storage / "chromium_headless_shell-1259").mkdir(parents=True)
    fake_sys = _touch(tmp_path / "usr" / "bin" / "chromium")
    monkeypatch.setattr(bf, "find_system_chromium_executable", lambda **_kw: fake_sys)

    env = {"RENDER_BACKEND": "playwright", "RENDER_STORAGE_PATH": str(storage)}
    result = bf.resolve_fallback_chromium_executable(
        env,
        platform="linux",
        expected_groups=(("chromium-1259",), ("chromium_headless_shell-1259",)),
        include_system_defaults=False,
    )
    assert result == fake_sys


def test_resolve_fallback_reuses_older_cached_revision_when_playwright_upgraded(tmp_path: Path) -> None:
    storage = tmp_path / "pw"
    older_chrome = _touch(storage / "chromium-1200" / "chrome-linux" / "chrome")
    _touch(storage / "chromium_headless_shell-1250" / "chrome-headless-shell-linux64" / "chrome-headless-shell")

    env = {"RENDER_BACKEND": "playwright", "RENDER_STORAGE_PATH": str(storage)}
    result = bf.resolve_fallback_chromium_executable(
        env,
        platform="linux",
        expected_groups=(("chromium-1259",), ("chromium_headless_shell-1259",)),
        include_system_defaults=False,
    )
    assert result == older_chrome


def test_resolve_fallback_does_not_treat_other_cache_as_effective_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = tmp_path / "render"
    cache = tmp_path / "cache"
    _touch(cache / "chromium-1259" / "chrome-linux" / "chrome")
    _touch(cache / "chromium_headless_shell-1259" / "chrome-headless-shell-linux64" / "chrome-headless-shell")
    fake_sys = _touch(tmp_path / "usr" / "bin" / "chromium")
    monkeypatch.setattr(bf, "find_system_chromium_executable", lambda **_kw: fake_sys)
    env = {
        "RENDER_BACKEND": "playwright",
        "RENDER_STORAGE_PATH": str(storage),
        "PLAYWRIGHT_BROWSERS_PATH": str(cache),
    }
    result = bf.resolve_fallback_chromium_executable(
        env,
        platform="linux",
        expected_groups=(("chromium-1259",), ("chromium_headless_shell-1259",)),
        include_system_defaults=False,
    )
    assert result == cache / "chromium-1259" / "chrome-linux" / "chrome"


def test_resolve_fallback_uses_system_chromium_when_cache_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_sys = _touch(tmp_path / "usr" / "bin" / "chromium")
    monkeypatch.setattr(bf, "find_system_chromium_executable", lambda **_kw: fake_sys)

    env = {"RENDER_BACKEND": "playwright", "RENDER_STORAGE_PATH": str(tmp_path / "empty")}
    result = bf.resolve_fallback_chromium_executable(
        env,
        platform="linux",
        expected_groups=(("chromium-1259",),),
        include_system_defaults=False,
    )
    assert result == fake_sys


@pytest.mark.parametrize(
    "extra",
    [
        {"RENDER_BACKEND": "skia"},
        {"RENDER_PLAYWRIGHT__EXECUTABLE_PATH": "/custom/chrome"},
        {"RENDER_PLAYWRIGHT__CHANNEL": "chrome"},
        {"RENDER_PLAYWRIGHT__CONNECT_CDP__ENDPOINT": "http://127.0.0.1:9222"},
        {"RENDER_PLAYWRIGHT__CONNECT_WS__ENDPOINT": "ws://127.0.0.1:3000"},
        {"RENDER_PLAYWRIGHT__ENGINE": "firefox"},
        {"RENDER_PLAYWRIGHT": '{"engine":"webkit"}'},
    ],
)
def test_resolve_fallback_respects_explicit_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: dict[str, str]
) -> None:
    fake_sys = _touch(tmp_path / "chromium")
    monkeypatch.setattr(bf, "find_system_chromium_executable", lambda **_kw: fake_sys)

    env = {"RENDER_BACKEND": "playwright", **extra}
    assert (
        bf.resolve_fallback_chromium_executable(
            env,
            platform="linux",
            expected_groups=(("chromium-1259",),),
            include_system_defaults=False,
        )
        is None
    )


def test_apply_fallback_sets_executable_path_and_skip_install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_chrome = _touch(tmp_path / "chromium")
    monkeypatch.setattr(bf, "resolve_fallback_chromium_executable", lambda *_a, **_kw: fake_chrome)

    env = {"RENDER_BACKEND": "playwright"}
    applied = bf.apply_playwright_browser_fallback_to_environ(env)
    assert applied == fake_chrome
    assert env["RENDER_PLAYWRIGHT__EXECUTABLE_PATH"] == str(fake_chrome)
    assert env["RENDER_PLAYWRIGHT__SKIP_BROWSER_INSTALL"] == "true"

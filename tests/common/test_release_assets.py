import json
import subprocess
import sys
from pathlib import Path
from zipfile import ZipFile

import pytest

from tools.refresh_release_notes import replace_announcement
from tools.repack_webui import repack


def test_webui_release_repack(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    manifest = tmp_path / "pallas-webui/release-manifest.json"
    manifest.parent.mkdir()
    manifest.write_bytes(b'{"schema_version":1}')
    with ZipFile("upstream.zip", "w") as source:
        source.writestr("index.html", b"webui")
        source.writestr("console-version.json", json.dumps({"version": "v1.0.0", "commit": "a" * 40}))
        source.write(manifest, manifest.name)
    with pytest.raises(ValueError, match="commit mismatch"):
        repack("v1.0.0", "b" * 40)
    repack("v1.0.0", "a" * 40)
    with ZipFile("dist.zip") as bundle:
        assert bundle.read("public-react/index.html") == b"webui"
    with ZipFile("upstream.zip", "a") as source:
        source.writestr("../escape", b"invalid")
    with pytest.raises(ValueError, match="archive path"):
        repack("v1.0.0", "a" * 40)


def test_refresh_preserves_release_metadata():
    log = "## [Unreleased]\n### 更新公告\nnext\n## [1.0.0]\n### 更新公告\nnew\n### Fixed\nfix"
    footer = "完整变更与修复细节见[本版 CHANGELOG](/blob/v1.0.0/CHANGELOG.md)"
    body = f"> [!IMPORTANT]\n> v4\n\n## 更新内容\n\nold\n\n{footer}"
    assert replace_announcement(body, log, "v1.0.0") == body.replace("old", "new")
    with pytest.raises(ValueError, match="停止自动覆盖"):
        replace_announcement("custom body", log, "v1.0.0")


def test_webui_update_cli_runs_without_initializing_nonebot(tmp_path):
    script = """
import runpy
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

from pallas.console.webui import update_manager

with (
    patch.object(update_manager, "get_bot_current_commit", return_value="a" * 40),
    patch.object(update_manager, "pb_webui_data_dir", return_value=Path(sys.argv[1])),
    patch.object(update_manager, "_fetch_webui_release_list", new_callable=AsyncMock, return_value=[]) as releases,
):
    sys.argv = ["pallas", "update", "webui", "--channel", "dev"]
    try:
        runpy.run_module("pallas.console.cli", run_name="__main__")
    except SystemExit as error:
        assert error.code == 1
    else:
        raise AssertionError("empty release catalogue must fail gracefully")
    releases.assert_awaited_once()
    assert "packages.pb_webui" not in sys.modules
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "没有找到与当前 Bot 兼容的 WebUI 开发版" in result.stderr


@pytest.fixture
def webui_release_feed(webui_modules, tmp_path, monkeypatch):
    from packages.pb_webui import manager

    repo = "PallasBot/Pallas-Bot-WebUI"
    current_bot = "1" * 40
    future_bot = "2" * 40
    stable = "v1.0.0"
    dev = "dev-" + "a" * 40
    newer = "dev-" + "b" * 40
    incomplete = "dev-" + "c" * 40

    def release(tag, published_at, *, prerelease=True, draft=False, archive=True):
        link = f"https://github.com/{repo}/releases/download/{tag}"
        names = ["release-manifest.json", "dist.zip"] if archive else ["release-manifest.json"]
        return {
            "tag": tag,
            "prerelease": prerelease,
            "draft": draft,
            "published_at": published_at,
            "body": f"发行说明：{tag}",
            "assets": [{"name": name, "url": f"{link}/{name}"} for name in names],
        }

    async def releases(value, *, token=""):
        assert value == repo
        return [
            release(incomplete, "2026-12-21T04:00:00Z", archive=False),
            release("dev-latest", "2026-12-21T04:00:00Z"),
            release("dev-" + "d" * 40, "2026-12-21T04:00:00Z", draft=True),
            release("dev-" + "e" * 40, "2026-12-21T04:00:00Z", prerelease=False),
            release(dev, "2026-12-21T02:00:00Z"),
            release(stable, "2026-12-20T02:00:00Z", prerelease=False),
            release(newer, "2026-12-21T03:00:00Z"),
        ]

    async def manifest(url, *, token=""):
        return {
            "schema_version": 1,
            "requires": {
                "bot": {
                    "min_commit": future_bot if newer in url else current_bot,
                }
            },
        }

    async def compare(required, actual, *, token=""):
        return required == actual

    def archive(url, path, **_):
        tag = url.split("/")[-2]
        with ZipFile(path, "w") as bundle:
            bundle.writestr("index.html", f"{tag}\n")
            bundle.writestr(
                "release-manifest.json",
                json.dumps({
                    "schema_version": 1,
                    "requires": {"bot": {"min_commit": current_bot}},
                }),
            )

    monkeypatch.setattr(manager, "_fetch_webui_release_list", releases)
    monkeypatch.setattr(manager, "_fetch_webui_release_manifest", manifest)
    monkeypatch.setattr(manager, "is_bot_commit_compatible", compare)
    monkeypatch.setattr(manager, "get_bot_current_commit", lambda: current_bot)
    monkeypatch.setattr(manager, "pb_webui_data_dir", lambda: tmp_path)
    monkeypatch.setattr(manager, "_sync_download_webui_zip", archive)
    return repo, stable, dev, newer


def test_webui_cli_installs_latest_compatible_dev_then_returns_to_stable(webui_release_feed, monkeypatch):
    from packages.pb_webui import manager
    from pallas.console.cli import update_ops
    from pallas.console.cli.main import main

    repo, stable, dev, _ = webui_release_feed
    monkeypatch.setattr(
        update_ops,
        "webui_update_settings_from_repo",
        lambda: {
            "tag": stable,
            "repo": repo,
            "asset": "dist.zip",
            "github_token": "",
        },
    )
    assert main(["update", "webui", "--channel", "dev"]) == 0
    assert manager.get_installed_webui_version()["tag"] == dev
    assert (manager.webui_public_path() / "index.html").read_text().strip() == dev
    assert not manager.webui_has_release_update(latest_tag=stable, current_tag=dev)

    assert main(["update", "webui"]) == 0
    assert manager.get_installed_webui_version()["tag"] == stable
    assert (manager.webui_public_path() / "index.html").read_text().strip() == stable


@pytest.mark.asyncio
async def test_webui_api_lists_and_installs_only_the_requested_channel(webui_release_feed, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import httpx
    from fastapi import APIRouter, FastAPI

    from packages.pb_webui import extended_common, manager, update_api, webui_auto_update
    from pallas.console.cli import update_ops
    from pallas.console.webui import update_apply_progress
    from pallas.core.shared.utils import github_release

    _, stable, dev, newer = webui_release_feed
    monkeypatch.setattr(extended_common, "current_http_request", lambda: SimpleNamespace(cookies={}, client=None))
    monkeypatch.setattr(extended_common, "is_console_auth_configured", lambda: True)
    monkeypatch.setattr(
        extended_common,
        "extract_session_from_request",
        lambda **kwargs: kwargs["header_token"] == "test-ui-token",
    )
    monkeypatch.setattr(update_api, "has_active_update_apply_job", lambda **_: False)
    completed = asyncio.Queue()
    install = update_ops.apply_webui_dist_update
    run_job = update_apply_progress.run_update_apply_job

    async def install_without_reloading(**kwargs):
        return await install(**{**kwargs, "refresh_runtime_meta": False})

    async def run_test_job(job, runner):
        await run_job(job, runner)
        await completed.put(job)

    async def no_release_notes(*args, **kwargs):
        pytest.fail("WebUI 检查不应再次请求发行列表")

    release_feed = AsyncMock(wraps=manager._fetch_webui_release_list)
    monkeypatch.setattr(manager, "_fetch_webui_release_list", release_feed)

    monkeypatch.setattr(github_release, "fetch_release_notes_range", no_release_notes)
    monkeypatch.setattr(webui_auto_update, "_patch_target", lambda *args, **kwargs: None)
    monkeypatch.setattr(update_ops, "apply_webui_dist_update", install_without_reloading)
    monkeypatch.setattr(update_apply_progress, "run_update_apply_job", run_test_job)
    app = FastAPI()
    router = APIRouter()
    config = SimpleNamespace(pallas_webui_dist_zip_tag=stable, pallas_webui_auto_update_enabled=True)
    update_api.register_update_router(router, x="/pallas/api", plugin_config=config)
    app.include_router(router)
    headers = {"X-Pallas-Token": "test-ui-token"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        status = (await client.get("/pallas/api/update/check")).json()["data"]
        assert status["latest_tag"] == stable
        assert f"发行说明：{stable}" in status["release_notes"]
        assert "release_history" not in status
        release_feed.assert_awaited_once()

        url = "/pallas/api/update/webui/versions"
        default = (await client.get(url)).json()["data"]
        assert default["channel"] == "stable"
        assert [item["tag"] for item in default["versions"]] == [stable]
        result = (await client.get(url, params={"channel": "dev"})).json()["data"]
        assert result["channel"] == "dev"
        assert [(item["tag"], item["compatible"]) for item in result["versions"]] == [(newer, False), (dev, True)]

        url = "/pallas/api/update/apply"
        assert (await client.post(url, params={"channel": "dev", "tag": dev})).status_code == 401
        assert (await client.post(url, headers=headers, params={"channel": "dev", "tag": newer})).status_code == 200
        rejected = await asyncio.wait_for(completed.get(), 3)
        assert rejected.phase == "failed"
        assert not manager.get_installed_webui_version().get("tag")

        assert (await client.post(url, headers=headers, params={"channel": "dev", "tag": dev})).status_code == 200
        applied = await asyncio.wait_for(completed.get(), 3)
        assert applied.phase == "done"
        assert applied.result["tag"] == dev
        assert (await webui_auto_update._run_webui_target(config=config))["result"] == "up_to_date"
        assert manager.get_installed_webui_version()["tag"] == dev

from unittest.mock import AsyncMock

import pytest

from pallas.console.webui import ai_install_progress
from pallas.console.webui import media_capability_prepare as prep
from pallas.console.webui.media_readiness import check


@pytest.fixture
def preparation(monkeypatch, tmp_path):
    monkeypatch.setattr(ai_install_progress, "_install_snapshot_path", lambda: tmp_path / "install.json")
    monkeypatch.setattr(prep, "_managed_root_matches", lambda _root: True)
    monkeypatch.setattr(prep, "webui_extension_install_enabled", lambda: True)
    monkeypatch.setattr(prep, "get_active_plugin_store_job", lambda: None)
    monkeypatch.setattr(prep, "pip_package_installed", lambda _package: False)
    downloader_status = AsyncMock(
        return_value={
            "ok": True,
            "download_allowed": True,
            "assets": {
                "sing_pallas": {"ready": True},
                "sing_pretrain": {"ready": False},
                "tts": {"ready": False},
            },
        }
    )
    install = AsyncMock(return_value={"pip_installed": True, "needs_restart": True})
    monkeypatch.setattr(prep, "fetch_media_assets_status", downloader_status)
    monkeypatch.setattr(prep, "install_official_extension_with_options", install)
    monkeypatch.setattr(
        prep,
        "plugin_snapshot",
        lambda: (
            {
                "sing": check("extension", "插件", "missing", "已安装但尚未加载"),
                "tts": check("extension", "插件", "missing", "已安装但尚未加载"),
            },
            "secret",
        ),
    )
    job = ai_install_progress.create_ai_install_job("bootstrap")
    job.result = {"ai_root": "/fixture"}
    yield job, install, downloader_status
    ai_install_progress._JOBS.pop(job.job_id, None)


@pytest.mark.asyncio
async def test_selected_models_and_extension_only(preparation):
    job, install, _ = preparation
    await prep.prepare_media_capabilities(job, ["sing", "request", "sing"])
    install.assert_awaited_once_with("pallas-plugin-ai-media", restart=False)
    result = job.result["capability_preparation"]
    assert result["selected"] == ["sing", "request"]
    assert result["required_assets"] == ["sing_pallas", "sing_pretrain"]
    assert result["missing_assets"] == ["sing_pretrain"]
    assert not result["unknown_assets"]
    assert result["restart_required"]
    assert result["extension_state"] == "restart_required"
    assert not result["download_started"]
    assert not result["capability_verified"]
    assert "secret" not in str(job.as_dict())


@pytest.mark.asyncio
async def test_unknown_models_and_install_failure(preparation):
    job, install, status = preparation
    status.return_value = {"ok": False, "assets": {"tts": {"ready": True}}}
    install.side_effect = RuntimeError("secret")
    await prep.prepare_media_capabilities(job, ["tts"])
    assert job.phase == "failed"
    result = job.result["capability_preparation"]
    assert result["unknown_assets"] == ["tts"]
    assert result["missing_assets"] == []
    assert result["extension_state"] == "install_failed"
    assert "secret" not in str(job.as_dict())


@pytest.mark.asyncio
async def test_remote_and_concurrent_plugin_mutation_rejected(preparation, monkeypatch):
    job, install, status = preparation
    monkeypatch.setattr(prep, "_managed_root_matches", lambda _: False)
    await prep.prepare_media_capabilities(job, ["play"])
    assert job.phase == "failed"
    install.assert_not_awaited()
    status.assert_not_awaited()
    monkeypatch.setattr(prep, "_managed_root_matches", lambda _: True)
    monkeypatch.setattr(prep, "get_active_plugin_store_job", lambda: object())
    await prep.prepare_media_capabilities(job, ["request"])
    assert job.result["capability_preparation"]["required_assets"] == []
    assert job.result["capability_preparation"]["extension_state"] == "install_blocked"
    install.assert_not_awaited()


@pytest.mark.asyncio
async def test_existing_extension_not_reinstalled(preparation, monkeypatch):
    job, install, _ = preparation
    monkeypatch.setattr(prep, "pip_package_installed", lambda _: True)
    monkeypatch.setattr(
        prep,
        "plugin_snapshot",
        lambda: (
            {
                "sing": check("extension", "插件", "missing", "尚未启用唱歌", "enable_sing"),
            },
            None,
        ),
    )
    await prep.prepare_media_capabilities(job, ["play"])
    install.assert_not_awaited()
    assert job.result["capability_preparation"]["extension_state"] == "pending_enable"


@pytest.mark.asyncio
async def test_async_phase_only_after_success(preparation):
    job, install, _ = preparation
    await ai_install_progress.run_ai_install_job(
        job,
        lambda j: j.push("failed", error="bootstrap failed"),
        after_runner=lambda j: prep.prepare_media_capabilities(j, ["tts"]),
    )
    install.assert_not_awaited()
    assert job.phase == "failed"

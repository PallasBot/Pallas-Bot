from unittest.mock import AsyncMock, Mock

import pytest

from pallas.product.llm.config import LlmConfig


@pytest.mark.asyncio
async def test_install_once_then_start(monkeypatch):
    from pallas.console.webui import embedding_setup as setup

    cfg = LlmConfig(llm_embedding_provider="local")
    monkeypatch.setattr(setup, "get_llm_config", lambda: cfg)
    monkeypatch.setattr(setup, "local_embedding_dependency_available", lambda: False)
    install = AsyncMock(return_value=(0, "", ""))
    start = Mock(return_value=0)
    monkeypatch.setattr(setup, "run_uv_command", install)
    monkeypatch.setattr(setup, "embed_aux_running", lambda: start.called)
    monkeypatch.setattr(setup, "start_embed_aux", start)
    task = setup.schedule_setup()
    assert setup.schedule_setup() is task
    await task
    install.assert_awaited_once()
    assert "--inexact" in install.await_args.args
    assert install.await_args.args[-1] == "embedding-local"
    start.assert_called_once()


@pytest.mark.asyncio
async def test_changed_provider_during_install_never_starts_worker(monkeypatch):
    from pallas.console.webui import embedding_setup as setup

    cfg = LlmConfig(llm_embedding_provider="local")

    async def install(*args):
        cfg.llm_embedding_provider = "stub"
        return 0, "", ""

    start = Mock()
    monkeypatch.setattr(setup, "get_llm_config", lambda: cfg)
    monkeypatch.setattr(setup, "local_embedding_dependency_available", lambda: False)
    monkeypatch.setattr(setup, "run_uv_command", install)
    monkeypatch.setattr(setup, "embed_aux_running", lambda: False)
    monkeypatch.setattr(setup, "start_embed_aux", start)
    await setup.schedule_setup()
    start.assert_not_called()


@pytest.mark.asyncio
async def test_install_error_can_retry_without_exposing_uv_output(monkeypatch):
    from pallas.console.webui import embedding_setup as setup

    cfg = LlmConfig(llm_embedding_provider="local")
    monkeypatch.setattr(setup, "get_llm_config", lambda: cfg)
    monkeypatch.setattr(setup, "local_embedding_dependency_available", lambda: False)
    monkeypatch.setattr(setup, "run_uv_command", AsyncMock(return_value=(1, "", "private-index-url")))
    start = Mock(return_value=0)
    monkeypatch.setattr(setup, "start_embed_aux", start)
    monkeypatch.setattr(setup, "embed_aux_running", lambda: start.called)
    await setup.schedule_setup()
    status = setup.setup_status({"embedding_provider": "local"})
    assert status["local_stage"] == "setup_failed"
    assert "private-index-url" not in status["setup_error"]
    start.assert_not_called()
    monkeypatch.setattr(setup, "local_embedding_dependency_available", lambda: True)
    await setup.schedule_setup()
    start.assert_called_once()
    assert "setup_error" not in setup.setup_status({"embedding_provider": "local"})

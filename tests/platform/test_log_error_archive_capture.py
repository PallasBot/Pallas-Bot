"""主进程与辅进程统一报错归档的用户可见行为。"""

from __future__ import annotations

import asyncio
import json

import pytest
from nonebot.log import logger

from pallas.core.foundation.logging import log_error_archives as archive


@pytest.fixture(autouse=True)
def isolated_archive(monkeypatch, tmp_path):
    monkeypatch.setattr(archive, "log_archive_dir", lambda: tmp_path)
    monkeypatch.setattr(archive, "_CAPTURE_SINK_ID", None)
    from packages.pb_webui import console_metrics_runtime as metrics

    monkeypatch.setattr(metrics, "_LOG_ERROR_BUFFER", [])
    metrics._invalidate_log_error_public_cache()
    yield
    if archive._CAPTURE_SINK_ID is not None:
        logger.remove(archive._CAPTURE_SINK_ID)
    metrics._invalidate_log_error_public_cache()


def test_aux_sink_captures_errors_once_with_exception_and_redacts_credentials(monkeypatch):
    from packages.pb_webui import console_metrics_runtime as metrics

    monkeypatch.setenv("ARCHIVE_TEST_SECRET", "configured-sentinel")
    archive.install_error_archive_sink(source="work")
    archive.install_error_archive_sink(source="work")
    logger.warning("ordinary retry")
    try:
        raise RuntimeError("test upstream https://example.local/?token=private-query redis://:private-pass@localhost/0")
    except RuntimeError:
        logger.exception(
            "provider error authorization: Bearer private-value {}", '{"api_key":"private-key"} configured-sentinel'
        )
    logger.error("repeat error")
    logger.error("repeat error")
    rows = metrics._log_error_log_public(source="work", limit=10)
    assert len(rows) == 3
    assert sum(r["message"] == "repeat error" for r in rows) == 2
    result = next(r for r in rows if r["exc_type"] == "RuntimeError")
    assert result["plugin"].startswith("work/")
    assert "RuntimeError" in result["traceback"]
    assert "private-value" not in str(rows)
    assert "private-query" not in str(rows)
    assert "ordinary retry" not in str(rows)
    assert metrics._log_error_log_public(source="hub") == []
    path = archive.log_archive_path("log_errors")
    saved = path.read_text()
    assert "private-pass" not in saved and "private-key" not in saved and "configured-sentinel" not in saved
    legacy = {
        "message": "{'Authorization': 'Bearer private-old'}",
        "traceback": 'password="private old" Bearer private-token',
    }
    path.write_text(json.dumps(legacy) + "\n")
    assert "private" not in str(archive.read_log_archive_entries("log_errors"))
    assert not archive.read_log_archive_entries("log_errors", matches=lambda row: "private" in str(row))
    metrics._append_console_log_error({**legacy, "plugin": "fixture", "at": 1, "exc_type": "LogError"})
    assert not metrics._log_error_log_public(q="private-token")


def test_provider_error_summary_uses_structured_reason_and_http_status():
    from pallas.product.llm.provider_client.errors import LlmProviderError

    archive.install_error_archive_sink()
    try:
        raise LlmProviderError("upstream detail", status=429, failure_class="provider_failed")
    except LlmProviderError:
        logger.exception("provider request failed")
    (row,) = archive.read_log_archive_entries("log_errors")
    assert "HTTP 429" in row["message"] and "provider_failed" in row["message"]
    assert "upstream detail" not in row["message"]
    assert "LlmProviderError" in row["traceback"]


def test_search_and_source_filter_before_limit():
    from packages.pb_webui import console_metrics_runtime as metrics

    for index in range(450):
        assert archive.append_log_archive_entry(
            "log_errors",
            {
                "at": index,
                "plugin": "work/job" if index == 1 else "bot",
                "exc_type": "LogError",
                "message": "job abc-123" if index == 1 else f"error {index}",
                "traceback": "",
            },
        )
    assert metrics._log_error_log_public(limit=1)[0]["message"] == "error 449"
    assert metrics._log_error_log_public(limit=1, q="abc-123")[0]["message"] == "job abc-123"
    assert metrics._log_error_log_public(limit=1, source="work")[0]["message"] == "job abc-123"
    assert metrics._log_error_log_public(limit=1, source="embed") == []


def test_loop_exception_hook_retains_exception_type():
    from pallas.core.foundation.loop import install_loop_exception_logging

    archive.install_error_archive_sink()

    async def exercise():
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(lambda *_: None)
        install_loop_exception_logging()
        try:
            raise ValueError("async diagnostic sentinel")
        except ValueError as exc:
            loop.call_exception_handler({"exception": exc, "message": "async failure"})

    asyncio.run(exercise())
    rows = archive.read_log_archive_entries("log_errors")
    assert len(rows) == 1
    assert rows[0]["exc_type"] == "ValueError"
    assert "async diagnostic sentinel" in rows[0]["traceback"]



def test_live_log_sink_keeps_traceback_but_not_local_credentials(monkeypatch):
    from pallas.console.web import bot_web

    captured = []
    installed = []
    add = logger.add

    def add_sink(*args, **kwargs):
        sink = add(*args, **kwargs)
        installed.append(sink)
        return sink

    monkeypatch.setattr(logger, "add", add_sink)
    monkeypatch.setattr(bot_web, "_installed", False)
    monkeypatch.setattr(bot_web, "_sink_dispatch", lambda message: captured.append(str(message)))
    bot_web.install_nonebot_log_sink()

    def fail():
        github_token = "private-local-token-sentinel"
        int(github_token[:0])

    try:
        try:
            fail()
        except ValueError:
            logger.exception("live update failed")
        text = "\n".join(captured)
        assert "ValueError" in text and "live update failed" in text
        assert "private-local-token-sentinel" not in text
    finally:
        for sink in installed:
            logger.remove(sink)

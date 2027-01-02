import asyncio
import json
import multiprocessing
import os
import threading
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path

import pytest

from pallas.core.foundation.config import repo_settings as rs


@pytest.fixture(autouse=True)
def clear_repo_settings_cache():
    rs.clear_merged_repo_settings_cache()
    yield
    rs.clear_merged_repo_settings_cache()


def test_merged_prefers_webui_over_legacy_dotenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    legacy = tmp_path / ".env"
    legacy.write_text("FOO=from_dotenv\n", encoding="utf-8")
    webui = tmp_path / "webui.json"
    webui.write_text(json.dumps({"env": {"FOO": "from_webui"}}), encoding="utf-8")
    monkeypatch.setattr(rs, "repo_config_path", lambda: tmp_path / "missing.toml")
    monkeypatch.setattr(rs, "repo_webui_settings_path", lambda: webui)
    monkeypatch.setattr(rs, "repo_env_path", lambda: legacy)
    monkeypatch.setattr(rs, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(rs, "nonebot_repo_dotenv_environment", lambda: "prod")
    assert rs.merged_repo_settings_upper()["FOO"] == "from_webui"


def test_merged_prefers_webui_over_toml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = tmp_path / "pallas.toml"
    cfg.write_text('[env]\nFOO = "from_toml"\n', encoding="utf-8")
    webui = tmp_path / "webui.json"
    webui.write_text(json.dumps({"env": {"FOO": "from_webui"}}), encoding="utf-8")
    monkeypatch.setattr(rs, "repo_config_path", lambda: cfg)
    monkeypatch.setattr(rs, "repo_webui_settings_path", lambda: webui)
    monkeypatch.setattr(rs, "repo_env_path", lambda: tmp_path / "missing.env")
    monkeypatch.setattr(rs, "_REPO_ROOT", tmp_path)
    assert rs.merged_repo_settings_upper()["FOO"] == "from_webui"


def test_repo_env_raw_value_prefers_disk_over_environ(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    webui = tmp_path / "webui.json"
    webui.write_text(json.dumps({"env": {"FOO": "from_file"}}), encoding="utf-8")
    monkeypatch.setattr(rs, "repo_webui_settings_path", lambda: webui)
    monkeypatch.setattr(rs, "repo_config_path", lambda: tmp_path / "missing.toml")
    monkeypatch.setattr(rs, "repo_env_path", lambda: tmp_path / "missing.env")
    monkeypatch.setattr(rs, "_REPO_ROOT", tmp_path)
    os.environ["FOO"] = "from_environ"
    try:
        assert rs.repo_env_raw_value("FOO") == "from_file"
    finally:
        os.environ.pop("FOO", None)


def test_fresh_repo_env_value_rejects_unreadable_cached_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    webui = tmp_path / "webui.json"
    webui.write_text(json.dumps({"env": {"LLM_RUNTIME_SNAPSHOT_ENABLED": "true"}}), encoding="utf-8")
    monkeypatch.setattr(rs, "repo_webui_settings_path", lambda: webui)
    monkeypatch.setattr(rs, "repo_config_path", lambda: tmp_path / "missing.toml")
    monkeypatch.setattr(rs, "repo_env_path", lambda: tmp_path / "missing.env")
    monkeypatch.setattr(rs, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(rs, "nonebot_repo_dotenv_environment", lambda: "prod")
    assert rs.repo_env_raw_value_fresh("LLM_RUNTIME_SNAPSHOT_ENABLED") == "true"

    original_open = os.open

    def deny_webui(path, *args, **kwargs):
        if Path(path) == webui:
            raise PermissionError("settings read denied")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", deny_webui)
    with pytest.raises(PermissionError, match="settings read denied"):
        rs.repo_env_raw_value_fresh("LLM_RUNTIME_SNAPSHOT_ENABLED")


def test_upsert_writes_webui_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from pallas.core.foundation.config import webui_export_toml

    webui = tmp_path / "webui.json"
    monkeypatch.setattr(rs, "repo_webui_settings_path", lambda: webui)
    monkeypatch.setattr(
        webui_export_toml,
        "repo_webui_export_toml_path",
        lambda: tmp_path / "export.toml",
    )
    os.environ.pop("BAR", None)
    rs.upsert_repo_settings_items({"BAR": "2"})
    data = json.loads(webui.read_text(encoding="utf-8"))
    assert data["env"]["BAR"] == "2"
    assert os.environ.get("BAR") == "2"
    assert rs.repo_env_raw_value("BAR") == "2"
    os.environ.pop("BAR", None)


def _run_overlapping_webui_updates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    first_update: Callable[[], None],
    second_update: Callable[[], None],
) -> None:
    from pallas.core.foundation.config import webui_export_toml

    monkeypatch.setattr(
        webui_export_toml,
        "repo_webui_export_toml_path",
        lambda: tmp_path / "export.toml",
    )
    original_load = rs._load_webui_json_document
    original_lock = rs.repo_webui_settings_lock
    first_loaded = threading.Event()
    second_running = threading.Event()
    second_attempted = threading.Event()
    second_loaded = threading.Event()
    release_first = threading.Event()
    calls = 0
    calls_lock = threading.Lock()
    errors: list[BaseException] = []

    def gated_load():
        nonlocal calls
        document = original_load()
        with calls_lock:
            calls += 1
            call = calls
        if call == 1:
            first_loaded.set()
            assert release_first.wait(5)
        elif call == 2:
            second_loaded.set()
        return document

    monkeypatch.setattr(rs, "_load_webui_json_document", gated_load)

    def observed_lock(path: Path | None = None):
        if second_running.is_set():
            second_attempted.set()
        return original_lock(path)

    monkeypatch.setattr(rs, "repo_webui_settings_lock", observed_lock)

    def run(update, *, second: bool = False) -> None:
        try:
            if second:
                second_running.set()
            update()
        except Exception as exc:
            errors.append(exc)

    first_thread = threading.Thread(target=run, args=(first_update,))
    second_thread = threading.Thread(target=run, args=(second_update,), kwargs={"second": True})
    first_thread.start()
    assert first_loaded.wait(5)
    second_thread.start()
    try:
        assert second_attempted.wait(5)
        assert not second_loaded.wait(0.5)
    finally:
        release_first.set()
    first_thread.join(5)
    second_thread.join(5)

    assert not first_thread.is_alive()
    assert not second_thread.is_alive()
    assert second_loaded.is_set()
    assert not errors


def test_concurrent_upserts_preserve_different_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    webui = tmp_path / "webui.json"
    monkeypatch.setattr(rs, "repo_webui_settings_path", lambda: webui)

    try:
        _run_overlapping_webui_updates(
            tmp_path,
            monkeypatch,
            lambda: rs.upsert_repo_settings_items({"PALLAS_TEST_CONCURRENT_ALPHA": "a"}),
            lambda: rs.upsert_repo_settings_items({"PALLAS_TEST_CONCURRENT_BETA": "b"}),
        )

        data = json.loads(webui.read_text(encoding="utf-8"))
        assert data["env"]["PALLAS_TEST_CONCURRENT_ALPHA"] == "a"
        assert data["env"]["PALLAS_TEST_CONCURRENT_BETA"] == "b"
    finally:
        os.environ.pop("PALLAS_TEST_CONCURRENT_ALPHA", None)
        os.environ.pop("PALLAS_TEST_CONCURRENT_BETA", None)


def test_concurrent_upsert_and_remove_keep_both_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    webui = tmp_path / "webui.json"
    webui.write_text(
        json.dumps({"env": {"PALLAS_TEST_REMOVE": "old", "PALLAS_TEST_KEEP": "yes"}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(rs, "repo_webui_settings_path", lambda: webui)

    try:
        _run_overlapping_webui_updates(
            tmp_path,
            monkeypatch,
            lambda: rs.upsert_repo_settings_items({"PALLAS_TEST_ADD": "new"}),
            lambda: rs.remove_repo_settings_keys(["PALLAS_TEST_REMOVE"]),
        )

        data = json.loads(webui.read_text(encoding="utf-8"))
        assert data["env"]["PALLAS_TEST_ADD"] == "new"
        assert "PALLAS_TEST_REMOVE" not in data["env"]
        assert data["env"]["PALLAS_TEST_KEEP"] == "yes"
    finally:
        for key in ("PALLAS_TEST_ADD", "PALLAS_TEST_REMOVE", "PALLAS_TEST_KEEP"):
            os.environ.pop(key, None)


def _upsert_webui_in_process(
    webui_path: str,
    export_path: str,
    key: str,
    value: str,
    loaded,
    release,
    attempted=None,
    hold_after_load: bool = False,
    held=None,
) -> None:
    from pallas.core.foundation.config import repo_settings, webui_export_toml

    path = Path(webui_path)
    repo_settings.repo_webui_settings_path = lambda: path
    webui_export_toml.repo_webui_settings_path = lambda: path
    webui_export_toml.repo_webui_export_toml_path = lambda: Path(export_path)
    original_load = repo_settings._load_webui_json_document

    def controlled_load():
        document = original_load()
        loaded.set()
        if hold_after_load and not release.wait(10):
            raise TimeoutError("test parent did not release the first writer")
        return document

    repo_settings._load_webui_json_document = controlled_load
    original_lock = repo_settings.repo_webui_settings_lock
    if held is not None:

        @contextmanager
        def observed_held_lock(lock_path: Path | None = None):
            with original_lock(lock_path):
                held.set()
                yield

        repo_settings.repo_webui_settings_lock = observed_held_lock
    elif attempted is not None:

        def tracked_lock(lock_path: Path | None = None):
            attempted.set()
            return original_lock(lock_path)

        repo_settings.repo_webui_settings_lock = tracked_lock
    repo_settings.upsert_repo_settings_items({key: value})


def test_multiprocess_upserts_wait_for_shared_file_lock(tmp_path: Path) -> None:
    webui = tmp_path / "webui.json"
    webui.write_text(json.dumps({"env": {}}), encoding="utf-8")
    context = multiprocessing.get_context("spawn")
    first_held = context.Event()
    first_loaded = context.Event()
    release_first = context.Event()
    second_attempted = context.Event()
    second_loaded = context.Event()
    first = context.Process(
        target=_upsert_webui_in_process,
        args=(
            str(webui),
            str(tmp_path / "first-export.toml"),
            "PALLAS_TEST_PROCESS_ALPHA",
            "a",
            first_loaded,
            release_first,
            None,
            True,
            first_held,
        ),
    )
    second = context.Process(
        target=_upsert_webui_in_process,
        args=(
            str(webui),
            str(tmp_path / "second-export.toml"),
            "PALLAS_TEST_PROCESS_BETA",
            "b",
            second_loaded,
            release_first,
            second_attempted,
        ),
    )

    try:
        first.start()
        assert first_held.wait(10)
        assert first_loaded.wait(10)
        second.start()
        assert second_attempted.wait(10)
        assert not second_loaded.wait(0.5), "second process entered read-modify-write while the first held the lock"
    finally:
        release_first.set()
        for process in (first, second):
            if process.pid is None:
                continue
            process.join(10)
            if process.is_alive():
                process.terminate()
                process.join(5)

    assert first.exitcode == 0
    assert second.exitcode == 0
    assert second_loaded.is_set()
    env = json.loads(webui.read_text(encoding="utf-8"))["env"]
    assert env["PALLAS_TEST_PROCESS_ALPHA"] == "a"
    assert env["PALLAS_TEST_PROCESS_BETA"] == "b"


def test_merged_repo_settings_cache_by_disk_revision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    webui = tmp_path / "webui.json"
    webui.write_text(json.dumps({"env": {"FOO": "v1"}}), encoding="utf-8")
    monkeypatch.setattr(rs, "repo_webui_settings_path", lambda: webui)
    monkeypatch.setattr(rs, "repo_config_path", lambda: tmp_path / "missing.toml")
    monkeypatch.setattr(rs, "repo_env_path", lambda: tmp_path / "missing.env")
    monkeypatch.setattr(rs, "_REPO_ROOT", tmp_path)
    rs.clear_merged_repo_settings_cache()
    first = rs.merged_repo_settings_upper()
    second = rs.merged_repo_settings_upper()
    assert first is second
    webui.write_text(json.dumps({"env": {"FOO": "v2_extra"}}), encoding="utf-8")
    third = rs.merged_repo_settings_upper()
    assert third is not first
    assert third["FOO"] == "v2_extra"

    async def check_async_reads():
        checks = 0
        revision = rs.repo_settings_disk_revision

        def count_revision():
            nonlocal checks
            checks += 1
            return revision()

        from pallas.core.foundation.db import pool_budget

        now = 100.0
        monkeypatch.setattr(rs.time, "monotonic", lambda: now)
        monkeypatch.setattr(rs, "repo_settings_disk_revision", count_revision)
        pool_budget.clear_pool_budget_runtime_cache()
        assert pool_budget.pg_pool_capacity() > 0
        assert pool_budget.pg_pool_capacity() > 0
        for _ in range(20):
            assert rs.repo_env_raw_value("FOO") == "v2_extra"
        assert checks == 1
        webui.write_text('{"env":{"FOO":"external"}}', encoding="utf-8")
        await asyncio.sleep(0)
        assert rs.repo_env_raw_value("FOO") == "v2_extra"
        assert checks == 1
        now += rs._RUNTIME_REVISION_TTL_SEC
        assert rs.repo_env_raw_value("FOO") == "external"
        assert checks == 2
        webui.write_text('{"env":{"FOO":"saved"}}', encoding="utf-8")
        rs.clear_merged_repo_settings_cache()
        assert rs.repo_env_raw_value("FOO") == "saved"

    asyncio.run(check_async_reads())


def test_repo_settings_revision_stats_each_path_once_and_keeps_file_semantics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = tmp_path / "pallas.toml"
    config.write_text("x", encoding="utf-8")
    webui_dir = tmp_path / "webui"
    webui_dir.mkdir()
    dotenv_link = tmp_path / ".env"
    dotenv_link.symlink_to(config)
    monkeypatch.setattr(rs, "repo_config_path", lambda: config)
    monkeypatch.setattr(rs, "repo_webui_settings_path", lambda: webui_dir)
    monkeypatch.setattr(rs, "repo_env_path", lambda: dotenv_link)
    monkeypatch.setattr(rs, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(rs, "nonebot_repo_dotenv_environment", lambda: "prod")

    original_stat = Path.stat
    calls: dict[Path, int] = {}

    def counted_stat(path: Path, *args, **kwargs):
        calls[path] = calls.get(path, 0) + 1
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", counted_stat)
    revision = rs.repo_settings_disk_revision()

    assert all(calls.get(path) == 1 for path in (config, webui_dir, dotenv_link, tmp_path / ".env.prod"))
    assert len(revision) == 2
    assert revision[0] == revision[1]

    stat_result = original_stat(config)
    config.write_text("y", encoding="utf-8")
    os.utime(config, ns=(stat_result.st_atime_ns, stat_result.st_mtime_ns + 1_000_000))
    assert rs.repo_settings_disk_revision() != revision


def test_repo_settings_revision_propagates_non_ignored_stat_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = tmp_path / "pallas.toml"
    original_stat = Path.stat

    def denied_stat(path: Path, *args, **kwargs):
        if path == config:
            raise PermissionError("permission denied")
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", denied_stat)
    monkeypatch.setattr(rs, "repo_config_path", lambda: config)
    monkeypatch.setattr(rs, "repo_webui_settings_path", lambda: tmp_path / "webui.json")
    monkeypatch.setattr(rs, "repo_env_path", lambda: tmp_path / ".env")
    monkeypatch.setattr(rs, "_REPO_ROOT", tmp_path)

    with pytest.raises(PermissionError, match="permission denied"):
        rs.repo_settings_disk_revision()


def test_bootstrap_flatten(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = tmp_path / "pallas.toml"
    cfg.write_text(
        """
[bootstrap]
host = "127.0.0.1"
port = 9000

[bootstrap.mongo]
host = "mongo.internal"
db = "MyDb"
""".strip(),
        encoding="utf-8",
    )
    monkeypatch.setattr(rs, "repo_config_path", lambda: cfg)
    monkeypatch.setattr(rs, "repo_webui_settings_path", lambda: tmp_path / "w.json")
    monkeypatch.setattr(rs, "repo_env_path", lambda: tmp_path / "e.env")
    monkeypatch.setattr(rs, "_REPO_ROOT", tmp_path)
    merged = rs.merged_repo_settings_upper()
    assert merged["HOST"] == "127.0.0.1"
    assert merged["PORT"] == "9000"
    assert merged["MONGO_HOST"] == "mongo.internal"
    assert merged["MONGO_DB"] == "MyDb"


def test_get_invalidates_cache_when_webui_json_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from pydantic import BaseModel, Field

    from pallas.console.webui.plugin_config import install_hot_reload_config

    class Cfg(BaseModel):
        flag: bool = Field(default=False)

    webui = tmp_path / "webui.json"
    webui.write_text('{"env": {"FLAG": "false"}}', encoding="utf-8")
    monkeypatch.setattr(rs, "repo_webui_settings_path", lambda: webui)
    monkeypatch.setattr(rs, "repo_config_path", lambda: tmp_path / "missing.toml")
    monkeypatch.setattr(rs, "repo_env_path", lambda: tmp_path / "missing.env")
    monkeypatch.setattr(rs, "_REPO_ROOT", tmp_path)

    handle = install_hot_reload_config(Cfg, config_module="test.shard_reload")
    assert handle.get().flag is False
    webui.write_text('{"env": {"FLAG": "true"}}', encoding="utf-8")

    async def check_reload():
        now = 200.0
        monkeypatch.setattr(rs.time, "monotonic", lambda: now)
        assert handle.get().flag is True
        webui.write_text('{"env": {"FLAG": "false"}}', encoding="utf-8")
        assert handle.get().flag is True
        await asyncio.sleep(0)
        assert handle.get().flag is True
        now += rs._RUNTIME_REVISION_TTL_SEC
        assert handle.get().flag is False
        webui.write_text('{"env": {"FLAG": "true"}}', encoding="utf-8")
        rs.clear_merged_repo_settings_cache()
        assert handle.get().flag is True

    asyncio.run(check_reload())


def test_apply_repo_settings_does_not_override_environ(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = tmp_path / "pallas.toml"
    cfg.write_text('[bootstrap]\nhost = "10.0.0.1"\n', encoding="utf-8")
    monkeypatch.setattr(rs, "repo_config_path", lambda: cfg)
    monkeypatch.setattr(rs, "repo_webui_settings_path", lambda: tmp_path / "w.json")
    monkeypatch.setattr(rs, "repo_env_path", lambda: tmp_path / "e.env")
    monkeypatch.setattr(rs, "_REPO_ROOT", tmp_path)
    os.environ["HOST"] = "docker-host"
    try:
        rs.apply_repo_settings_to_environ()
        assert os.environ["HOST"] == "docker-host"
    finally:
        os.environ.pop("HOST", None)


def test_apply_repo_settings_defaults_command_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rs, "repo_config_path", lambda: tmp_path / "missing.toml")
    monkeypatch.setattr(rs, "repo_webui_settings_path", lambda: tmp_path / "w.json")
    monkeypatch.setattr(rs, "repo_env_path", lambda: tmp_path / "e.env")
    monkeypatch.setattr(rs, "_REPO_ROOT", tmp_path)
    os.environ.pop("COMMAND_START", None)
    try:
        rs.apply_repo_settings_to_environ()
        assert os.environ["COMMAND_START"] == '["", "/"]'
    finally:
        os.environ.pop("COMMAND_START", None)


def test_apply_repo_settings_defaults_render_backend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rs, "repo_config_path", lambda: tmp_path / "missing.toml")
    monkeypatch.setattr(rs, "repo_webui_settings_path", lambda: tmp_path / "w.json")
    monkeypatch.setattr(rs, "repo_env_path", lambda: tmp_path / "e.env")
    monkeypatch.setattr(rs, "_REPO_ROOT", tmp_path)
    os.environ.pop("RENDER_BACKEND", None)
    try:
        rs.apply_repo_settings_to_environ()
        assert os.environ["RENDER_BACKEND"] == "playwright"
    finally:
        os.environ.pop("RENDER_BACKEND", None)


def test_apply_repo_settings_keeps_explicit_render_backend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rs, "repo_config_path", lambda: tmp_path / "missing.toml")
    monkeypatch.setattr(rs, "repo_webui_settings_path", lambda: tmp_path / "w.json")
    monkeypatch.setattr(rs, "repo_env_path", lambda: tmp_path / "e.env")
    monkeypatch.setattr(rs, "_REPO_ROOT", tmp_path)
    os.environ["RENDER_BACKEND"] = "skia"
    try:
        rs.apply_repo_settings_to_environ()
        assert os.environ["RENDER_BACKEND"] == "skia"
    finally:
        os.environ.pop("RENDER_BACKEND", None)


def test_apply_repo_settings_keeps_explicit_command_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rs, "repo_config_path", lambda: tmp_path / "missing.toml")
    monkeypatch.setattr(rs, "repo_webui_settings_path", lambda: tmp_path / "w.json")
    monkeypatch.setattr(rs, "repo_env_path", lambda: tmp_path / "e.env")
    monkeypatch.setattr(rs, "_REPO_ROOT", tmp_path)
    os.environ["COMMAND_START"] = '["/"]'
    try:
        rs.apply_repo_settings_to_environ()
        assert os.environ["COMMAND_START"] == '["/"]'
    finally:
        os.environ.pop("COMMAND_START", None)


def test_upsert_repo_settings_removes_keys_not_present_in_items(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    webui = tmp_path / "webui.json"
    webui.write_text(json.dumps({"env": {"PALLAS_TEST_OLD": "1", "PALLAS_TEST_KEEP": "2"}}), encoding="utf-8")
    monkeypatch.setattr(rs, "repo_webui_settings_path", lambda: webui)
    monkeypatch.setattr(
        "pallas.core.foundation.config.webui_export_toml.repo_webui_export_toml_path",
        lambda: tmp_path / "export.toml",
    )
    os.environ["PALLAS_TEST_OLD"] = "1"
    try:
        rs.upsert_repo_settings_items({"PALLAS_TEST_NEW": "3"}, remove=frozenset({"PALLAS_TEST_OLD"}))
        data = json.loads(webui.read_text(encoding="utf-8"))
        assert data["env"]["PALLAS_TEST_NEW"] == "3"
        assert data["env"]["PALLAS_TEST_KEEP"] == "2"
        assert "PALLAS_TEST_OLD" not in data["env"]
        assert "PALLAS_TEST_OLD" not in os.environ
    finally:
        for key in ("PALLAS_TEST_OLD", "PALLAS_TEST_NEW", "PALLAS_TEST_KEEP"):
            os.environ.pop(key, None)


@pytest.mark.parametrize(("original", "refresh_first"), [(None, True), ("true", True), (None, False)])
def test_work_scrub_override_removed_after_start(tmp_path, monkeypatch, original, refresh_first):
    from pallas.console.cli import work_aux
    from pallas.core.platform.work_jobs import entrypoint
    from pallas.product.message_scrub import history

    key = "PALLAS_MESSAGE_SCRUB_ENABLED"
    webui = tmp_path / "webui.json"
    webui.write_text(json.dumps({"env": {key: "false"}}))
    monkeypatch.setattr(rs, "repo_webui_settings_path", lambda: webui)
    monkeypatch.setattr(rs, "repo_config_path", lambda: tmp_path / "missing.toml")
    monkeypatch.setattr(rs, "repo_env_path", lambda: tmp_path / "missing.env")
    monkeypatch.setattr(rs, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(rs, "_original_environment", {})
    monkeypatch.setattr(os, "environ", {} if original is None else {key: original})
    monkeypatch.setattr(work_aux, "PID_FILE", tmp_path / "work.pid")
    monkeypatch.setattr(work_aux, "RUN_DIR", tmp_path)
    monkeypatch.setattr(work_aux, "LOG_DIR", tmp_path)
    child = {}

    def spawn(*args, env, **kwargs):
        child.update({**os.environ, **env})
        return 123

    monkeypatch.setattr(work_aux, "spawn_detached", spawn)
    assert work_aux.start_work_aux() == 0
    monkeypatch.setattr(os, "environ", child)
    monkeypatch.setattr(rs, "_original_environment", {})
    entrypoint.init_work_settings()
    keys = history.refresh_work_history_config(set()) if refresh_first else set()
    assert not history.is_message_scrub_enabled()
    webui.write_text("{}")
    history.refresh_work_history_config(keys)
    assert history.is_message_scrub_enabled()
    assert os.environ.get(key) == original


def test_console_restart_restores_external_environment(monkeypatch, webui_modules):
    import subprocess
    from unittest.mock import Mock

    from pallas.console.cli import bot_process

    monkeypatch.setattr(rs, "_original_environment", {"DISK_ONLY": None, "EXTERNAL": "original"})
    monkeypatch.setenv("DISK_ONLY", "override")
    monkeypatch.setenv("EXTERNAL", "override")
    monkeypatch.setenv("UNRELATED", "keep")
    popen = Mock(return_value=Mock(pid=123))
    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(bot_process.threading, "Thread", Mock())
    from packages.pb_webui import restart_state
    monkeypatch.setattr(restart_state, "mark_restart_requested", lambda: None)
    assert bot_process.schedule_bot_restart()
    env = popen.call_args.kwargs["env"]
    assert "DISK_ONLY" not in env and env["EXTERNAL"] == "original" and env["UNRELATED"] == "keep"
    assert os.environ["DISK_ONLY"] == "override"

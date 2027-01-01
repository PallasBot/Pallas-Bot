"""
Pytest configuration and fixtures for beanie ODM testing.

Uses mongomock_motor to provide in-memory MongoDB for async tests.
"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Lock

import pytest


@pytest.fixture
def webui_modules(monkeypatch):
    """只加载被测模块，避免插件入口在测试应用启动后注册中间件。"""
    import sys
    from types import ModuleType

    package = ModuleType("packages.pb_webui")
    package.__path__ = [str(Path(__file__).resolve().parents[1] / "packages" / "pb_webui")]
    if package.__name__ in sys.modules:
        yield
        return
    before = set(sys.modules)
    monkeypatch.setitem(sys.modules, package.__name__, package)
    yield
    for name in set(sys.modules) - before:
        if name.startswith("packages.pb_webui."):
            sys.modules.pop(name, None)


@pytest.fixture(autouse=True)
def _reset_embedding_runtime_state() -> None:
    """每个测试后清理 embedding 模块全局状态，避免跨文件顺序污染。"""
    yield
    try:
        from pallas.product.llm.knowledge import embedding_client

        embedding_client._last_embedding_error = ""
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _reset_task_error_archive(tmp_path):
    from pallas.core.foundation.logging import log_error_archives

    original = log_error_archives.log_archive_dir
    log_error_archives.log_archive_dir = lambda: tmp_path
    try:
        yield
    finally:
        log_error_archives.log_archive_dir = original


@pytest.fixture(autouse=True)
def isolate_runtime_data(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """任务、插件和配置分别从环境变量、数据目录和仓库根目录定位持久化文件。"""
    from pallas.core.foundation import paths
    from pallas.core.foundation.config import repo_settings, webui_export_toml
    from pallas.product.llm import providers_store

    root = tmp_path / "runtime"
    monkeypatch.setenv("PALLAS_DATA_DIR", str(root / "data"))
    monkeypatch.setattr(paths, "DATA_ROOT", root / "data")
    monkeypatch.setattr(repo_settings, "_REPO_ROOT", root)
    monkeypatch.setattr(webui_export_toml, "_EXPORT_PATH", root / "config" / "pallas.webui.export.toml")
    monkeypatch.setattr(providers_store, "DATA_ROOT", root / "data")
    # 空目录会触发从同级 AI 仓导入服务商配置。
    monkeypatch.setattr(providers_store, "_read_ai_providers_toml", lambda: None)
    repo_settings.clear_merged_repo_settings_cache()
    providers_store.clear_providers_store_cache()


@pytest.fixture(autouse=True)
def _isolate_followup_guard_state(tmp_path, monkeypatch):
    from pallas.product.llm.memory.followup_guard import clear_followup_guard_state_for_tests

    monkeypatch.setenv("PALLAS_FOLLOWUP_STATE_PATH", str(tmp_path / "memory_followup_state.json"))
    clear_followup_guard_state_for_tests()
    yield
    clear_followup_guard_state_for_tests()


@pytest.fixture(autouse=True)
def _reset_pending_tool_drafts() -> None:
    from pallas.product.llm.tools.pending_args import clear_pending_tool_drafts_for_tests
    from pallas.product.llm.tools.result_store import clear_tool_results_for_tests

    clear_pending_tool_drafts_for_tests()
    clear_tool_results_for_tests()
    yield
    clear_pending_tool_drafts_for_tests()
    clear_tool_results_for_tests()


@pytest.fixture
def isolated_gate_pool(monkeypatch: pytest.MonkeyPatch):
    from pallas.core.platform.ingress import fast_path

    executor = ThreadPoolExecutor(
        max_workers=fast_path._GATE_WORKERS,
        thread_name_prefix=fast_path.GATE_EXECUTOR_THREAD_PREFIX,
    )
    monkeypatch.setattr(fast_path, "_executor", executor)
    monkeypatch.setattr(fast_path, "_executor_closed", False)
    monkeypatch.setattr(fast_path, "_owner_loop", None)
    monkeypatch.setattr(fast_path, "_gate_slots", asyncio.BoundedSemaphore(fast_path._GATE_QUEUE_CAPACITY))
    monkeypatch.setattr(fast_path, "_gate_waiters", 0)
    monkeypatch.setattr(fast_path, "_submitted_work", set())
    monkeypatch.setattr(fast_path, "_submitted_work_lock", Lock())
    yield
    executor.shutdown(wait=True)


@pytest.fixture
async def beanie_fixture(monkeypatch: pytest.MonkeyPatch):
    """
    Initialize beanie with mongomock_motor for in-memory MongoDB testing.

    Registers all Document models and clears collections after each test.
    """
    monkeypatch.setenv("DB_BACKEND", "mongodb")
    import nonebot

    monkeypatch.setattr(nonebot.get_driver().config, "db_backend", "mongodb", raising=False)

    from beanie import init_beanie
    from mongomock_motor import AsyncMongoMockClient

    from pallas.core.foundation.db.modules import (
        AdminMember,
        BlackList,
        BlacklistAudit,
        BotConfigModule,
        Context,
        GroupConfigModule,
        ImageCache,
        LlmChatMessage,
        LlmMemoryEntry,
        LlmRelationshipNote,
        Message,
        PallasACL,
        SchemaMigration,
        StickerLabel,
        StickerLibraryItem,
        UserConfigModule,
        UserStickerStat,
    )

    motor_client = AsyncMongoMockClient()
    motor_db = motor_client["test_pallas_bot"]

    # mongomock_motor 的 list_collection_names 不接受 nameOnly 等 kwargs，
    # Beanie init 会向其传递 kwargs，这里做一层 shim 让 kwargs 被丢弃
    original_motor_list = motor_db.list_collection_names

    async def patched_motor_list(session=None, **kwargs):  # noqa: ARG001
        return original_motor_list(session=session)

    motor_db.list_collection_names = patched_motor_list

    await init_beanie(
        database=motor_db,
        document_models=[
            AdminMember,
            BlackList,
            BlacklistAudit,
            BotConfigModule,
            Context,
            GroupConfigModule,
            ImageCache,
            LlmChatMessage,
            LlmMemoryEntry,
            LlmRelationshipNote,
            Message,
            PallasACL,
            SchemaMigration,
            StickerLabel,
            StickerLibraryItem,
            UserConfigModule,
            UserStickerStat,
        ],
        allow_index_dropping=True,
    )

    yield

    await motor_db.drop_collection("config")
    await motor_db.drop_collection("group_config")
    await motor_db.drop_collection("user_config")
    await motor_db.drop_collection("message")
    await motor_db.drop_collection("context")
    await motor_db.drop_collection("blacklist")
    await motor_db.drop_collection("blacklist_audit")
    await motor_db.drop_collection("image_cache")
    await motor_db.drop_collection("llm_chat_message")
    await motor_db.drop_collection("llm_memory_entry")
    await motor_db.drop_collection("llm_relationship_note")
    await motor_db.drop_collection("sticker_label")
    await motor_db.drop_collection("sticker_library")
    await motor_db.drop_collection("user_sticker_stat")
    await motor_db.drop_collection("acl_rules")
    await motor_db.drop_collection("admin_members")
    await motor_db.drop_collection("schema_migrations")
    motor_client.close()


def pytest_configure(config):  # noqa: ARG001
    """Initialize NoneBot before running tests."""
    import nonebot

    # Check if NoneBot is already initialized
    try:
        nonebot.get_driver()
    except ValueError:
        # Not initialized, so initialize it
        nonebot.init()


@pytest.fixture(autouse=True)
def _reset_nonebot_plugin_registry():
    """恢复测试期间变更的 NoneBot 插件注册状态。"""
    from nonebot import plugin as nb_plugin
    from nonebot.plugin import manager as nb_manager

    saved_plugins = dict(nb_plugin._plugins)
    saved_managers = list(nb_plugin._managers)
    saved_current_plugin = nb_manager._current_plugin.get()
    yield
    nb_plugin._plugins.clear()
    nb_plugin._plugins.update(saved_plugins)
    nb_plugin._managers[:] = saved_managers
    nb_manager._current_plugin.set(saved_current_plugin)


@pytest.fixture(autouse=True)
def _isolate_turn_telemetry(tmp_path):
    from pallas.product.llm import turn_telemetry

    turn_telemetry._DEFAULT_WRITER = turn_telemetry.TurnTelemetryWriter(tmp_path / "llm_telemetry")
    try:
        yield
    finally:
        turn_telemetry.reset_default_writer_for_tests()

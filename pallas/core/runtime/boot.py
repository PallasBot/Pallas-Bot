"""Bot 启动链：供 unified、shard hub 与 worker 进程模块调用。"""

from __future__ import annotations

import os
import sys
import time

import nonebot
from nonebot.adapters.onebot.v11 import Adapter as ONEBOT_V11Adapter
from nonebot.log import logger

from pallas.console.web import install_nonebot_log_sink
from pallas.core.foundation.config.repo_settings import apply_repo_settings_to_environ
from pallas.core.foundation.db import init_db, install_pg_shutdown_hook
from pallas.core.foundation.legacy_shard_process_guard import guard_legacy_shard_processes
from pallas.core.foundation.logging import (
    apply_stdlib_logging_channel_prefix,
    configure_quiet_library_loggers,
    format_repo_file_log,
    install_repo_console_log_format,
    install_startup_log_noise_patcher,
    register_repo_file_sink,
    resolve_repo_log_level,
)
from pallas.core.foundation.paths import plugin_data_dir
from pallas.core.foundation.startup_report import emit_startup_banner, emit_startup_summary
from pallas.core.platform.bot_runtime import load_plugins_for_role
from pallas.core.shared.adapters import register_onebot_v11_custom_events
from pallas.core.shared.utils.voice_downloader import schedule_ensure_voices
from pallas.product.ban_gate import start_ban_gate_snapshot, stop_ban_gate_snapshot
from pallas.product.llm.startup_probe import install_llm_startup_probe
from pallas.product.message_scrub import start_message_scrub_if_enabled


def apply_repo_settings() -> None:
    apply_repo_settings_to_environ()
    from pallas.core.platform.render.browser_fallback import apply_playwright_browser_fallback_to_environ

    apply_playwright_browser_fallback_to_environ()


def limit_bot_malloc_arenas() -> None:
    """限制多线程临时分配后滞留的空闲页，保留部署环境显式指定的上限。"""
    if sys.platform != "linux" or "MALLOC_ARENA_MAX" in os.environ:
        return
    tunables = os.environ.get("GLIBC_TUNABLES", "").split(":")
    if any(item.startswith("glibc.malloc.arena_max=") for item in tunables):
        return
    try:
        import ctypes

        libc = ctypes.CDLL(None)
        if hasattr(libc, "gnu_get_libc_version"):
            # glibc malloc.h: M_ARENA_MAX = -8。前台运行时 Python 已启动，设置环境变量太晚。
            libc.mallopt(-8, 4)
    except (ImportError, AttributeError, OSError):
        return


def boot() -> nonebot.Driver:
    if guard_legacy_shard_processes():
        raise SystemExit(1)
    limit_bot_malloc_arenas()
    from pallas.core.foundation.logging.log_error_archives import install_error_archive_sink

    install_error_archive_sink()
    apply_stdlib_logging_channel_prefix()
    configure_quiet_library_loggers()
    file_log_level = resolve_repo_log_level()
    nonebot.init()
    install_repo_console_log_format()
    install_startup_log_noise_patcher()
    logger.info("[初始化] 运行环境载入中...")
    bot_log_dir = plugin_data_dir("bot", create=True)
    register_repo_file_sink(
        logger,
        format_repo_file_log,
        path=bot_log_dir / "nonebot_{time:YYYY-MM-DD_HH-mm-ss_SSSSSS}.log",
    )
    logger.info("[初始化] 运行环境已就绪：日志目录 [{}]、级别 [{}]", bot_log_dir, file_log_level)
    start_message_scrub_if_enabled()
    install_llm_startup_probe()
    install_nonebot_log_sink()
    driver = nonebot.get_driver()
    driver.register_adapter(ONEBOT_V11Adapter)
    register_onebot_v11_custom_events()
    install_pg_shutdown_hook()

    @driver.on_startup
    async def startup() -> None:
        logger.info("[初始化] 运行服务初始化中...")
        from pallas.core.foundation.loop import install_loop_exception_logging

        install_loop_exception_logging()
        await init_db()
        from pallas.product.message_scrub.group_extra import (
            init_bot_scrub_snapshot,
            init_group_scrub_snapshot,
            start_group_scrub_refresh_loop,
        )

        await init_group_scrub_snapshot()
        await init_bot_scrub_snapshot()
        start_group_scrub_refresh_loop()
        await start_ban_gate_snapshot()
        schedule_ensure_voices()
        from pallas.core.platform.multi_bot.connected_roster import install_shutdown_signal_forwarder

        install_shutdown_signal_forwarder()
        from pallas.core.platform.shard.coord.bot_action import start_bot_action_redis_listener

        start_bot_action_redis_listener()
        from pallas.core.platform.work_jobs.bot_action_send import start_bot_action_send_consumer

        start_bot_action_send_consumer()

    @driver.on_shutdown
    async def shutdown() -> None:
        t0 = time.monotonic()
        from pallas.core.platform.multi_bot.connected_roster import mark_process_shutting_down

        mark_process_shutting_down()
        t1 = time.monotonic()
        await stop_ban_gate_snapshot()
        from pallas.product.message_scrub.group_extra import stop_group_scrub_refresh_loop

        await stop_group_scrub_refresh_loop()
        logger.debug(
            "[ShutDown] on_shutdown 收尾完成：置位标记耗时 [{:.1f}]s、ban gate 停止耗时 [{:.1f}]s、总计 [{:.1f}]s",
            t1 - t0,
            time.monotonic() - t1,
            time.monotonic() - t0,
        )

    logger.info("[初始化] 模块载入中...")
    load_plugins_for_role()

    @driver.on_startup
    async def emit_startup_summary_on_startup() -> None:
        emit_startup_banner()
        emit_startup_summary()

    @driver.on_startup
    async def probe_htmlrender_backend_on_startup() -> None:
        from pallas.core.platform.render.htmlrender_probe import probe_htmlrender_backend

        await probe_htmlrender_backend()

    return driver

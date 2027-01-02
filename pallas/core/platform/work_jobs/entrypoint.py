"""后台任务辅助进程入口。"""

from __future__ import annotations

import asyncio
import contextlib
import os
from importlib import metadata

import nonebot
import nonebot.log
from nonebot import logger

from pallas.console.cli.log_paths import WORK_AUX_LOG
from pallas.core.foundation.config.repo_settings import apply_repo_settings_to_environ
from pallas.core.foundation.logging import (
    format_repo_file_log,
    install_repo_console_log_format,
    install_startup_log_noise_patcher,
    register_repo_file_sink,
)
from pallas.core.foundation.loop import install_uvloop
from pallas.core.platform.work_jobs.service import run_work_service
from pallas.core.platform.work_jobs.worker import INTERACTIVE_KINDS


def repeater_work_handlers():
    from packages.repeater.work_handler import repeater_work_handlers as build_handlers

    return build_handlers()


def load_external_work_handlers(*, entry_points_getter=metadata.entry_points):
    handlers = {}
    for entry_point in entry_points_getter().select(group="pallas.work_handlers"):
        try:
            provider = entry_point.load()
            provided = provider()
            if not isinstance(provided, dict):
                raise TypeError("provider must return a dict")
            provider_handlers = {}
            for raw_kind, handler in provided.items():
                kind = str(raw_kind or "").strip()
                if not kind or not callable(handler):
                    raise TypeError("handler map must contain non-empty string kinds and callables")
                provider_handlers[kind] = handler
            for kind, handler in provider_handlers.items():
                if kind in handlers:
                    logger.warning(
                        "work aux: duplicate external handler ignored kind={} entry_point={}",
                        kind,
                        entry_point.name,
                    )
                    continue
                handlers[kind] = handler
        except Exception as exc:
            logger.warning(
                "work aux: external handler provider skipped entry_point={} value={}: {}",
                entry_point.name,
                entry_point.value,
                exc,
            )
    return handlers


def load_work_handlers(*, log_to_file: bool = False):
    nonebot.init()
    if log_to_file:
        register_repo_file_sink(
            logger, format_repo_file_log, path=WORK_AUX_LOG, rotation="50 MB", retention="14 days", enqueue=True
        )
        with contextlib.suppress(ValueError):
            logger.remove(nonebot.log.logger_id)
    else:
        install_repo_console_log_format()
    install_startup_log_noise_patcher()
    handlers = repeater_work_handlers()
    for kind, handler in load_external_work_handlers().items():
        if kind in handlers:
            logger.warning("work aux: external handler conflicts with built-in kind={}", kind)
            continue
        handlers[kind] = handler
    return handlers


def main(*, log_to_file: bool = False) -> None:
    from pallas.core.foundation.logging.log_error_archives import install_error_archive_sink

    install_error_archive_sink(source="work")
    try:
        _main(log_to_file=log_to_file)
    except Exception:
        logger.exception("Work auxiliary service stopped unexpectedly")
        raise


def init_work_settings() -> None:
    if os.environ.pop("PALLAS_WORK_SCRUB_INJECTED", None) == "1":
        os.environ.pop("PALLAS_MESSAGE_SCRUB_ENABLED", None)
    apply_repo_settings_to_environ()


def _main(*, log_to_file: bool) -> None:
    init_work_settings()
    install_uvloop()
    from pallas.core.platform.work_jobs.result_committer import SEND_JOB_KIND

    # 其他任务按等待程度分桶；短链路池使用 FIFO，避免图片被消息或学习任务饿死。
    priority_tiers = (
        INTERACTIVE_KINDS | {SEND_JOB_KIND},
        frozenset({"repeater.message"}),
        frozenset({"repeater.learn"}),
    )
    asyncio.run(
        run_work_service(
            load_work_handlers(log_to_file=log_to_file),
            exclude_kinds=frozenset({SEND_JOB_KIND}),
            priority_tiers=priority_tiers,
        )
    )


if __name__ == "__main__":
    main(log_to_file=True)

"""本机 Embedding 辅进程：独立加载模型并处理本机请求。"""

from __future__ import annotations

import os
import signal

from nonebot import logger

from pallas.core.foundation.config.repo_settings import apply_repo_settings_to_environ
from pallas.product.llm.config import clear_llm_config_cache, get_llm_config
from pallas.product.llm.knowledge.embed_ipc import server
from pallas.product.llm.knowledge.embedding_provider import (
    LocalFastEmbedProvider,
    clear_embedding_provider_cache,
    resolve_embedding_provider_name,
    resolve_local_embedding_model,
)


def _run_loop() -> int:
    apply_repo_settings_to_environ()
    os.environ["PALLAS_BOT_ROLE"] = "embed"
    clear_llm_config_cache()
    clear_embedding_provider_cache()
    cfg = get_llm_config()
    if resolve_embedding_provider_name(cfg) != "local":
        logger.error("Embedding worker stopped because local retrieval is disabled")
        return 1
    provider = LocalFastEmbedProvider(cfg=cfg)
    model = resolve_local_embedding_model(cfg)
    logger.info("Embedding worker is preparing model [{}]", model)
    # 预热模型，避免首条任务尖刺
    try:
        provider.embed_sync(["ping"], timeout_sec=60.0)
        warmed = True
    except Exception as exc:
        warmed = False
        logger.warning("Embedding worker could not prepare model [{}]: [{}]", model, exc)

    stopping = False

    def _stop(*_args) -> None:
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    with server(model, provider.embed_sync, warmed=warmed) as worker:
        while not stopping:
            worker.handle_request()
    logger.info("embed worker stopped")
    return 0


def main() -> None:
    from pallas.core.foundation.logging.log_error_archives import install_error_archive_sink

    install_error_archive_sink(source="embed")
    try:
        raise SystemExit(_run_loop())
    except Exception:
        logger.exception("Embedding worker stopped unexpectedly")
        raise


if __name__ == "__main__":
    main()

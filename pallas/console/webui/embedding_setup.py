"""串行应用已保存的本机检索配置，只管理 embed 辅进程。"""

import asyncio
import importlib

from nonebot import logger

from pallas.console.cli.embedding_aux import embed_aux_running, start_embed_aux, stop_embed_aux
from pallas.console.webui.extension_install import INSTALL_TIMEOUT_S, ExtensionInstallError, run_uv_command
from pallas.product.llm.config import get_llm_config
from pallas.product.llm.knowledge.embed_ipc import ready_model
from pallas.product.llm.knowledge.embedding_provider import (
    local_embedding_dependency_available,
    resolve_embedding_provider_name,
    resolve_local_embedding_model,
)

_task: asyncio.Task[None] | None = None
_stage = ""
_error = ""
_changed = False


def schedule_setup(*, changed: bool = False) -> asyncio.Task[None]:
    global _task, _changed, _stage, _error
    loop = asyncio.get_running_loop()
    _changed |= changed
    if _task is None or _task.done():
        _stage, _error = "starting", ""
        _task = loop.create_task(apply_latest(), name="local-embedding-setup")
    return _task


def setup_status(data: dict) -> dict:
    if data.get("embedding_provider") == "local" and _stage:
        data.update(local_stage=_stage, semantic_available=False, setup_error=_error or None)
    return data


async def apply_latest() -> None:
    global _changed, _stage, _error
    while True:
        restart = _changed
        _changed = False
        try:
            await reconcile_worker(restart=restart)
            _stage, _error = "", ""
        except ExtensionInstallError as exc:
            _stage, _error = "setup_failed", exc.detail
        except Exception as exc:
            logger.warning("本地检索服务启动失败，异常类型 [{}]", type(exc).__name__)
            _stage, _error = "setup_failed", "无法启动本地检索服务，请检查项目目录权限后重试。"
        if not _changed:
            return


async def reconcile_worker(*, restart: bool) -> None:
    global _stage
    cfg = get_llm_config()
    if resolve_embedding_provider_name(cfg) != "local":
        if embed_aux_running():
            await asyncio.to_thread(stop_embed_aux)
        return
    if not await asyncio.to_thread(local_embedding_dependency_available):
        _stage = "installing"
        code, _, _ = await run_uv_command(
            INSTALL_TIMEOUT_S, "sync", "--inexact", "--no-dev", "--no-install-project", "--extra", "embedding-local"
        )
        if code:
            raise ExtensionInstallError("组件安装失败。请检查网络、可用磁盘空间和项目目录写入权限后重试。")
        importlib.invalidate_caches()
    if _changed or resolve_embedding_provider_name(get_llm_config()) != "local":
        return
    _stage = "starting"
    if embed_aux_running():
        loaded = ready_model()
        if loaded == resolve_local_embedding_model(cfg) or (loaded is None and not restart):
            return
        await asyncio.to_thread(stop_embed_aux)
    if _changed:
        return
    if await asyncio.to_thread(start_embed_aux) or not embed_aux_running():
        raise ExtensionInstallError("组件已安装，但检索服务未启动。请检查运行环境后重试。")

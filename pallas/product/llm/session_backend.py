from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from collections.abc import Sequence

    from pallas.product.llm.session_models import (
        LlmChatRole,
        LlmChatTurn,
        LlmHistorySessionSummary,
        LlmSessionSnapshotTurn,
    )


class LlmSessionMessageBackend(Protocol):
    async def append_message(
        self,
        bot_id: int,
        group_id: int,
        user_id: int,
        role: LlmChatRole,
        content: str,
        *,
        ttl_sec: int,
        window: int,
    ) -> bool: ...

    async def list_user_messages(
        self,
        bot_id: int,
        group_id: int,
        user_id: int,
        *,
        limit: int,
        ttl_sec: int,
    ) -> list[LlmChatTurn]: ...

    async def read_user_compaction_snapshot(
        self,
        bot_id: int,
        group_id: int,
        user_id: int,
        *,
        limit: int,
        ttl_sec: int,
    ) -> list[LlmSessionSnapshotTurn] | None: ...

    async def list_group_ambient(
        self,
        bot_id: int,
        group_id: int,
        *,
        limit: int,
        ttl_sec: int,
    ) -> list[LlmChatTurn]: ...

    async def list_history_sessions(
        self,
        *,
        bot_id: int | None,
        group_id: int | None,
        user_id: int | None,
        limit: int,
    ) -> list[LlmHistorySessionSummary]: ...

    async def delete_summary_message(self, bot_id: int, group_id: int, user_id: int, message_id: str) -> bool: ...

    async def clear_group(self, bot_id: int, group_id: int) -> int: ...

    async def clear_user(self, bot_id: int, group_id: int, user_id: int) -> int: ...

    async def compact_user_with_summary(
        self,
        bot_id: int,
        group_id: int,
        user_id: int,
        summary_content: str,
        *,
        keep_messages: int,
        source_message_ids: Sequence[str] | None = None,
        summary_created_at: int | None = None,
    ) -> bool: ...


_session_backend_cache: dict[str, LlmSessionMessageBackend] = {}


def clear_session_backend_cache() -> None:
    """测试或热切换 db_backend 时清空进程内缓存。"""
    _session_backend_cache.clear()


def resolve_session_backend() -> LlmSessionMessageBackend:
    from pallas.core.foundation.db.runtime import require_supported_db_backend

    backend_name = require_supported_db_backend()
    cached = _session_backend_cache.get(backend_name)
    if cached is not None:
        return cached

    if backend_name == "postgresql":
        from pallas.product.llm.session_store_pg import PgLlmSessionMessageBackend

        instance: LlmSessionMessageBackend = PgLlmSessionMessageBackend()
    elif backend_name == "mongodb":
        from pallas.product.llm.session_store_mongo import MongoLlmSessionMessageBackend

        instance = MongoLlmSessionMessageBackend()
    elif backend_name == "sqlite":
        from pallas.product.llm.session_store_sqlite import SqliteLlmSessionMessageBackend

        instance = SqliteLlmSessionMessageBackend()
    else:
        raise RuntimeError(f"no llm session backend for database backend: {backend_name}")
    _session_backend_cache[backend_name] = instance
    return instance


def session_store_backend_ready() -> bool:
    """当前已支持后端的持久化存储是否就绪。"""
    from pallas.core.foundation.db import runtime_storage_ready
    from pallas.core.foundation.db.repository_pg import is_pg_initialized
    from pallas.core.foundation.db.runtime import require_supported_db_backend

    backend = require_supported_db_backend()
    if backend == "postgresql":
        return is_pg_initialized()
    if backend == "mongodb":
        return runtime_storage_ready("mongodb")
    if backend == "sqlite":
        from pallas.core.foundation.db.sqlite_storage import is_sqlite_initialized

        return is_sqlite_initialized()
    raise RuntimeError(f"no llm storage readiness check for database backend: {backend}")


# 记忆 / 关系便签等产品侧存储共用同一就绪判断。
llm_product_storage_ready = session_store_backend_ready

"""SQLAlchemy session access for LLM storage backends."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from sqlalchemy.ext.asyncio import AsyncSession


@asynccontextmanager
async def get_llm_sql_session(*, read_only: bool = False) -> AsyncGenerator[AsyncSession, None]:
    from pallas.core.foundation.db.runtime import require_supported_db_backend

    backend = require_supported_db_backend()
    if backend == "postgresql":
        from pallas.core.foundation.db.repository_pg import get_session

        async with get_session(read_only=read_only) as session:
            yield session
        return
    if backend == "sqlite":
        from pallas.core.foundation.db.sqlite_storage import get_sqlite_session

        async with get_sqlite_session() as session:
            yield session
        return
    raise RuntimeError(f"LLM SQL storage is not available for database backend: {backend}")

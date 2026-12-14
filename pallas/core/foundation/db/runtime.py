"""数据库后端运行时：统一读取与后端类型判断。"""

from __future__ import annotations

import os

_BACKEND_ALIASES: dict[str, str] = {
    "mongo": "mongodb",
    "mongodb": "mongodb",
    "pg": "postgresql",
    "postgres": "postgresql",
    "postgresql": "postgresql",
}


def normalize_db_backend_name(raw: object, *, default: str = "postgresql") -> str:
    text = str(raw or "").strip().lower()
    if not text:
        return default
    return _BACKEND_ALIASES.get(text, text)


def get_db_backend() -> str:
    """读取当前配置的数据库后端名称，默认为 postgresql（4.0 新装默认）。"""
    try:
        import nonebot

        backend = getattr(nonebot.get_driver().config, "db_backend", None)
        if backend:
            return normalize_db_backend_name(backend)
    except Exception:
        pass
    return normalize_db_backend_name(os.getenv("DB_BACKEND", "postgresql"))


def require_supported_db_backend(backend: str | None = None) -> str:
    """Return a configured backend or fail before callers can route to another store."""
    name = normalize_db_backend_name(backend if backend is not None else get_db_backend())
    if name in {"postgresql", "mongodb"}:
        return name
    if name == "sqlite":
        if normalize_db_backend_name(get_db_backend()) != "sqlite":
            raise RuntimeError("SQLite requires an explicit DB_BACKEND=sqlite configuration")
        from pallas.core.platform.shard.startup_guard import sharding_enabled

        if sharding_enabled():
            raise RuntimeError("SQLite is single-host only and cannot start in shard mode")
        return name
    raise RuntimeError(f"unsupported database backend: {name}")


def is_mongodb_backend(backend: str | None = None) -> bool:
    return normalize_db_backend_name(backend or get_db_backend()) == "mongodb"


def is_postgresql_backend(backend: str | None = None) -> bool:
    return normalize_db_backend_name(backend or get_db_backend()) == "postgresql"

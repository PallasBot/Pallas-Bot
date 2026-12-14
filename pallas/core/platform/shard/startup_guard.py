"""Preflight checks for storage backends incompatible with shard processes."""

from __future__ import annotations


def sharding_enabled() -> bool:
    from pallas.core.foundation.config.repo_settings import apply_repo_settings_to_environ, repo_env_raw_value

    apply_repo_settings_to_environ()
    raw = str(repo_env_raw_value("PALLAS_SHARD_ENABLED") or "").strip().lower()
    role = str(repo_env_raw_value("PALLAS_BOT_ROLE") or "").strip().lower()
    return role in {"hub", "worker"} or (bool(raw) and raw not in {"0", "false", "no", "off"})


def sqlite_sharding_error() -> str | None:
    from pallas.core.foundation.config.repo_settings import apply_repo_settings_to_environ
    from pallas.core.foundation.db.runtime import get_db_backend

    apply_repo_settings_to_environ()
    if get_db_backend() == "sqlite":
        return "SQLite is single-host only and cannot start in shard mode"
    return None

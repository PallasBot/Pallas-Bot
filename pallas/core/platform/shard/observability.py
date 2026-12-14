"""统一运行时可观测性快照。"""

from __future__ import annotations

from typing import Any

from pallas.core.platform.shard.coord_pending import coord_pending_snapshot_sync


def pg_pool_estimate() -> dict[str, Any]:
    from pallas.core.foundation.config.repo_settings import repo_env_raw_value

    def cfg(key: str, default: str) -> int:
        raw = repo_env_raw_value(key)
        try:
            return int(str(raw if raw is not None else default).strip())
        except ValueError:
            return int(default)

    pool_size = cfg("PG_POOL_SIZE", "10")
    max_overflow = cfg("PG_MAX_OVERFLOW", "20")
    per_process_max = pool_size + max_overflow
    recommended_per_process = 32
    peak_warn_threshold = 500
    process_count = 1
    peak = per_process_max * process_count
    warning = None
    if per_process_max > recommended_per_process or peak > peak_warn_threshold:
        warning = (
            f"PG 连接池偏大：单进程最多 {per_process_max}，"
            f"约 {process_count} 进程峰值 {peak}；"
            f"建议单进程 pool+overflow ≤ {recommended_per_process}，"
            "并核对 PostgreSQL max_connections"
        )
    return {
        "pg_pool_size": pool_size,
        "pg_max_overflow": max_overflow,
        "per_process_max": per_process_max,
        "recommended_per_process_max": recommended_per_process,
        "worker_shards": 0,
        "estimated_processes": process_count,
        "estimated_pg_connections_peak": peak,
        "warning": warning,
    }


def log_pg_pool_warning_if_needed() -> None:
    from nonebot import logger

    info = pg_pool_estimate()
    msg = info.get("warning")
    if msg:
        logger.debug(msg)


def aggregate_shard_observability() -> dict[str, Any]:
    from pallas.core.platform.shard.ingress_metrics import ingress_metrics_snapshot
    from pallas.core.platform.shard.repeater_ingress_metrics import repeater_ingress_metrics_snapshot

    ingress = ingress_metrics_snapshot()
    repeater_ingress = repeater_ingress_metrics_snapshot()
    return {
        "sharded": False,
        "ingress_cluster": ingress,
        "ingress_process": ingress,
        "repeater_ingress_cluster": repeater_ingress,
        "repeater_ingress_process": repeater_ingress,
        "coord_pending_live": coord_pending_snapshot_sync(),
        "workers": [],
        "pg_pool": pg_pool_estimate(),
    }

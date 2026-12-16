"""运行时指标统一入口：任务、Token、Provider 请求、RAG 与记忆 RAG 的收集和刷盘。"""

from __future__ import annotations

import importlib
from dataclasses import dataclass, field
from typing import Any

_METRIC_FLUSH_STEPS: tuple[tuple[str, str, str], ...] = (
    ("task", "pallas.product.llm.task_metrics", "flush_stats_sync"),
    ("token", "pallas.product.llm.token_metrics", "flush_stats_sync"),
    ("provider_request", "pallas.product.llm.provider_request_metrics", "flush_provider_request_stats_sync"),
    ("rag", "pallas.product.llm.rag_metrics", "flush_rag_stats_sync"),
    ("memory_rag", "pallas.product.llm.memory_rag_metrics", "flush_memory_rag_stats_sync"),
)

_METRIC_SNAPSHOT_STEPS: tuple[tuple[str, str, str, str], ...] = (
    ("token", "pallas.product.llm.token_metrics", "flush_stats_sync", "llm_token_metrics_snapshot"),
    (
        "provider_request",
        "pallas.product.llm.provider_request_metrics",
        "flush_provider_request_stats_sync",
        "llm_provider_request_metrics_snapshot",
    ),
    ("rag", "pallas.product.llm.rag_metrics", "flush_rag_stats_sync", "llm_rag_metrics_snapshot"),
    (
        "memory_rag",
        "pallas.product.llm.memory_rag_metrics",
        "flush_memory_rag_stats_sync",
        "llm_memory_rag_metrics_snapshot",
    ),
)


@dataclass(slots=True)
class RuntimeMetricsSnapshot:
    task: dict[str, Any] = field(default_factory=dict)
    token: dict[str, Any] = field(default_factory=dict)
    provider_request: dict[str, Any] = field(default_factory=dict)
    rag: dict[str, Any] = field(default_factory=dict)
    memory_rag: dict[str, Any] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)


def flush_runtime_metrics(
    *,
    include_provider_request: bool = True,
    include_memory_rag: bool = True,
) -> dict[str, str]:
    """刷盘全部运行时指标；单步失败不阻断其他步骤，返回错误表。"""
    errors: dict[str, str] = {}
    for key, module_name, func_name in _METRIC_FLUSH_STEPS:
        if key == "provider_request" and not include_provider_request:
            continue
        if key == "memory_rag" and not include_memory_rag:
            continue
        try:
            getattr(importlib.import_module(module_name), func_name)()
        except Exception as exc:  # noqa: BLE001
            errors[key] = str(exc)
    return errors


def collect_runtime_metrics(
    *,
    include_persisted: bool = True,
    flush: bool = False,
    task_snapshot: dict[str, Any] | None = None,
) -> RuntimeMetricsSnapshot:
    """收集各运行时指标快照；可按需先刷盘。task_snapshot 允许调用方复用已取快照。"""
    snapshot = RuntimeMetricsSnapshot()
    try:
        task_mod = importlib.import_module("pallas.product.llm.task_metrics")
        value = task_snapshot if isinstance(task_snapshot, dict) else task_mod.llm_task_metrics_snapshot()
        snapshot.task = dict(value) if isinstance(value, dict) else {}
    except Exception as exc:  # noqa: BLE001
        snapshot.errors["task"] = str(exc)
    for key, module_name, flush_name, snapshot_name in _METRIC_SNAPSHOT_STEPS:
        try:
            mod = importlib.import_module(module_name)
            if flush:
                getattr(mod, flush_name)()
            value = getattr(mod, snapshot_name)(include_persisted=include_persisted)
            setattr(snapshot, key, value if isinstance(value, dict) else {})
        except Exception as exc:  # noqa: BLE001
            snapshot.errors[key] = str(exc)
    return snapshot

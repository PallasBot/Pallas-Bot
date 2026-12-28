from __future__ import annotations

import time
from dataclasses import asdict, dataclass
from typing import Any, Literal

from .model_admin import fetch_local_routing_config

_CACHE_TTL_SEC = 15.0
_local_routing_cache: dict[str, Any] = {}
_local_routing_cache_at = 0.0
_providers_cache: dict[str, Any] = {}
_providers_cache_at = 0.0

HIGH_TIER_TASKS = frozenset({"llm_chat", "drunk"})
# 后台与记忆任务并入低档：调用量大、无需强模型，随低级任务主备一起同步
LOW_TIER_TASKS = frozenset({
    "affect_refine",
    "turn_decision",
    "memory_episode",
    "memory_person_facts",
    "memory_ip_knowledge",
    "memory_graph_extract",
    "memory_graph_hiergraph",
    "memory_session_summary",
    "memory_tool_summary",
    "llm.relationship.affinity",
    "group_jargon",
})


@dataclass(frozen=True)
class TaskRouteSpec:
    task: str
    resolved_model: str | None
    provider_hint: str | None
    source: Literal["config", "ai_health", "explicit", "fallback"]
    fallback_models: tuple[str, ...] = ()


def resolve_submit_task_name(task: str | None, mode: str | None = None) -> str:
    task_name = str(task or "").strip().lower()
    if task_name:
        return task_name
    if str(mode or "normal").strip().lower() == "drunk":
        return "drunk"
    return "llm_chat"


def task_route_tier(task: str) -> str:
    task_name = str(task or "").strip().lower()
    if task_name in HIGH_TIER_TASKS:
        return "high"
    if task_name in LOW_TIER_TASKS:
        return "low"
    return ""


def serialize_task_route(spec: TaskRouteSpec) -> dict[str, Any]:
    payload = asdict(spec)
    payload["fallback_models"] = list(spec.fallback_models)
    return payload


def clear_task_route_cache() -> None:
    global _local_routing_cache_at, _providers_cache_at
    _local_routing_cache.clear()
    _providers_cache.clear()
    _local_routing_cache_at = 0.0
    _providers_cache_at = 0.0


def _mapping_lookup(mapping: Any, task: str) -> str | None:
    if not isinstance(mapping, dict):
        return None
    value = str(mapping.get(task) or "").strip()
    return value or None


def _route_from_local_config(task: str, payload: dict[str, Any]) -> str | None:
    for key in ("task_models", "task_routing", "local_task_models"):
        resolved = _mapping_lookup(payload.get(key), task)
        if resolved:
            return resolved
    fallback = str(payload.get("llm_model") or payload.get("model") or "").strip()
    return fallback or None


async def _cached_local_routing_payload() -> dict[str, Any]:
    global _local_routing_cache_at
    now = time.monotonic()
    if _local_routing_cache and now - _local_routing_cache_at < _CACHE_TTL_SEC:
        return dict(_local_routing_cache)
    try:
        payload = await fetch_local_routing_config(timeout_sec=2.0)
    except Exception:
        payload = {}
    payload = dict(payload) if isinstance(payload, dict) else {}
    _local_routing_cache.clear()
    _local_routing_cache.update(payload)
    _local_routing_cache_at = now
    return payload


async def _cached_providers_payload() -> dict[str, Any]:
    global _providers_cache_at
    now = time.monotonic()
    if _providers_cache and now - _providers_cache_at < _CACHE_TTL_SEC:
        return dict(_providers_cache)
    try:
        from .model_admin import fetch_providers_config

        payload = await fetch_providers_config(timeout_sec=2.0)
    except Exception:
        payload = {}
    payload = dict(payload) if isinstance(payload, dict) else {}
    _providers_cache.clear()
    _providers_cache.update(payload)
    _providers_cache_at = now
    return payload


def _provider_row(providers_payload: dict[str, Any], provider_id: str) -> dict[str, Any] | None:
    rows = providers_payload.get("providers")
    if not isinstance(rows, list):
        return None
    for raw in rows:
        if isinstance(raw, dict) and str(raw.get("id") or "").strip() == provider_id:
            return raw
    return None


def _resolve_provider_task_model(providers_payload: dict[str, Any], provider_id: str, task: str) -> str | None:
    row = _provider_row(providers_payload, provider_id)
    if not row:
        return None
    task_models = row.get("task_models")
    if isinstance(task_models, dict):
        model = str(task_models.get(task) or "").strip()
        if model:
            return model
    if row.get("kind") == "local" and task != "turn_decision":
        from .providers_store import find_provider, load_providers_document, provider_task_model

        doc = load_providers_document()
        stored = find_provider(provider_id, doc=doc)
        if stored:
            scoped = provider_task_model(stored, task, doc=doc)
            if scoped:
                return scoped
    default_model = str(row.get("default_model") or "").strip()
    return default_model or None


def routing_candidate_slots(routing: dict[str, Any], task: str) -> list[tuple[str, str]]:
    """Resolve configured slots before filtering unavailable endpoints.

    WebUI generates tier summaries and a provider chain from the editor. They
    must not resurrect a backup explicitly cleared in that editor.
    Legacy documents without a source retain their original fallback order.
    """
    primary = _mapping_lookup(routing.get("tasks"), task) or ""
    source = str(routing.get("route_source") or "").strip()
    slots: list[tuple[str, str]] = []

    def add(provider: str | None, model: str | None = None) -> None:
        slot = (provider or "", model or "")
        if slot[0] and slot not in slots:
            slots.append(slot)

    add(primary)
    add(
        _mapping_lookup(routing.get("task_backups"), task),
        _mapping_lookup(routing.get("task_backup_models"), task),
    )
    tier = task_route_tier(task)
    if tier and source != "tasks":
        add(
            _mapping_lookup(routing.get("tier_backups"), tier),
            _mapping_lookup(routing.get("tier_backup_models"), tier),
        )
    # Independently configured tasks must not inherit other tasks' providers.
    # Unassigned tasks still use the global chain to select a default.
    chain = routing.get("chain_fallback")
    if (not primary or source not in ("tasks", "tiers")) and isinstance(chain, list):
        for provider in chain:
            add(str(provider or "").strip())
    return slots


def _chain_fallback_models(
    providers_payload: dict[str, Any],
    *,
    task: str,
    primary_provider: str,
    primary_model: str | None = None,
) -> tuple[str, ...]:
    routing = providers_payload.get("routing")
    if not isinstance(routing, dict):
        return ()

    out: list[str] = []
    seen = {str(primary_model or "").strip()}
    for provider_id, override in routing_candidate_slots(routing, task):
        if provider_id == primary_provider and not override:
            continue
        row = _provider_row(providers_payload, provider_id)
        if not row or row.get("enabled", True) is False:
            continue
        model = override or _resolve_provider_task_model(providers_payload, provider_id, task)
        if model and model not in seen:
            seen.add(model)
            out.append(model)
    return tuple(out)


def _fallback_models_from_payload(payload: dict[str, Any], task: str) -> tuple[str, ...]:
    chains = payload.get("task_fallback_chains")
    if isinstance(chains, dict):
        raw = chains.get(task)
        if isinstance(raw, list):
            out = [str(x).strip() for x in raw if str(x).strip()]
            if out:
                return tuple(out)
    fallback = payload.get("task_fallback") or payload.get("llm_model_fallback")
    if isinstance(fallback, dict):
        raw = fallback.get(task) or fallback.get("default")
        if isinstance(raw, list):
            return tuple(str(x).strip() for x in raw if str(x).strip())
        if isinstance(raw, str) and raw.strip():
            return (raw.strip(),)
    return ()


async def resolve_task_route(task: str, *, explicit_model: str | None = None) -> TaskRouteSpec:
    normalized_task = resolve_submit_task_name(task)
    explicit = str(explicit_model or "").strip()
    if explicit:
        return TaskRouteSpec(
            task=normalized_task,
            resolved_model=explicit,
            provider_hint=None,
            source="explicit",
            fallback_models=(),
        )

    from pallas.product.llm.config import get_llm_config
    from pallas.product.llm.providers_store import (
        export_providers_for_api,
        resolve_endpoint_candidates_for_task,
        resolve_endpoint_for_task,
    )

    if normalized_task == "turn_decision":
        candidates = resolve_endpoint_candidates_for_task(normalized_task)
        primary = candidates[0] if candidates else None
        return TaskRouteSpec(
            task=normalized_task,
            resolved_model=primary.model if primary else None,
            provider_hint=primary.provider_id if primary else None,
            source="config",
            fallback_models=tuple(item.model for item in candidates[1:]),
        )

    cfg = get_llm_config()
    endpoint = resolve_endpoint_for_task(normalized_task)
    if endpoint is not None:
        providers_payload = export_providers_for_api()
        chain_fallbacks = _chain_fallback_models(
            providers_payload,
            task=normalized_task,
            primary_provider=endpoint.provider_id,
            primary_model=endpoint.model,
        )
        return TaskRouteSpec(
            task=normalized_task,
            resolved_model=endpoint.model,
            provider_hint=endpoint.provider_id,
            source="config",
            fallback_models=chain_fallbacks,
        )
    model = str(cfg.llm_model or "").strip() or None
    return TaskRouteSpec(
        task=normalized_task,
        resolved_model=model,
        provider_hint="bot_kernel",
        source="config",
        fallback_models=(),
    )


async def resolve_task_route_chain(task: str, *, explicit_model: str | None = None) -> list[TaskRouteSpec]:
    """显式 fallback 链：主模型失败时可依次尝试 fallback_models。"""
    primary = await resolve_task_route(task, explicit_model=explicit_model)
    chain = [primary]
    chain.extend(
        TaskRouteSpec(
            task=primary.task,
            resolved_model=model,
            provider_hint=primary.provider_hint,
            source="fallback",
            fallback_models=(),
        )
        for model in primary.fallback_models
    )
    return chain


_TASK_ROUTING_PREVIEW_TASKS: tuple[str, ...] = (
    "llm_chat",
    "turn_decision",
    "sticker_vision",
)


async def build_task_routing_preview() -> dict[str, Any]:
    preview: dict[str, Any] = {}
    for task in _TASK_ROUTING_PREVIEW_TASKS:
        chain = await resolve_task_route_chain(task)
        preview[task] = {
            "chain": [serialize_task_route(item) for item in chain],
            "primary_model": chain[0].resolved_model if chain else None,
            "fallback_count": max(0, len(chain) - 1),
        }
    return preview

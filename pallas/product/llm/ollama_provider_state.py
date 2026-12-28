"""Independent Ollama configuration associated with an existing local service provider."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from .local_routing_store import load_local_routing_document


def ollama_endpoint_key(base_url: str) -> tuple[str, str, int | None, str]:
    """Recognize equivalent local aliases without performing DNS or contacting the host."""
    try:
        url = urlsplit(base_url if "://" in base_url else f"http://{base_url}")
        port = url.port
    except ValueError:
        return "", base_url, None, ""
    host = (url.hostname or "").lower().rstrip(".")
    if host in {"localhost", "127.0.0.1", "::1"}:
        host = "localhost"
    path = url.path.rstrip("/").removesuffix("/v1").rstrip("/")
    return url.scheme, host, port or (443 if url.scheme == "https" else 80), path


def resolve_ollama_provider(provider_id: str | None, *, doc: dict[str, Any]) -> dict[str, Any] | None:
    rows = doc.get("providers") or []
    if provider_id is None:
        return next((row for row in rows if row.get("kind") == "local" and row.get("enabled", True)), None)
    pid = provider_id.strip()
    matches = [row for row in rows if row.get("id") == pid]
    if len(matches) != 1 or matches[0].get("kind") != "local" or not matches[0].get("enabled", True):
        raise ValueError("未找到唯一且已启用的本地 Ollama 服务商")
    return matches[0]


def shared_ollama_endpoint(row: dict[str, Any], doc: dict[str, Any]) -> bool:
    from .providers_store import resolve_provider_base_url

    key = ollama_endpoint_key(resolve_provider_base_url(row))
    return any(
        other.get("id") != row.get("id")
        and other.get("kind") == "local"
        and other.get("enabled", True)
        and ollama_endpoint_key(resolve_provider_base_url(other)) == key
        for other in doc.get("providers") or []
    )


def legacy_ollama_state() -> dict[str, Any]:
    from .ollama_admin import read_legacy_runtime

    return {"routing": load_local_routing_document(), "runtime": read_legacy_runtime()}


def migrate_legacy_ollama_state(doc: dict[str, Any], *, match_legacy_address: bool = False) -> dict[str, Any]:
    """Before the first write, retain legacy state on the original managed provider only.

    The marker survives provider removal/rename. A newly created provider can never
    resurrect another provider's legacy settings.
    """
    if not doc.get("ollama_state_migrated"):
        row = resolve_ollama_provider(None, doc=doc)
        if row is not None:
            transfer = True
            if match_legacy_address:
                from .model_admin import _resolve_local_ollama_base_url
                from .providers_store import resolve_provider_base_url

                transfer = ollama_endpoint_key(resolve_provider_base_url(row)) == ollama_endpoint_key(
                    _resolve_local_ollama_base_url("")
                )
            if transfer:
                row.setdefault("ollama_state", legacy_ollama_state())
            doc["ollama_state_migrated"] = True
    return doc


def ollama_state_for_provider(row: dict[str, Any], doc: dict[str, Any]) -> dict[str, Any]:
    state = row.get("ollama_state")
    if isinstance(state, dict):
        return state
    legacy_owner = resolve_ollama_provider(None, doc=doc)
    if not doc.get("ollama_state_migrated") and legacy_owner and legacy_owner.get("id") == row.get("id"):
        return legacy_ollama_state()
    return {}


def scoped_local_task_model(state: dict[str, Any], task: str) -> str:
    routing = state.get("routing") or {}
    if routing.get("local_multi_model_enabled"):
        model = str((routing.get("task_models") or {}).get(task) or "").strip()
        if model:
            return model
    return str(routing.get("llm_model") or "").strip()


def scoped_num_gpu(provider_id: str, base_url: str) -> int | None:
    """Apply GPU setting only to the correct provider and matching native endpoint."""
    from .providers_store import _load_providers_document_readonly, find_provider, resolve_provider_base_url

    if not provider_id:
        return None
    doc = _load_providers_document_readonly()
    row = find_provider(provider_id, doc=doc)
    if (
        not row
        or row.get("kind") != "local"
        or (ollama_endpoint_key(resolve_provider_base_url(row)) != ollama_endpoint_key(base_url))
    ):
        return None
    value = (ollama_state_for_provider(row, doc).get("runtime") or {}).get("num_gpu")
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None

"""Bot 侧 LLM Provider 事实源（取代 AI providers.toml 作为聊天配置）。"""

from __future__ import annotations

import json
import os
import re
import stat
import threading
from dataclasses import dataclass
from pathlib import Path  # noqa: TC003
from typing import Any
from uuid import uuid4

from nonebot import logger

from pallas.core.foundation.fs_lock import interprocess_file_lock
from pallas.core.foundation.paths import DATA_ROOT, PROJECT_ROOT
from pallas.core.foundation.secret_file import write_private_bytes
from pallas.product.llm.provider_client import mask_api_key_hint

_LOCK = threading.RLock()
_DOC_CACHE: dict[str, Any] | None = None
# hub 写入后 worker 靠磁盘 revision 失效缓存（同 repo_settings）
_DOC_CACHE_REV: tuple[int, int] | None = None

DEFAULT_LOCAL_BASE_URL = "http://127.0.0.1:11434"
PROVIDERS_FILENAME = "llm_providers.json"


def providers_store_path() -> Path:
    return DATA_ROOT / "pallas_config" / PROVIDERS_FILENAME


def providers_store_disk_revision() -> tuple[int, int] | None:
    """返回 (mtime_ns, size)；文件不存在则为 None。"""
    path = providers_store_path()
    try:
        st = path.stat()
    except (OSError, ValueError):
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    return (int(st.st_mtime_ns), int(st.st_size))


def clear_providers_store_cache() -> None:
    global _DOC_CACHE, _DOC_CACHE_REV
    with _LOCK:
        _DOC_CACHE = None
        _DOC_CACHE_REV = None


def write_provider_document(path: Path, doc: dict[str, Any]) -> None:
    data = (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode()
    write_private_bytes(path, data, overwrite=True)


def _save_provider_document(doc: dict[str, Any], message: str, *values: str) -> dict[str, Any]:
    global _DOC_CACHE, _DOC_CACHE_REV
    from pallas.product.llm.token_cost import normalize_cost_currency

    default_currency = normalize_cost_currency((doc.get("routing") or {}).get("cost_currency"))
    for row in doc.get("providers") or []:
        if float(row.get("daily_cost_cap") or 0) > 0 and any(
            normalize_cost_currency(model.get("pricing_currency")) not in ("", default_currency)
            for model in row.get("models") or []
        ):
            raise ValueError(f"服务商 {row['id']} 已设置全局币种费用上限，请先调整其预算或统一模型币种")
    path = providers_store_path()
    try:
        write_provider_document(path, doc)
    except Exception:
        from .model_admin import LlmConfigSaveError

        raise LlmConfigSaveError(
            write_state="unknown",
            saved_steps=[],
            failed_step="providers_write",
        ) from None
    try:
        with _LOCK:
            _DOC_CACHE = json.loads(json.dumps(doc))
            _DOC_CACHE_REV = providers_store_disk_revision()
        logger.info(message, *values, path)
        return export_providers_for_api(doc=doc)
    except Exception:
        from .model_admin import LlmConfigSaveError

        raise LlmConfigSaveError(
            write_state="written",
            saved_steps=["providers"],
            failed_step="providers_store_response",
        ) from None


def _empty_document() -> dict[str, Any]:
    return {
        "providers": [],
        "routing": {
            "chain_fallback": [],
            "tasks": {},
            "tier_backups": {},
            "tier_backup_models": {},
            "task_backups": {},
            "task_backup_models": {},
            "cost_currency": "",
        },
    }


def _looks_like_inline_api_key(value: str) -> bool:
    text = value.strip()
    if not text:
        return False
    if text.startswith(("sk-", "Bearer ")):
        return True
    if re.fullmatch(r"[A-Z][A-Z0-9_]*", text):
        return False
    return len(text) >= 24


def _normalize_api_keys(raw: dict[str, Any]) -> list[str]:
    keys: list[str] = []
    seen: set[str] = set()
    raw_keys = raw.get("api_keys")
    if isinstance(raw_keys, list):
        for item in raw_keys:
            key = str(item or "").strip()
            if key and key not in seen:
                keys.append(key)
                seen.add(key)
    single = str(raw.get("api_key") or "").strip()
    if single and single not in seen:
        keys.insert(0, single)
    return keys


def _provider_api_key_set(raw: dict[str, Any]) -> bool:
    if _normalize_api_keys(raw):
        return True
    env_name = str(raw.get("api_key_env") or "").strip()
    if env_name and not _looks_like_inline_api_key(env_name):
        return bool(str(os.environ.get(env_name) or "").strip())
    return False


def resolve_provider_api_key(raw: dict[str, Any]) -> str:
    keys = resolve_provider_api_keys(raw)
    return keys[0] if keys else ""


def resolve_provider_api_keys(raw: dict[str, Any]) -> list[str]:
    """有序密钥列表：第 0 项为主用，其后为同 Provider 备用。"""
    keys = _normalize_api_keys(raw)
    if keys:
        return list(keys)
    env_name = str(raw.get("api_key_env") or "").strip()
    if env_name and not _looks_like_inline_api_key(env_name):
        value = str(os.environ.get(env_name) or "").strip()
        return [value] if value else []
    if env_name and _looks_like_inline_api_key(env_name):
        return [env_name]
    return []


PROVIDER_CAPABILITIES = ("text", "image", "audio", "video")
PROVIDER_MODEL_EFFORTS = (
    "enable",
    "disable",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
)
PROVIDER_REQUEST_METHODS = ("chat_completions", "responses", "anthropic_messages", "ollama_chat")
DEFAULT_REQUEST_METHOD = "chat_completions"


def _normalize_capabilities(raw: dict[str, Any]) -> list[str]:
    allowed = set(PROVIDER_CAPABILITIES)
    out: list[str] = []
    seen: set[str] = set()
    value = raw.get("capabilities")
    if not isinstance(value, list):
        return out
    for item in value:
        cap = str(item or "").strip().lower()
        if cap in allowed and cap not in seen:
            out.append(cap)
            seen.add(cap)
    return out


def _normalize_model_effort(raw: dict[str, Any]) -> str:
    value = str(raw.get("model_effort") or "").strip().lower()
    if value in PROVIDER_MODEL_EFFORTS:
        return value
    return ""


def _registered_model(row: dict[str, Any] | None, model: str = "") -> dict[str, Any] | None:
    if not isinstance(row, dict) or not model:
        return None
    models = row.get("models")
    if not isinstance(models, list):
        return None
    for item in models:
        if isinstance(item, dict) and str(item.get("name") or "").strip() == model:
            return item
    return None


def _normalize_request_method(raw: dict[str, Any]) -> str:
    value = str(raw.get("request_method") or "").strip().lower()
    if value in PROVIDER_REQUEST_METHODS:
        return value
    return DEFAULT_REQUEST_METHOD


def provider_capabilities(row: dict[str, Any] | None, model: str = "") -> list[str]:
    if not isinstance(row, dict):
        return []
    model_row = _registered_model(row, str(model or "").strip())
    if model_row is not None:
        capabilities = _normalize_capabilities(model_row)
        if capabilities:
            return capabilities
    return _normalize_capabilities(row)


def provider_supports_capability(row: dict[str, Any] | None, capability: str) -> bool:
    """能力列表为空视为遗留配置：不限制；显式声明后才按白名单判断。"""
    cap = str(capability or "").strip().lower()
    if not cap:
        return False
    caps = provider_capabilities(row)
    if not caps:
        return True
    return cap in caps


def provider_allows_native_vision(row: dict[str, Any] | None, model: str = "") -> bool:
    """仅当显式声明 image 时走原生多模态；未配置能力则不默认看图。"""
    return "image" in provider_capabilities(row, model)


def provider_needs_vision_text_fallback(row: dict[str, Any] | None, model: str = "") -> bool:
    """含图且未声明 image 时，转成文字描述/占位。"""
    return not provider_allows_native_vision(row, model)


def provider_model_effort(row: dict[str, Any] | None, model: str = "") -> str:
    if not isinstance(row, dict):
        return ""
    model_row = _registered_model(row, str(model or "").strip())
    if model_row is not None:
        effort = _normalize_model_effort(model_row)
        if effort:
            return effort
    return _normalize_model_effort(row)


def provider_model_reasoning_effort_none_on_disable(row: dict[str, Any] | None, model: str = "") -> bool:
    """仅精确匹配当前注册模型；不继承 Provider 默认，也不做模糊匹配。"""
    model_row = _registered_model(row, str(model or "").strip())
    return bool(model_row and model_row.get("reasoning_effort_none_on_disable") is True)


def _normalize_reasoning_effort_none_on_disable(source: dict[str, Any]) -> bool:
    if "reasoning_effort_none_on_disable" not in source:
        return False
    value = source.get("reasoning_effort_none_on_disable")
    if not isinstance(value, bool):
        raise ValueError("reasoning_effort_none_on_disable must be a boolean")
    return value


def provider_request_method(row: dict[str, Any] | None) -> str:
    if not isinstance(row, dict):
        return DEFAULT_REQUEST_METHOD
    kind = str(row.get("kind") or "").strip().lower()
    method = _normalize_request_method(row)
    if kind == "local" and method != "ollama_chat":
        return DEFAULT_REQUEST_METHOD
    return method


def resolve_provider_base_url(raw: dict[str, Any]) -> str:
    url = str(raw.get("base_url") or "").strip()
    if url:
        return url
    kind = str(raw.get("kind") or "").strip().lower()
    if kind == "local" or str(raw.get("id") or "").strip().lower() == "local":
        return DEFAULT_LOCAL_BASE_URL
    return ""


def _normalize_registered_models(
    raw: dict[str, Any],
    *,
    default_model: str,
    task_models: dict[str, str],
    model_pricing: dict[str, dict[str, float]],
    existing_models: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    models_raw = raw.get("models")
    has_registered_models = isinstance(models_raw, list)
    rows = models_raw if has_registered_models else []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    existing_by_name = {
        str(item.get("name") or "").strip(): item
        for item in existing_models or []
        if isinstance(item, dict) and str(item.get("name") or "").strip()
    }

    def add(name_raw: object, source: dict[str, Any] | None = None) -> None:
        name = str(name_raw or "").strip()
        if not name or name in seen:
            return
        seen.add(name)
        source = source or {}
        rules = source.get("pricing_rules") if isinstance(source.get("pricing_rules"), list) else []
        normalized_rules = [dict(rule) for rule in rules if isinstance(rule, dict)]
        if not normalized_rules and name in model_pricing:
            normalized_rules = [{"id": f"legacy-{len(out) + 1}", "kind": "token", **model_pricing[name]}]
        if "reasoning_effort_none_on_disable" in source:
            none_on_disable = _normalize_reasoning_effort_none_on_disable(source)
        else:
            previous = existing_by_name.get(name)
            none_on_disable = bool(previous and previous.get("reasoning_effort_none_on_disable") is True)
        from pallas.product.llm.token_cost import normalize_cost_currency

        previous = existing_by_name.get(name, {})
        pricing_currency = normalize_cost_currency(source.get("pricing_currency", previous.get("pricing_currency")))
        out.append({
            "pricing_currency": pricing_currency,
            "model_id": str(source.get("model_id") or f"model-{len(out) + 1}").strip(),
            "name": name,
            "is_default": bool(source.get("is_default")) or name == default_model,
            "capabilities": _normalize_capabilities(source),
            "model_effort": _normalize_model_effort(source),
            "reasoning_effort_none_on_disable": none_on_disable,
            "pricing_rules": normalized_rules,
        })

    for row in rows:
        if isinstance(row, dict):
            add(row.get("name"), row)
    # 默认模型始终进注册列表；add 内按名称去重，已注册则跳过
    add(default_model)
    if not has_registered_models:
        add(default_model)
        for name in task_models.values():
            add(name)
        for name in model_pricing:
            add(name)
    return out


def _normalize_provider_row(
    raw: dict[str, Any], existing: dict[str, Any] | None = None, *, from_disk: bool = False
) -> dict[str, Any] | None:
    pid = str(raw.get("id") or "").strip()
    if not pid:
        return None
    kind = str(raw.get("kind") or "remote").strip().lower() or "remote"
    api_keys = _normalize_api_keys(raw)
    api_key_env = str(raw.get("api_key_env") or "").strip()
    if not api_keys and api_key_env and _looks_like_inline_api_key(api_key_env):
        api_keys = [api_key_env]
        api_key_env = ""
    # 入参无可用密钥时默认保留已有。显式清空须 clear_api_keys=true
    # （WebUI PUT 经 Pydantic 常注入 api_keys=[]，否则会误擦密钥）。
    clear_api_keys = bool(raw.get("clear_api_keys"))
    if not api_keys and not api_key_env and existing and not clear_api_keys:
        prev_keys = _normalize_api_keys(existing)
        prev_env = str(existing.get("api_key_env") or "").strip()
        if prev_keys:
            api_keys = prev_keys
        elif prev_env:
            api_key_env = prev_env
    api_key = api_keys[0] if api_keys else ""
    task_models_raw = raw.get("task_models")
    if not isinstance(task_models_raw, dict):
        task_models_raw = raw.get("models")
    task_models: dict[str, str] = {}
    if isinstance(task_models_raw, dict):
        for key, value in task_models_raw.items():
            task = str(key or "").strip()
            model = str(value or "").strip()
            if task and model:
                task_models[task] = model
    capabilities = _normalize_capabilities(raw)
    if "capabilities" not in raw and existing:
        capabilities = _normalize_capabilities(existing)
    model_effort = _normalize_model_effort(raw)
    if "model_effort" not in raw and existing:
        model_effort = _normalize_model_effort(existing)
    request_method = _normalize_request_method(raw)
    if "request_method" not in raw and existing:
        request_method = _normalize_request_method(existing)
    if kind == "local" and request_method != "ollama_chat":
        request_method = DEFAULT_REQUEST_METHOD
    from pallas.product.llm.token_cost import normalize_model_pricing

    if "model_pricing" in raw:
        model_pricing = normalize_model_pricing(raw.get("model_pricing"))
    elif existing and isinstance(existing.get("model_pricing"), dict):
        model_pricing = normalize_model_pricing(existing.get("model_pricing"))
    else:
        model_pricing = {}
    default_model = str(raw.get("default_model") or "").strip()
    existing_models = existing.get("models") if existing and isinstance(existing.get("models"), list) else None
    models = _normalize_registered_models(
        raw,
        default_model=default_model,
        task_models=task_models,
        model_pricing=model_pricing,
        existing_models=existing_models,
    )
    for model in models:
        if model["is_default"]:
            default_model = model["name"]
            break
    for model in models:
        for rule in model["pricing_rules"]:
            if str(rule.get("kind") or "") == "token":
                normalized = normalize_model_pricing({model["name"]: rule})
                if normalized:
                    model_pricing[model["name"]] = normalized[model["name"]]
    output = {
        "id": pid,
        "kind": kind,
        "base_url": str(raw.get("base_url") or "").strip(),
        "api_key": api_key,
        "api_keys": api_keys,
        "api_key_env": api_key_env,
        "default_model": default_model,
        "models": models,
        "enabled": bool(raw.get("enabled", True)),
        "task_models": task_models,
        "capabilities": capabilities,
        "model_effort": model_effort,
        "request_method": request_method,
        "model_pricing": model_pricing,
        "daily_tokens_cap": int(raw.get("daily_tokens_cap", (existing or {}).get("daily_tokens_cap")) or 0),
        "daily_cost_cap": float(raw.get("daily_cost_cap", (existing or {}).get("daily_cost_cap")) or 0.0),
    }
    if kind == "local":
        from .ollama_provider_state import ollama_endpoint_key

        previous = raw if from_disk else existing
        if (
            previous
            and previous.get("kind") == "local"
            and (
                ollama_endpoint_key(resolve_provider_base_url(previous))
                == ollama_endpoint_key(resolve_provider_base_url(output))
            )
        ):
            state = previous.get("ollama_state")
            if isinstance(state, dict):
                output["ollama_state"] = json.loads(json.dumps(state))
            if previous.get("ollama_generation"):
                output["ollama_generation"] = previous["ollama_generation"]
        if not from_disk and not output.get("ollama_generation"):
            output["ollama_generation"] = uuid4().hex
    return output


def _normalize_tier_str_map(raw: object) -> dict[str, str]:
    out: dict[str, str] = {}
    if not isinstance(raw, dict):
        return out
    for key in ("high", "low"):
        value = str(raw.get(key) or "").strip()
        if value:
            out[key] = value
    return out


def _normalize_task_str_map(raw: object) -> dict[str, str]:
    out: dict[str, str] = {}
    if not isinstance(raw, dict):
        return out
    for key, value in raw.items():
        task = str(key or "").strip()
        item = str(value or "").strip()
        if task and item:
            out[task] = item
    return out


def _merge_routing_tier_maps(
    routing_out: dict[str, Any],
    routing_raw: dict[str, Any],
    *,
    existing: dict[str, Any] | None,
    field: str,
) -> None:
    """显式字段优先；请求未带时保留已落盘值，避免其它页保存冲掉。"""
    if field in routing_raw:
        routing_out[field] = _normalize_tier_str_map(routing_raw.get(field))
        return
    if not existing:
        return
    prev_routing = existing.get("routing") if isinstance(existing.get("routing"), dict) else {}
    if isinstance(prev_routing, dict) and field in prev_routing:
        routing_out[field] = _normalize_tier_str_map(prev_routing.get(field))


def _merge_routing_task_maps(
    routing_out: dict[str, Any],
    routing_raw: dict[str, Any],
    *,
    existing: dict[str, Any] | None,
    field: str,
) -> None:
    if field in routing_raw:
        routing_out[field] = _normalize_task_str_map(routing_raw.get(field))
        return
    if not existing:
        return
    prev_routing = existing.get("routing") if isinstance(existing.get("routing"), dict) else {}
    if isinstance(prev_routing, dict) and field in prev_routing:
        routing_out[field] = _normalize_task_str_map(prev_routing.get(field))


def _merge_route_source(
    routing_out: dict[str, Any],
    routing_raw: dict[str, Any],
    *,
    existing: dict[str, Any] | None,
) -> None:
    if "route_source" in routing_raw:
        raw = str(routing_raw.get("route_source") or "").strip().lower()
        if raw in ("tiers", "tasks"):
            routing_out["route_source"] = raw
        return
    if not existing:
        return
    prev_routing = existing.get("routing") if isinstance(existing.get("routing"), dict) else {}
    if isinstance(prev_routing, dict):
        raw = str(prev_routing.get("route_source") or "").strip().lower()
        if raw in ("tiers", "tasks"):
            routing_out["route_source"] = raw


def _normalize_document(raw: dict[str, Any], *, existing: dict[str, Any] | None = None) -> dict[str, Any]:
    existing_by_id: dict[str, dict[str, Any]] = {}
    if existing:
        for row in existing.get("providers") or []:
            if isinstance(row, dict) and str(row.get("id") or "").strip():
                existing_by_id[str(row["id"]).strip()] = row
    providers: list[dict[str, Any]] = []
    for item in raw.get("providers") or []:
        if not isinstance(item, dict):
            continue
        pid = str(item.get("id") or "").strip()
        normalized = _normalize_provider_row(item, existing_by_id.get(pid), from_disk=existing is None)
        if normalized:
            providers.append(normalized)
    routing_raw = raw.get("routing") if isinstance(raw.get("routing"), dict) else {}
    chain = routing_raw.get("chain_fallback")
    if not isinstance(chain, list):
        chain = []
    tasks_raw = routing_raw.get("tasks")
    tasks: dict[str, str] = {}
    if isinstance(tasks_raw, dict):
        for key, value in tasks_raw.items():
            task = str(key or "").strip()
            provider_id = str(value or "").strip()
            if task and provider_id:
                tasks[task] = provider_id
    # tier_*：高低档兜底；task_*：全任务覆盖（并存时运行时以 task_* 为准）
    routing_out: dict[str, Any] = {
        "chain_fallback": [str(item).strip() for item in chain if str(item).strip()],
        "tasks": tasks,
    }
    _merge_routing_tier_maps(routing_out, routing_raw, existing=existing, field="tier_backups")
    _merge_routing_tier_maps(routing_out, routing_raw, existing=existing, field="tier_backup_models")
    _merge_routing_task_maps(routing_out, routing_raw, existing=existing, field="task_backups")
    _merge_routing_task_maps(routing_out, routing_raw, existing=existing, field="task_backup_models")
    _merge_route_source(routing_out, routing_raw, existing=existing)
    from pallas.product.llm.token_cost import normalize_cost_currency

    if "cost_currency" in routing_raw:
        routing_out["cost_currency"] = normalize_cost_currency(routing_raw.get("cost_currency"))
    elif existing:
        prev_routing = existing.get("routing") if isinstance(existing.get("routing"), dict) else {}
        if isinstance(prev_routing, dict) and "cost_currency" in prev_routing:
            routing_out["cost_currency"] = normalize_cost_currency(prev_routing.get("cost_currency"))
        else:
            routing_out["cost_currency"] = ""
    else:
        routing_out["cost_currency"] = ""
    return {
        "providers": providers,
        "routing": routing_out,
        **(
            {"ollama_state_migrated": True}
            if (existing if existing is not None else raw).get("ollama_state_migrated")
            else {}
        ),
    }


def _read_ai_providers_toml() -> dict[str, Any] | None:
    try:
        import tomllib
    except ModuleNotFoundError:
        import tomli as tomllib  # type: ignore[no-redef]

    from pallas.console.cli.ai_ops import resolve_ai_repo_root

    roots: list[Path] = []
    ai_root = resolve_ai_repo_root()
    if ai_root is not None:
        roots.append(ai_root)
    sibling = (PROJECT_ROOT.parent / "Pallas-Bot-AI").resolve()
    if sibling not in roots:
        roots.append(sibling)
    for root in roots:
        path = root / "config" / "providers.toml"
        if not path.is_file():
            continue
        try:
            with path.open("rb") as handle:
                data = tomllib.load(handle)
        except Exception:
            logger.exception("AI providers.toml import failed for path [{}]", path)
            continue
        if not isinstance(data, dict):
            continue
        logger.info("imported llm providers from {}", path)
        return data
    return None


def _ensure_seeded_document() -> dict[str, Any]:
    path = providers_store_path()
    if path.is_file():
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            logger.exception("LLM providers store could not be read from path [{}]", path)
            return _empty_document()
        if isinstance(payload, dict):
            return _normalize_document(payload)
        return _empty_document()
    imported = _read_ai_providers_toml()
    if imported is None:
        return _empty_document()
    doc = _normalize_document(imported)
    try:
        write_provider_document(path, doc)
        logger.info("Bot LLM providers store was seeded at path [{}]", path)
    except Exception:
        logger.exception("LLM providers store seeding failed for path [{}]", path)
    return doc


def _load_providers_document_readonly(*, refresh: bool = False) -> dict[str, Any]:
    global _DOC_CACHE, _DOC_CACHE_REV
    with _LOCK:
        rev = providers_store_disk_revision()
        if _DOC_CACHE is not None and not refresh and _DOC_CACHE_REV == rev:
            return _DOC_CACHE
        with interprocess_file_lock(providers_store_path().with_suffix(".lock")):
            _DOC_CACHE = _ensure_seeded_document()
            _DOC_CACHE_REV = providers_store_disk_revision()
        return _DOC_CACHE


def load_providers_document(*, refresh: bool = False) -> dict[str, Any]:
    return json.loads(json.dumps(_load_providers_document_readonly(refresh=refresh)))


def save_providers_document(document: dict[str, Any]) -> dict[str, Any]:
    from .ollama_provider_state import migrate_legacy_ollama_state

    with _LOCK, interprocess_file_lock(providers_store_path().with_suffix(".lock")):
        raw_document = document if isinstance(document, dict) else {}
        existing = migrate_legacy_ollama_state(_ensure_seeded_document())
        existing_ids = {
            str(row.get("id") or "").strip()
            for row in existing.get("providers") or []
            if isinstance(row, dict) and str(row.get("id") or "").strip()
        }
        for row in raw_document.get("providers") or []:
            pid = str(row.get("id") or "").strip() if isinstance(row, dict) else ""
            if len(pid) > 64 and pid not in existing_ids:
                raise ValueError("provider id must not exceed 64 characters")
        normalized = _normalize_document(raw_document, existing=existing)
        return _save_provider_document(
            migrate_legacy_ollama_state(normalized, match_legacy_address=True), "LLM providers were saved to file [{}]"
        )


def upsert_provider_row(provider: dict[str, Any]) -> dict[str, Any]:
    """只更新单个提供方；其余行原样保留（避免整表 PUT 误擦其他密钥）。"""
    from .ollama_provider_state import migrate_legacy_ollama_state

    with _LOCK, interprocess_file_lock(providers_store_path().with_suffix(".lock")):
        if not isinstance(provider, dict):
            raise ValueError("provider must be an object")
        pid = str(provider.get("id") or "").strip()
        if not pid:
            raise ValueError("provider id is required")
        existing = migrate_legacy_ollama_state(_ensure_seeded_document())
        existing_rows = [row for row in (existing.get("providers") or []) if isinstance(row, dict)]
        existing_by_id = {
            str(row.get("id") or "").strip(): row for row in existing_rows if str(row.get("id") or "").strip()
        }
        if len(pid) > 64 and pid not in existing_by_id:
            raise ValueError("provider id must not exceed 64 characters")
        normalized = _normalize_provider_row(provider, existing_by_id.get(pid))
        if normalized is None:
            raise ValueError("invalid provider")
        next_rows: list[dict[str, Any]] = []
        replaced = False
        for row in existing_rows:
            rid = str(row.get("id") or "").strip()
            if rid == pid:
                next_rows.append(normalized)
                replaced = True
            else:
                # 其他提供方整行拷贝，不重跑密钥归一化，杜绝连带清空
                next_rows.append(json.loads(json.dumps(row)))
        if not replaced:
            next_rows.append(normalized)
        routing = existing.get("routing") if isinstance(existing.get("routing"), dict) else {}
        doc = {
            "providers": next_rows,
            **({"ollama_state_migrated": True} if existing.get("ollama_state_migrated") else {}),
            "routing": {
                "chain_fallback": list(routing.get("chain_fallback") or []),
                "tasks": dict(routing.get("tasks") or {}),
                "tier_backups": dict(routing.get("tier_backups") or {}),
                "tier_backup_models": dict(routing.get("tier_backup_models") or {}),
                "task_backups": dict(routing.get("task_backups") or {}),
                "task_backup_models": dict(routing.get("task_backup_models") or {}),
                "route_source": str(routing.get("route_source") or ""),
                "cost_currency": str(routing.get("cost_currency") or ""),
            },
        }
        return _save_provider_document(
            migrate_legacy_ollama_state(doc, match_legacy_address=True),
            "LLM provider [{}] was upserted in file [{}]",
            pid,
        )


def rename_provider_row(old_id: str, new_id: str) -> dict[str, Any]:
    """改提供方 ID：整行改 id，并把 routing 内引用同步到新 ID。

    其余行与密钥原样保留；model 名（task_models / *_backup_models）不涉及提供方 ID，不动。
    """
    from .ollama_provider_state import migrate_legacy_ollama_state

    with _LOCK, interprocess_file_lock(providers_store_path().with_suffix(".lock")):
        old = str(old_id or "").strip()
        new = str(new_id or "").strip()
        if not old or not new:
            raise ValueError("provider id is required")
        if len(new) > 64:
            raise ValueError("provider id must not exceed 64 characters")
        existing = migrate_legacy_ollama_state(_ensure_seeded_document())
        rows = [row for row in (existing.get("providers") or []) if isinstance(row, dict)]
        index_by_id = {str(row.get("id") or "").strip(): i for i, row in enumerate(rows)}
        if old not in index_by_id:
            raise ValueError(f"provider not found: {old}")
        if new in index_by_id:
            raise ValueError(f"provider id already exists: {new}")
        idx = index_by_id[old]
        row = json.loads(json.dumps(rows[idx]))
        row["id"] = new
        next_rows = [*rows[:idx], row, *rows[idx + 1 :]]
        routing = existing.get("routing") if isinstance(existing.get("routing"), dict) else {}

        def remap(mapping: Any) -> dict[str, Any]:
            out: dict[str, Any] = {}
            if isinstance(mapping, dict):
                for key, value in mapping.items():
                    out[str(key)] = new if str(value or "").strip() == old else value
            return out

        doc = {
            "providers": next_rows,
            **({"ollama_state_migrated": True} if existing.get("ollama_state_migrated") else {}),
            "routing": {
                "chain_fallback": [
                    new if str(item or "").strip() == old else item
                    for item in (
                        routing.get("chain_fallback") if isinstance(routing.get("chain_fallback"), list) else []
                    )
                ],
                "tasks": remap(routing.get("tasks")),
                "tier_backups": remap(routing.get("tier_backups")),
                "tier_backup_models": dict(routing.get("tier_backup_models") or {}),
                "task_backups": remap(routing.get("task_backups")),
                "task_backup_models": dict(routing.get("task_backup_models") or {}),
                "route_source": str(routing.get("route_source") or ""),
                "cost_currency": str(routing.get("cost_currency") or ""),
            },
        }
        return _save_provider_document(
            migrate_legacy_ollama_state(doc, match_legacy_address=True),
            "LLM provider [{}] was renamed to [{}] in file [{}]",
            old,
            new,
        )


def save_ollama_provider_state(
    provider_id: str,
    base_url: str,
    *,
    generation: str | None,
    routing: dict[str, Any] | None = None,
    runtime: dict[str, Any] | None = None,
    expected_model: str | None = None,
) -> str:
    """Merge only the selected provider's private state into the current document."""
    from .ollama_provider_state import migrate_legacy_ollama_state, resolve_ollama_provider

    with _LOCK, interprocess_file_lock(providers_store_path().with_suffix(".lock")):
        doc = _ensure_seeded_document()
        row = resolve_ollama_provider(provider_id, doc=doc)
        if row is None or resolve_provider_base_url(row) != base_url or row.get("ollama_generation") != generation:
            raise ValueError("Ollama 服务商已变更，请刷新后重试")
        migrate_legacy_ollama_state(doc)
        if generation is None:
            row["ollama_generation"] = uuid4().hex
        state = row.get("ollama_state") or {}
        if expected_model is not None:
            current = (state.get("routing") or {}).get("llm_model") or row.get("default_model")
            if current != expected_model:
                raise ValueError("Ollama 模型已变更，请刷新后重试")
        if routing is not None:
            state["routing"] = routing
        if runtime is not None:
            state["runtime"] = {**(state.get("runtime") or {}), **runtime}
        row["ollama_state"] = state
        _save_provider_document(doc, "Ollama provider [{}] state was saved to file [{}]", provider_id)
        return row["ollama_generation"]


def export_providers_for_api(*, doc: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = doc if isinstance(doc, dict) else load_providers_document()
    providers: list[dict[str, Any]] = []
    for raw in payload.get("providers") or []:
        if not isinstance(raw, dict):
            continue
        api_key_env = str(raw.get("api_key_env") or "").strip()
        if _looks_like_inline_api_key(api_key_env):
            api_key_env = ""
        api_keys = _normalize_api_keys(raw)
        providers.append({
            "id": str(raw.get("id") or "").strip(),
            "kind": str(raw.get("kind") or "remote").strip().lower(),
            "base_url": str(raw.get("base_url") or "").strip(),
            "api_key_env": api_key_env,
            "api_key_set": _provider_api_key_set(raw),
            # 读取配置不回传历史密钥；空 key 保存时会保留落盘值。
            "api_key": "",
            "api_keys": [],
            "api_key_hints": [mask_api_key_hint(key) for key in api_keys],
            "api_keys_count": len(api_keys),
            "default_model": str(raw.get("default_model") or "").strip(),
            "models": list(raw.get("models") or []),
            "enabled": bool(raw.get("enabled", True)),
            "task_models": dict(raw.get("task_models") or {}),
            "capabilities": _normalize_capabilities(raw),
            "model_effort": _normalize_model_effort(raw),
            "request_method": provider_request_method(raw),
            "model_pricing": dict(raw.get("model_pricing") or {}),
            "daily_tokens_cap": int(raw.get("daily_tokens_cap") or 0),
            "daily_cost_cap": float(raw.get("daily_cost_cap") or 0.0),
        })
    path = providers_store_path()
    routing = payload.get("routing") if isinstance(payload.get("routing"), dict) else {}
    return {
        "supports_model_pricing_currency": True,
        "providers": providers,
        "routing": routing
        or {
            "chain_fallback": [],
            "tasks": {},
            "tier_backups": {},
            "tier_backup_models": {},
            "task_backups": {},
            "task_backup_models": {},
            "cost_currency": "",
        },
        "providers_file": str(path),
        "file_exists": path.is_file(),
    }


def find_provider(
    provider_id: str,
    *,
    doc: dict[str, Any] | None = None,
    include_disabled: bool = False,
) -> dict[str, Any] | None:
    """按 id 查找提供方。默认跳过已禁用（路由用）；连通探测可 include_disabled=True。"""
    pid = str(provider_id or "").strip()
    if not pid:
        return None
    payload = doc if isinstance(doc, dict) else load_providers_document()
    for row in payload.get("providers") or []:
        if isinstance(row, dict) and str(row.get("id") or "").strip() == pid:
            if not include_disabled and row.get("enabled", True) is False:
                return None
            return row
    return None


def provider_task_model(row: dict[str, Any], task: str, *, doc: dict[str, Any] | None = None) -> str:
    task_name = str(task or "").strip()
    models = row.get("task_models") if isinstance(row.get("task_models"), dict) else {}
    if task_name and isinstance(models, dict):
        model = str(models.get(task_name) or "").strip()
        if model:
            return model
    if row.get("kind") == "local" and task_name != "turn_decision":
        from .ollama_provider_state import ollama_state_for_provider, scoped_local_task_model

        payload = doc if doc is not None else _load_providers_document_readonly()
        stored = find_provider(str(row.get("id") or ""), doc=payload)
        if stored is not None:
            scoped = scoped_local_task_model(ollama_state_for_provider(stored, payload), task_name)
            if scoped:
                return scoped
    return str(row.get("default_model") or "").strip()


@dataclass(frozen=True, slots=True)
class ResolvedLlmEndpoint:
    provider_id: str
    base_url: str
    api_key: str
    model: str
    kind: str = "remote"
    capabilities: tuple[str, ...] = ()
    model_effort: str = ""
    request_method: str = DEFAULT_REQUEST_METHOD
    api_keys: tuple[str, ...] = ()


def resolve_endpoint_candidates_for_task(
    task: str = "llm_chat", *, doc: dict[str, Any] | None = None
) -> list[ResolvedLlmEndpoint]:
    if doc is None:
        doc = _load_providers_document_readonly()
    task_name = str(task or "llm_chat").strip().lower() or "llm_chat"
    routing = doc.get("routing") if isinstance(doc.get("routing"), dict) else {}
    from pallas.product.llm.task_routing import routing_candidate_slots

    decision_task = task_name == "turn_decision"
    if decision_task:
        # Optional task: never inherit other tasks' provider defaults or tier summaries.
        candidates = [
            (str((routing.get("tasks") or {}).get(task_name) or "").strip(), ""),
        ]
        backup_model = str((routing.get("task_backup_models") or {}).get(task_name) or "").strip()
        if backup_model:
            candidates.append((str((routing.get("task_backups") or {}).get(task_name) or "").strip(), backup_model))
    else:
        candidates = routing_candidate_slots(routing, task_name)
    if not candidates and not decision_task:
        for row in doc.get("providers") or []:
            if isinstance(row, dict) and str(row.get("id") or "").strip():
                candidates.append((str(row["id"]).strip(), ""))
                break

    out: list[ResolvedLlmEndpoint] = []
    seen: set[tuple[str, str]] = set()
    for pid, model_override in candidates:
        row = find_provider(pid, doc=doc)
        if row is None:
            continue
        if row.get("enabled", True) is False:
            continue
        base_url = resolve_provider_base_url(row)
        if decision_task:
            model = model_override or str((row.get("task_models") or {}).get(task_name) or "").strip()
        else:
            model = model_override or provider_task_model(row, task_name, doc=doc)
        kind = str(row.get("kind") or "remote").strip().lower() or "remote"
        if not base_url or not model or (pid, model) in seen:
            continue
        seen.add((pid, model))
        api_keys = tuple(resolve_provider_api_keys(row))
        out.append(
            ResolvedLlmEndpoint(
                provider_id=pid,
                base_url=base_url,
                api_key=api_keys[0] if api_keys else "",
                model=model,
                kind=kind,
                capabilities=tuple(provider_capabilities(row, model)),
                model_effort=provider_model_effort(row, model),
                request_method=provider_request_method(row),
                api_keys=api_keys,
            )
        )
    return out


def resolve_endpoint_for_task(task: str = "llm_chat") -> ResolvedLlmEndpoint | None:
    candidates = resolve_endpoint_candidates_for_task(task)
    return candidates[0] if candidates else None


def bot_providers_configured(*, task: str = "llm_chat") -> bool:
    endpoint = resolve_endpoint_for_task(task)
    return endpoint is not None and bool(endpoint.base_url and endpoint.model)

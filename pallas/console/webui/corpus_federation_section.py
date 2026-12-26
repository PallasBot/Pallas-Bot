"""WebUI 社区共享接话库配置段。"""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError
from pydantic_core import PydanticUndefined

from pallas.console.webui.field_help import normalize_field_description
from pallas.core.foundation.config.repo_settings import env_value_to_str, upsert_repo_settings_items
from pallas.product.corpus.reply_perf_config import CorpusReplyPerfConfig, get_corpus_reply_perf_config
from pallas.product.corpus.webui_config import CorpusFederationWebuiConfig, get_corpus_federation_webui_config

CORPUS_FEDERATION_SECTION_ID = "corpus_federation"
CORPUS_FEDERATION_TITLE = "社区共享接话库"

# Phase 1 仅暴露已接入项；fed / on_remote_failure 等 Phase 2 不在 WebUI 展示。
_PHASE1_FIELD_NAMES: tuple[str, ...] = (
    "merge_order",
    "merge_strategy",
    "community_enabled",
    "auto_enroll",
    "community_contribute",
    "remote_find_enabled",
    "community_api_base",
    "community_token",
)

_REPLY_PERF_FIELD_NAMES: tuple[str, ...] = (
    "reply_messages_cap",
    "reply_answers_cap",
    "find_cache_ttl_sec",
    "find_cache_max",
    "reply_snapshot_ttl_sec",
    "reply_snapshot_max",
    "reply_query_timeout_sec",
)

_BACKFILL_FIELD_NAMES: tuple[str, ...] = (
    "corpus_backfill_enabled",
    "corpus_backfill_batch_size",
    "corpus_backfill_interval_sec",
    "corpus_backfill_max_per_minute",
)

_WEBUI_FIELD_NAMES: tuple[str, ...] = _PHASE1_FIELD_NAMES + _BACKFILL_FIELD_NAMES + _REPLY_PERF_FIELD_NAMES

_FIELD_TO_ENV: dict[str, str] = {
    "merge_order": "PALLAS_CORPUS_MERGE_ORDER",
    "merge_strategy": "PALLAS_CORPUS_MERGE_STRATEGY",
    "community_enabled": "PALLAS_CORPUS_COMMUNITY_ENABLED",
    "auto_enroll": "PALLAS_CORPUS_AUTO_ENROLL",
    "community_contribute": "PALLAS_CORPUS_COMMUNITY_CONTRIBUTE",
    "corpus_backfill_enabled": "PALLAS_CORPUS_BACKFILL_ENABLED",
    "corpus_backfill_batch_size": "PALLAS_CORPUS_BACKFILL_BATCH_SIZE",
    "corpus_backfill_interval_sec": "PALLAS_CORPUS_BACKFILL_INTERVAL_SEC",
    "corpus_backfill_max_per_minute": "PALLAS_CORPUS_BACKFILL_MAX_PER_MINUTE",
    "remote_find_enabled": "PALLAS_CORPUS_REMOTE_FIND_ENABLED",
    "community_api_base": "PALLAS_CORPUS_COMMUNITY_API_BASE",
    "community_token": "PALLAS_CORPUS_TOKEN",
}

_PERF_FIELD_TO_ENV: dict[str, str] = {
    "reply_messages_cap": "PALLAS_CORPUS_REPLY_MESSAGES_CAP",
    "reply_answers_cap": "PALLAS_CORPUS_REPLY_ANSWERS_CAP",
    "find_cache_ttl_sec": "PALLAS_CORPUS_FIND_CACHE_SEC",
    "find_cache_max": "PALLAS_CORPUS_FIND_CACHE_MAX",
    "reply_snapshot_ttl_sec": "PALLAS_CORPUS_REPLY_SNAPSHOT_SEC",
    "reply_snapshot_max": "PALLAS_CORPUS_REPLY_SNAPSHOT_MAX",
    "reply_query_timeout_sec": "PALLAS_CORPUS_REPLY_QUERY_TIMEOUT_SEC",
}

_FIELD_TO_ENV_ALL: dict[str, str] = {**_FIELD_TO_ENV, **_PERF_FIELD_TO_ENV}

_TRI_CHOICES = ["auto", "true", "false"]
_REMOTE_FIND_CHOICES = ["auto", "false", "prefetch", "sync"]
_MERGE_ORDER_CHOICES = ["local,community", "local"]


def _jsonable(v: Any) -> Any:
    if v is PydanticUndefined:
        return None
    return v


def _community_enabled_bool(cur: Any) -> bool:
    if cur == "auto":
        from pallas.product.corpus.config import community_manual_configured

        return community_manual_configured()
    return cur is True or cur == "true"


def _field_row(key: str, cur: Any, *, model_fields: dict) -> dict[str, Any]:
    f = model_fields[key]
    default_value = None if f.default is PydanticUndefined else f.default
    from pallas.console.webui.enum_labels import attach_choice_labels
    from pallas.console.webui.field_labels import webui_field_label
    from pallas.console.webui.field_meta import field_kind_from_annotation, literal_choices

    ann = f.annotation
    choices = literal_choices(ann)
    row: dict[str, Any] = {
        "name": key,
        "label": webui_field_label(key),
        "kind": field_kind_from_annotation(ann),
        "required": bool(f.is_required()),
        "description": normalize_field_description(str(f.description or "")),
        "env_key": _FIELD_TO_ENV_ALL.get(key, key.upper()),
        "default": _jsonable(default_value),
        "current": _jsonable(cur),
    }
    if choices is not None:
        row["choices"] = choices
    if key == "community_enabled":
        row["kind"] = "bool"
        from pallas.console.webui.field_help import field_help

        row["description"] = field_help(
            "接入社区共享语料池",
            "只读取时请关闭「把新学到的回复上传到社区」，再选择后台预取或当场查询",
            "贡献选自动时，接入后可能上传关键词和回复原文；关闭查询不会停止贡献",
        )
        row["current"] = _community_enabled_bool(cur)
    elif key == "merge_order":
        row["kind"] = "enum"
        row["choices"] = _MERGE_ORDER_CHOICES
        if row["current"] not in _MERGE_ORDER_CHOICES:
            row["current"] = _MERGE_ORDER_CHOICES[0]
    elif key == "remote_find_enabled":
        row["kind"] = "enum"
        row["choices"] = _REMOTE_FIND_CHOICES
        cur_s = str(cur).strip().lower() if cur is not None else "auto"
        if cur_s == "true":
            cur_s = "prefetch"
        if cur_s not in _REMOTE_FIND_CHOICES:
            cur_s = "auto"
        row["current"] = cur_s
    elif key in ("auto_enroll", "community_contribute"):
        row["kind"] = "enum"
        row["choices"] = _TRI_CHOICES
    elif key == "corpus_backfill_enabled":
        row["kind"] = "bool"
        row["current"] = cur is True or str(cur).strip().lower() in ("1", "true", "yes", "on")
    attach_choice_labels(row)
    return row


def schedule_corpus_backfill_reload() -> None:
    import asyncio

    from pallas.product.corpus.backfill_scheduler import reload_corpus_backfill_job

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    loop.create_task(reload_corpus_backfill_job())


def corpus_federation_payload(*, current_values: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = get_corpus_federation_webui_config()
    perf = get_corpus_reply_perf_config()
    data = {**cfg.model_dump(mode="python"), **perf.model_dump(mode="python")}
    if current_values is not None:
        data = {**data, **current_values}
    fields = [
        _field_row(k, data.get(k), model_fields=CorpusFederationWebuiConfig.model_fields) for k in _PHASE1_FIELD_NAMES
    ]
    fields.extend(
        _field_row(k, data.get(k), model_fields=CorpusFederationWebuiConfig.model_fields) for k in _BACKFILL_FIELD_NAMES
    )
    fields.extend(
        _field_row(k, data.get(k), model_fields=CorpusReplyPerfConfig.model_fields) for k in _REPLY_PERF_FIELD_NAMES
    )
    return {
        "plugin": CORPUS_FEDERATION_SECTION_ID,
        "module": "pallas.product.corpus",
        "hot_reload": True,
        "fields": fields,
        "field_groups": [
            {
                "id": "merge",
                "title": "接话时查哪些语料",
                "description": "决定优先查本机还是社区语料，以及重复句如何合并。",
                "field_names": ["merge_order", "merge_strategy"],
            },
            {
                "id": "community",
                "title": "社区共享语料",
                "description": "是否使用社区共享接话库、访问地址与口令。",
                "field_names": [
                    "community_enabled",
                    "auto_enroll",
                    "community_contribute",
                    "remote_find_enabled",
                    "community_api_base",
                    "community_token",
                ],
            },
            {
                "id": "backfill",
                "title": "历史语料同步",
                "description": "把历史语料按批次同步到社区语料库。",
                "field_names": list(_BACKFILL_FIELD_NAMES),
            },
            {
                "id": "reply_perf",
                "title": "接话性能（一般无需改）",
                "description": "接话历史、查询缓存与快照的容量和超时。",
                "advanced": True,
                "field_names": list(_REPLY_PERF_FIELD_NAMES),
            },
        ],
    }


def _normalize_patch(patch: dict[str, Any]) -> dict[str, Any]:
    out = dict(patch)
    if "community_enabled" in out:
        v = out["community_enabled"]
        if isinstance(v, bool):
            out["community_enabled"] = "true" if v else "false"
    for key in _REPLY_PERF_FIELD_NAMES + (
        "corpus_backfill_batch_size",
        "corpus_backfill_interval_sec",
        "corpus_backfill_max_per_minute",
    ):
        if key in out:
            try:
                out[key] = int(out[key])
            except (TypeError, ValueError) as e:
                raise ValueError(f"{key} 须为整数") from e
    return out


def prepare_corpus_patch(patch: dict[str, Any]) -> tuple[dict[str, str], dict[str, Any]]:
    from .env_sections import WebuiConfigInputError

    try:
        patch = _normalize_patch(patch)
    except ValueError:
        raise WebuiConfigInputError from None
    current = get_corpus_federation_webui_config().model_dump(mode="python")
    current_perf = get_corpus_reply_perf_config().model_dump(mode="python")
    allowed = set(_WEBUI_FIELD_NAMES)
    for k in patch:
        if k not in allowed:
            raise WebuiConfigInputError
    merged = {**current, **current_perf, **patch}
    try:
        validated = CorpusFederationWebuiConfig(**{
            k: merged[k] for k in _PHASE1_FIELD_NAMES + _BACKFILL_FIELD_NAMES
        }).model_dump(mode="python")
        validated_perf = CorpusReplyPerfConfig(**{k: merged[k] for k in _REPLY_PERF_FIELD_NAMES}).model_dump(
            mode="python"
        )
    except ValidationError:
        raise WebuiConfigInputError from None
    items = {_FIELD_TO_ENV[k]: env_value_to_str(validated[k]) for k in patch if k in _FIELD_TO_ENV}
    items.update({_PERF_FIELD_TO_ENV[k]: env_value_to_str(validated_perf[k]) for k in patch if k in _PERF_FIELD_TO_ENV})
    return items, {**validated, **validated_perf}


def apply_corpus_federation_patch(patch: dict[str, Any], *, inherit: frozenset[str] = frozenset()) -> dict[str, Any]:
    items, values = prepare_corpus_patch(patch)
    if inherit:
        upsert_repo_settings_items(items, inherit=inherit.intersection(items))
    else:
        upsert_repo_settings_items(items)
    return activate_corpus(patch, values)


def activate_corpus(patch: dict[str, Any], values: dict[str, Any]) -> dict[str, Any]:
    reload_failed = False
    try:
        from pallas.product.corpus.config import clear_corpus_config_cache

        clear_corpus_config_cache()
    except Exception:
        reload_failed = True
    if "remote_find_enabled" in patch or set(_REPLY_PERF_FIELD_NAMES) & set(patch):
        try:
            import asyncio

            from pallas.product.corpus.find_cache import invalidate_find_cache

            coro = invalidate_find_cache(None)
            try:
                asyncio.get_running_loop().create_task(coro)
            except RuntimeError:
                asyncio.run(coro)
        except Exception:
            reload_failed = True
    if "remote_find_enabled" in patch:
        try:
            import asyncio

            from pallas.product.corpus.prefetch import reload_corpus_prefetch_workers

            try:
                asyncio.get_running_loop().create_task(reload_corpus_prefetch_workers())
            except RuntimeError:
                asyncio.run(reload_corpus_prefetch_workers())
        except Exception:
            reload_failed = True
    if set(_REPLY_PERF_FIELD_NAMES) & set(patch):
        try:
            from pallas.product.corpus.reply_perf_config import clear_corpus_reply_perf_config_cache

            clear_corpus_reply_perf_config_cache()
        except Exception:
            reload_failed = True
        try:
            import asyncio

            from pallas.core.foundation.db.repository_pg import clear_reply_query_snapshot_cache

            coro = clear_reply_query_snapshot_cache(None)
            try:
                asyncio.get_running_loop().create_task(coro)
            except RuntimeError:
                asyncio.run(coro)
        except Exception:
            reload_failed = True
    if set(_BACKFILL_FIELD_NAMES) & set(patch):
        try:
            schedule_corpus_backfill_reload()
        except Exception:
            reload_failed = True
    try:
        from pallas.core.foundation.db.context_repo_access import invalidate_shared_context_repository

        invalidate_shared_context_repository()
    except Exception:
        reload_failed = True
    try:
        from nonebot import logger

        if reload_failed:
            logger.warning("corpus_federation: webui config saved, runtime refresh had failures")
        else:
            logger.info("corpus_federation: webui config saved, runtime refresh outcome is unverified")
    except Exception as e:
        from nonebot import logger

        logger.warning("corpus_federation hot reload failed: {}", e)
    data = corpus_federation_payload(current_values=values)
    from .env_sections import common_config_application

    data["application"] = common_config_application("reload_failed" if reload_failed else "unknown")
    return data

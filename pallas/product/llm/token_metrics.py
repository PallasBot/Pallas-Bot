"""LLM token 累计统计（Bot 直连 provider 返回 usage 时解析）。"""

from __future__ import annotations

import json
import threading
import time
from typing import Any

from nonebot.log import logger

from pallas.core.foundation.paths import plugin_data_dir
from pallas.product.llm.currency_usage import add_currency_usage, currency_rows

_STORE_VER = 1

_lock = threading.Lock()
_day_key = ""
_hydrated = False
_prompt_tokens = 0
_completion_tokens = 0
_cache_read_tokens = 0
_cache_write_tokens = 0
_cost_total = 0.0
_cost_currency = ""
_costs: dict[str, Any] = {"by_currency": {}}
_by_task: dict[str, dict[str, Any]] = {}
_by_provider: dict[str, dict[str, Any]] = {}
_by_model: dict[str, dict[str, Any]] = {}
_by_hour: dict[str, dict[str, Any]] = {}
_by_group: dict[str, dict[str, Any]] = {}
_by_group_task: dict[str, dict[str, dict[str, Any]]] = {}

_EMPTY_ROW: dict[str, Any] = {
    "prompt_tokens": 0,
    "completion_tokens": 0,
    "cache_read_tokens": 0,
    "cache_write_tokens": 0,
    "cost_total": 0.0,
}


def today_key() -> str:
    return time.strftime("%Y-%m-%d", time.localtime())


def stats_file_path():
    return plugin_data_dir("pb_webui", create=True) / "llm_token_stats.json"


def _as_cost(raw: object) -> float:
    try:
        value = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
    if value != value or value < 0:
        return 0.0
    return value


def _copy_breakdown_from_persisted(dst: dict[str, dict[str, Any]], src: Any, currency: str) -> None:
    if not isinstance(src, dict):
        return
    for key, metrics in src.items():
        if not isinstance(metrics, dict):
            continue
        k = str(key).strip()
        if not k:
            continue
        dst[k] = {
            "prompt_tokens": int(metrics.get("prompt_tokens") or 0),
            "completion_tokens": int(metrics.get("completion_tokens") or 0),
            "cache_read_tokens": int(metrics.get("cache_read_tokens") or 0),
            "cache_write_tokens": int(metrics.get("cache_write_tokens") or 0),
            "cost_total": _as_cost(metrics.get("cost_total")),
            "cost_currency": str(metrics.get("cost_currency", currency)),
            "cost_mixed": bool(metrics.get("cost_mixed")),
            "by_currency": currency_rows(metrics, currency),
        }


def _copy_group_task_from_persisted(dst: dict[str, dict[str, dict[str, Any]]], src: Any, currency: str) -> None:
    if not isinstance(src, dict):
        return
    for group_key, tasks in src.items():
        if not isinstance(tasks, dict):
            continue
        group = str(group_key).strip()
        if not group:
            continue
        copied: dict[str, dict[str, Any]] = {}
        _copy_breakdown_from_persisted(copied, tasks, currency)
        if copied:
            dst[group] = copied


def _hydrate_from_disk_locked() -> None:
    """进程内只 hydrate 一次：把当日落盘计数载入内存，避免与内存再次相加。"""
    global _hydrated, _prompt_tokens, _completion_tokens, _cache_read_tokens, _cache_write_tokens, _cost_total, _cost_currency  # noqa: PLW0603, E501
    if _hydrated:
        return
    _hydrated = True
    today = str(_day_key or today_key()).strip()[:10]

    def apply_raw(raw: dict[str, Any]) -> None:
        global _prompt_tokens, _completion_tokens, _cache_read_tokens, _cache_write_tokens, _cost_total, _cost_currency  # noqa: PLW0603, E501
        if (
            _prompt_tokens
            or _completion_tokens
            or _cache_read_tokens
            or _cache_write_tokens
            or _cost_total
            or _by_task
            or _by_provider
            or _by_model
            or _by_hour
        ):
            return
        _prompt_tokens = int(raw.get("prompt_tokens") or 0)
        _completion_tokens = int(raw.get("completion_tokens") or 0)
        _cache_read_tokens = int(raw.get("cache_read_tokens") or 0)
        _cache_write_tokens = int(raw.get("cache_write_tokens") or 0)
        _cost_total = _as_cost(raw.get("cost_total"))
        _cost_currency = str(raw.get("cost_currency") or "").strip().upper()
        _costs["by_currency"] = currency_rows(raw, _cost_currency)
        _costs["cost_mixed"] = bool(raw.get("cost_mixed"))
        _copy_breakdown_from_persisted(_by_task, raw.get("by_task"), _cost_currency)
        _copy_breakdown_from_persisted(_by_provider, raw.get("by_provider"), _cost_currency)
        _copy_breakdown_from_persisted(_by_model, raw.get("by_model"), _cost_currency)
        _copy_breakdown_from_persisted(_by_hour, raw.get("by_hour"), _cost_currency)
        _copy_breakdown_from_persisted(_by_group, raw.get("by_group"), _cost_currency)
        _copy_group_task_from_persisted(_by_group_task, raw.get("by_group_task"), _cost_currency)

    raw = load_stats_file()
    if not isinstance(raw, dict) or not raw.get("day_key"):
        return
    file_day = str(raw.get("day_key") or "").strip()[:10]
    if file_day and file_day != today:
        try:
            from pallas.product.llm.llm_daily_stats_store import write_day_side

            write_day_side(
                file_day,
                "ai",
                {"tokens": {**raw, "day_key": file_day, "source": "bot"}, "day_key": file_day, "source": "bot"},
            )
        except Exception as e:
            logger.warning("token metrics day-side write failed: {}", e)
        return
    apply_raw(raw)


def rollover_if_needed() -> None:
    global _day_key, _hydrated, _prompt_tokens, _completion_tokens, _cache_read_tokens, _cache_write_tokens, _cost_total, _cost_currency  # noqa: PLW0603, E501
    today = today_key()
    if _day_key == today:
        return
    if _day_key:
        try:
            from pallas.product.llm.llm_daily_stats_store import write_day_side

            old = _snapshot_locked(day_override=_day_key)
            # 写入当日 AI 侧 tokens 槽（控制台以 ai.tokens 展示）
            write_day_side(_day_key, "ai", {"tokens": old, "day_key": _day_key, "source": "bot"})
        except Exception as e:
            logger.warning("token metrics rollover day-side write failed: {}", e)
        _prompt_tokens = 0
        _completion_tokens = 0
        _cache_read_tokens = 0
        _cache_write_tokens = 0
        _cost_total = 0.0
        _cost_currency = ""
        _costs["by_currency"] = {}
        _costs["cost_mixed"] = False
        _by_task.clear()
        _by_provider.clear()
        _by_model.clear()
        _by_hour.clear()
        _by_group.clear()
        _by_group_task.clear()
        _day_key = today
        _hydrated = True
        return
    # 进程首次进入当日：先定 day_key，由 hydrate 按需载入落盘
    _day_key = today
    _hydrated = False


def _bump_row(
    row: dict[str, Any],
    *,
    prompt: int,
    completion: int,
    cache_read: int,
    cache_write: int,
    cost: float = 0.0,
    currency: str = "",
) -> None:
    row["prompt_tokens"] = int(row.get("prompt_tokens") or 0) + prompt
    row["completion_tokens"] = int(row.get("completion_tokens") or 0) + completion
    row["cache_read_tokens"] = int(row.get("cache_read_tokens") or 0) + cache_read
    row["cache_write_tokens"] = int(row.get("cache_write_tokens") or 0) + cache_write
    add_currency_usage(
        row,
        currency=currency,
        prompt=prompt,
        completion=completion,
        cache_read=cache_read,
        cache_write=cache_write,
        cost=cost,
    )


def record_llm_token_usage(
    *,
    task: str | None,
    provider: str | None = None,
    model: str | None = None,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    trigger_source: str | None = None,
    group_id: str | int | None = None,
) -> None:
    prompt = max(0, int(prompt_tokens))
    completion = max(0, int(completion_tokens))
    cache_read = max(0, int(cache_read_tokens))
    cache_write = max(0, int(cache_write_tokens))
    if prompt == 0 and completion == 0 and cache_read == 0 and cache_write == 0:
        return
    task_key = str(task or "llm_chat").strip().lower() or "llm_chat"
    cost = 0.0
    currency = ""
    pricing_rule: dict[str, Any] | None = None
    try:
        from pallas.product.llm.token_cost import cost_details_for_usage

        cost, currency, pricing_rule = cost_details_for_usage(
            provider_id=provider,
            model=model,
            prompt_tokens=prompt,
            completion_tokens=completion,
            cache_read_tokens=cache_read,
            cache_write_tokens=cache_write,
        )
    except Exception:
        cost = 0.0
        currency = ""
    day_for_ledger = today_key()
    try:
        with _lock:
            rollover_if_needed()
            _hydrate_from_disk_locked()
            global _prompt_tokens, _completion_tokens, _cache_read_tokens, _cache_write_tokens, _cost_total, _cost_currency  # noqa: PLW0603, E501
            _prompt_tokens += prompt
            _completion_tokens += completion
            _cache_read_tokens += cache_read
            _cache_write_tokens += cache_write
            add_currency_usage(
                _costs,
                currency=currency,
                prompt=prompt,
                completion=completion,
                cache_read=cache_read,
                cache_write=cache_write,
                cost=cost,
            )
            _cost_total = _costs["cost_total"]
            _cost_currency = _costs["cost_currency"]
            row = _by_task.setdefault(task_key, dict(_EMPTY_ROW))
            _bump_row(
                row,
                prompt=prompt,
                completion=completion,
                cache_read=cache_read,
                cache_write=cache_write,
                cost=cost,
                currency=currency,
            )
            provider_key = str(provider or "").strip().lower()
            if provider_key:
                prow = _by_provider.setdefault(provider_key, dict(_EMPTY_ROW))
                _bump_row(
                    prow,
                    prompt=prompt,
                    completion=completion,
                    cache_read=cache_read,
                    cache_write=cache_write,
                    cost=cost,
                    currency=currency,
                )
            model_key = str(model or "").strip()
            if model_key:
                mrow = _by_model.setdefault(model_key, dict(_EMPTY_ROW))
                _bump_row(
                    mrow,
                    prompt=prompt,
                    completion=completion,
                    cache_read=cache_read,
                    cache_write=cache_write,
                    cost=cost,
                    currency=currency,
                )
            hour_key = time.strftime("%H", time.localtime())
            hrow = _by_hour.setdefault(hour_key, dict(_EMPTY_ROW))
            _bump_row(
                hrow,
                prompt=prompt,
                completion=completion,
                cache_read=cache_read,
                cache_write=cache_write,
                cost=cost,
                currency=currency,
            )
            group_key = "" if group_id is None else str(group_id).strip()[:32]
            if group_key:
                grow = _by_group.setdefault(group_key, dict(_EMPTY_ROW))
                _bump_row(
                    grow,
                    prompt=prompt,
                    completion=completion,
                    cache_read=cache_read,
                    cache_write=cache_write,
                    cost=cost,
                    currency=currency,
                )
                group_tasks = _by_group_task.setdefault(group_key, {})
                gtrow = group_tasks.setdefault(task_key, dict(_EMPTY_ROW))
                _bump_row(
                    gtrow,
                    prompt=prompt,
                    completion=completion,
                    cache_read=cache_read,
                    cache_write=cache_write,
                    cost=cost,
                    currency=currency,
                )
            day_for_ledger = _day_key or today_key()
        from pallas.product.llm.usage_ledger import append_usage_record

        append_usage_record(
            task=task_key,
            provider=provider,
            model=model,
            prompt_tokens=prompt,
            completion_tokens=completion,
            cache_read_tokens=cache_read,
            cache_write_tokens=cache_write,
            cost=cost,
            currency=currency,
            pricing_rule=pricing_rule,
            trigger_source=trigger_source,
            group_id=group_key or None,
            day_key=day_for_ledger,
        )
        if task_key == "llm_chat":
            from pallas.product.llm.daily_budget import bump_today

            bump_today(
                "llm_chat",
                key="llm_chat",
                calls=1,
                tokens=prompt + completion,
                cost=cost,
                currency=currency,
            )
        if provider_key:
            from pallas.product.llm.daily_budget import bump_today

            bump_today(
                "provider",
                key=provider_key,
                calls=1,
                tokens=prompt + completion,
                cost=cost,
                currency=currency,
            )
    except Exception as e:
        logger.warning("token ledger append failed: {}", e)


def _row_with_total(values: dict[str, Any]) -> dict[str, Any]:
    prompt = int(values.get("prompt_tokens") or 0)
    completion = int(values.get("completion_tokens") or 0)
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "cache_read_tokens": int(values.get("cache_read_tokens") or 0),
        "cache_write_tokens": int(values.get("cache_write_tokens") or 0),
        "total_tokens": prompt + completion,
        "cost_total": _as_cost(values.get("cost_total")),
        "cost_currency": str(values.get("cost_currency") or ""),
        "cost_mixed": bool(values.get("cost_mixed")),
        "by_currency": currency_rows(values),
    }


def _snapshot_locked(*, day_override: str | None = None) -> dict[str, Any]:
    return {
        "source": "bot",
        "day_key": day_override or _day_key or today_key(),
        "updated_at": time.time(),
        "prompt_tokens": _prompt_tokens,
        "completion_tokens": _completion_tokens,
        "cache_read_tokens": _cache_read_tokens,
        "cache_write_tokens": _cache_write_tokens,
        "total_tokens": _prompt_tokens + _completion_tokens,
        "cost_total": _cost_total,
        "cost_currency": _cost_currency,
        "cost_mixed": bool(_costs.get("cost_mixed")),
        "by_currency": currency_rows(_costs),
        "by_task": {task: _row_with_total(values) for task, values in _by_task.items()},
        "by_provider": {key: _row_with_total(values) for key, values in _by_provider.items()},
        "by_model": {key: _row_with_total(values) for key, values in _by_model.items()},
        "by_hour": {hour: _row_with_total(values) for hour, values in sorted(_by_hour.items())},
        "by_group": {key: _row_with_total(values) for key, values in _by_group.items()},
        "by_group_task": {
            group: {task: _row_with_total(values) for task, values in tasks.items()}
            for group, tasks in _by_group_task.items()
        },
    }


def load_stats_file() -> dict[str, Any]:
    path = stats_file_path()
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def llm_token_metrics_snapshot(*, include_persisted: bool = True) -> dict[str, Any]:
    with _lock:
        rollover_if_needed()
        if include_persisted:
            _hydrate_from_disk_locked()
        return _snapshot_locked()


def flush_stats_sync() -> None:
    snapshot = llm_token_metrics_snapshot(include_persisted=True)
    if not snapshot.get("by_task") and int(snapshot.get("total_tokens") or 0) == 0:
        if (
            int(snapshot.get("cache_read_tokens") or 0) == 0
            and int(snapshot.get("cache_write_tokens") or 0) == 0
            and _as_cost(snapshot.get("cost_total")) <= 0
        ):
            return
    path = stats_file_path()
    payload = {"v": _STORE_VER, **snapshot}
    tmp = path.with_suffix(".json.tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass
    try:
        from pallas.product.llm.usage_ledger import trim_old_ledger_files

        trim_old_ledger_files()
    except Exception:
        pass
    try:
        from pallas.product.llm.llm_daily_stats_store import write_day_side

        write_day_side(
            str(snapshot.get("day_key") or today_key()),
            "ai",
            {"tokens": snapshot, "day_key": snapshot.get("day_key"), "source": "bot"},
        )
    except Exception:
        pass


def clear_llm_token_metrics_for_tests() -> None:
    global _day_key, _hydrated, _prompt_tokens, _completion_tokens, _cache_read_tokens, _cache_write_tokens, _cost_total, _cost_currency  # noqa: PLW0603, E501
    with _lock:
        _day_key = today_key()
        _hydrated = True
        _prompt_tokens = 0
        _completion_tokens = 0
        _cache_read_tokens = 0
        _cache_write_tokens = 0
        _cost_total = 0.0
        _cost_currency = ""
        _costs["by_currency"] = {}
        _costs["cost_mixed"] = False
        _by_task.clear()
        _by_provider.clear()
        _by_model.clear()
        _by_hour.clear()
        _by_group.clear()
        _by_group_task.clear()

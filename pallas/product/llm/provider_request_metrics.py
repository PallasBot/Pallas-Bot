"""Bot 内核：按提供方 / 模型累计请求成功失败与耗时（控制台「提供方请求」）。"""

from __future__ import annotations

import json
import threading
import time
from typing import Any

from pallas.core.foundation.paths import plugin_data_dir

_STORE_VER = 1
_HOUR_KEYS = frozenset(f"{i:02d}" for i in range(24))

_lock = threading.Lock()
_day_key = ""
_hydrated = False
_by_provider: dict[str, dict[str, Any]] = {}
_by_model: dict[str, dict[str, Any]] = {}
_by_hour: dict[str, dict[str, int]] = {}
_failure_counts: dict[str, int] = {}

_EMPTY_ROW: dict[str, Any] = {
    "requests": 0,
    "succeeded": 0,
    "failed": 0,
    "total_latency_ms": 0,
    "recent_failure_class": "",
}


def today_key() -> str:
    return time.strftime("%Y-%m-%d", time.localtime())


def stats_file_path():
    return plugin_data_dir("pb_webui", create=True) / "llm_provider_request_stats.json"


def _empty_row() -> dict[str, Any]:
    return dict(_EMPTY_ROW)


def _normalize_key(raw: str | None, *, fallback: str) -> str:
    key = str(raw or "").strip()
    return key or fallback


def _bump_row(row: dict[str, Any], *, ok: bool, latency_ms: int, failure_class: str) -> None:
    row["requests"] = int(row.get("requests") or 0) + 1
    if ok:
        row["succeeded"] = int(row.get("succeeded") or 0) + 1
    else:
        row["failed"] = int(row.get("failed") or 0) + 1
        cls = str(failure_class or "").strip()
        if cls:
            row["recent_failure_class"] = cls
    row["total_latency_ms"] = int(row.get("total_latency_ms") or 0) + max(0, int(latency_ms))


def _row_with_avg(row: dict[str, Any]) -> dict[str, Any]:
    requests = int(row.get("requests") or 0)
    total_latency = int(row.get("total_latency_ms") or 0)
    avg = (total_latency / requests) if requests > 0 else None
    recent = str(row.get("recent_failure_class") or "").strip()
    return {
        "requests": requests,
        "succeeded": int(row.get("succeeded") or 0),
        "failed": int(row.get("failed") or 0),
        "total_latency_ms": total_latency,
        "avg_latency_ms": avg,
        "recent_failure_class": recent or None,
    }


def rollover_if_needed(today: str | None = None) -> None:
    global _day_key, _hydrated  # noqa: PLW0603
    today = today or today_key()
    if _day_key == today:
        return
    if _day_key:
        try:
            from pallas.product.llm.llm_daily_stats_store import write_day_side

            old = _snapshot_locked(day_override=_day_key)
            write_day_side(
                _day_key,
                "ai",
                {
                    "day_key": _day_key,
                    "source": "bot",
                    "provider_stats": old.get("provider_stats") or {},
                    "model_stats": old.get("model_stats") or {},
                    "failure_counts": old.get("failure_counts") or {},
                    "provider_request_hours": old.get("provider_request_hours") or {},
                },
            )
        except Exception:
            pass
        _by_provider.clear()
        _by_model.clear()
        _by_hour.clear()
        _failure_counts.clear()
        _day_key = today
        _hydrated = True
        return
    _day_key = today
    _hydrated = False


def _copy_dimension_from_persisted(dst: dict[str, dict[str, Any]], src: Any) -> None:
    if not isinstance(src, dict):
        return
    for key, row in src.items():
        if not isinstance(row, dict):
            continue
        name = str(key or "").strip()
        if not name:
            continue
        dst[name] = {
            "requests": int(row.get("requests") or 0),
            "succeeded": int(row.get("succeeded") or row.get("ok") or 0),
            "failed": int(row.get("failed") or row.get("fail") or 0),
            "total_latency_ms": int(row.get("total_latency_ms") or 0),
            "recent_failure_class": str(row.get("recent_failure_class") or "").strip(),
        }


def _hydrate_from_disk_locked() -> None:
    global _hydrated  # noqa: PLW0603
    if _hydrated:
        return
    _hydrated = True
    today = str(_day_key or today_key()).strip()[:10]

    def apply_raw(raw: dict[str, Any]) -> None:
        if _by_provider or _by_model or _failure_counts:
            return
        _copy_dimension_from_persisted(_by_provider, raw.get("provider_stats"))
        _copy_dimension_from_persisted(_by_model, raw.get("model_stats"))
        hours = raw.get("provider_request_hours")
        if isinstance(hours, dict):
            for hour, row in hours.items():
                if hour not in _HOUR_KEYS or not isinstance(row, dict):
                    continue
                try:
                    succeeded = max(0, int(row.get("succeeded") or 0))
                    failed = max(0, int(row.get("failed") or 0))
                    total_latency_ms = max(0, int(row.get("total_latency_ms") or 0))
                except (TypeError, ValueError, OverflowError):
                    continue
                if succeeded or failed:
                    _by_hour[hour] = {
                        "succeeded": succeeded,
                        "failed": failed,
                        "total_latency_ms": total_latency_ms,
                    }
        fails = raw.get("failure_counts")
        if isinstance(fails, dict):
            for key, count in fails.items():
                name = str(key or "").strip()
                if name:
                    _failure_counts[name] = int(count or 0)

    raw = load_stats_file()
    if not isinstance(raw, dict) or not raw.get("day_key"):
        return
    file_day = str(raw.get("day_key") or "").strip()[:10]
    if file_day and file_day != today:
        # 进程跨日重启时可能跳过 rollover；把过期落盘回写日汇总，避免历史提供方调用丢失
        try:
            from pallas.product.llm.llm_daily_stats_store import write_day_side

            write_day_side(
                file_day,
                "ai",
                {
                    "day_key": file_day,
                    "source": "bot",
                    "provider_stats": raw.get("provider_stats") or {},
                    "model_stats": raw.get("model_stats") or {},
                    "failure_counts": raw.get("failure_counts") or {},
                    "provider_request_hours": raw.get("provider_request_hours") or {},
                },
            )
        except Exception:
            pass
        return
    apply_raw(raw)


def _snapshot_locked(*, day_override: str | None = None) -> dict[str, Any]:
    return {
        "source": "bot",
        "day_key": day_override or _day_key or today_key(),
        "updated_at": time.time(),
        "provider_stats": {key: _row_with_avg(values) for key, values in _by_provider.items()},
        "model_stats": {key: _row_with_avg(values) for key, values in _by_model.items()},
        "provider_request_hours": {hour: dict(row) for hour, row in _by_hour.items()},
        "failure_counts": {key: int(count) for key, count in _failure_counts.items() if int(count) > 0},
    }


def record_provider_request(
    *,
    provider: str | None,
    model: str | None = None,
    ok: bool,
    latency_ms: int = 0,
    failure_class: str | None = None,
) -> None:
    provider_key = _normalize_key(provider, fallback="unknown")
    model_key = _normalize_key(model, fallback="")
    latency = max(0, int(latency_ms))
    fail_cls = str(failure_class or "").strip()
    with _lock:
        now = time.localtime()
        rollover_if_needed(time.strftime("%Y-%m-%d", now))
        _hydrate_from_disk_locked()
        prow = _by_provider.setdefault(provider_key, _empty_row())
        _bump_row(prow, ok=ok, latency_ms=latency, failure_class=fail_cls)
        hour = time.strftime("%H", now)
        hourly = _by_hour.setdefault(hour, {"succeeded": 0, "failed": 0, "total_latency_ms": 0})
        hourly["succeeded" if ok else "failed"] += 1
        hourly["total_latency_ms"] += latency
        if model_key:
            mrow = _by_model.setdefault(model_key, _empty_row())
            _bump_row(mrow, ok=ok, latency_ms=latency, failure_class=fail_cls)
        if not ok and fail_cls:
            _failure_counts[fail_cls] = int(_failure_counts.get(fail_cls) or 0) + 1


def load_stats_file() -> dict[str, Any] | None:
    path = stats_file_path()
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return raw if isinstance(raw, dict) else None


def llm_provider_request_metrics_snapshot(*, include_persisted: bool = True) -> dict[str, Any]:
    with _lock:
        rollover_if_needed()
        if include_persisted:
            _hydrate_from_disk_locked()
        return _snapshot_locked()


def flush_provider_request_stats_sync() -> None:
    snapshot = llm_provider_request_metrics_snapshot(include_persisted=True)
    if not snapshot.get("provider_stats") and not snapshot.get("model_stats"):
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
        from pallas.product.llm.llm_daily_stats_store import write_day_side

        write_day_side(
            str(snapshot.get("day_key") or today_key()),
            "ai",
            {
                "day_key": snapshot.get("day_key"),
                "source": "bot",
                "provider_stats": snapshot.get("provider_stats") or {},
                "model_stats": snapshot.get("model_stats") or {},
                "failure_counts": snapshot.get("failure_counts") or {},
                "provider_request_hours": snapshot.get("provider_request_hours") or {},
            },
        )
    except Exception:
        pass


def clear_llm_provider_request_metrics_for_tests() -> None:
    global _day_key, _hydrated  # noqa: PLW0603
    with _lock:
        _day_key = today_key()
        _hydrated = True
        _by_provider.clear()
        _by_model.clear()
        _by_hour.clear()
        _failure_counts.clear()

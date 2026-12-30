"""LLM 任务计数：热路径仅内存自增，落盘由控制台定时任务异步完成。"""

from __future__ import annotations

import json
import threading
import time
from typing import Any

from pallas.core.foundation.paths import plugin_data_dir
from pallas.product.llm.runtime_metrics import serialized_metric_flush, write_metric_snapshot

_STORE_VER = 1
_TOOL_OUTCOMES = frozenset({"first_ok", "retry_ok", "failed", "retry_failed"})
_TASKS = frozenset({
    "llm_chat",
    "affect_refine",
    "sticker_label",
    "sticker_vision",
    "memory_person_facts",
    "memory_ip_knowledge",
    "memory_episode",
})
_EVENTS = frozenset({
    "extract_prefilter",
    "extract_duplicate",
    "extract_empty",
    "extract_success",
    "extract_failed",
    "extract_filtered",
    "submit_ok",
    "submit_skip",
    "background_enqueued",
    "background_coalesced",
    "callback_ok",
    "callback_fail",
    "cache_hit",
    "reply_gate_skip",
    "reply_gate_defer",
    "reply_gate_proceed",
    "reply_gate_skip_face",
    "reply_gate_skip_noise",
    "reply_gate_skip_short",
    "reply_gate_skip_bystander",
    "reply_gate_skip_incomplete",
    "reply_gate_skip_shut_up",
    "speak_skip",
    "speak_mention",
    "speak_ambient",
    "speak_followup",
    "speak_skip_command",
    "speak_skip_bystander",
    "speak_skip_spam",
    "speak_skip_noise",
    "speak_skip_ambient",
    "selective_hit",
    "wake_selected",
    "wake_disabled",
    "wake_delivered",
    "wake_failed",
    "selective_empty",
    "soft_recall_hit",
    "soft_recall_empty",
    "soft_recall_ask_no_call",
    "inventory_hit",
    "low_engagement_emit",
    "current_turn_low_engagement",
    "reply_necessity_low_engagement",
    "reply_necessity_skip",
    "ambient_turn_coalesce",
    "tools_find_call",
    "tools_find_offered",
    "tools_find_failed",
    "tools_find_empty",
    "tool_activate",
    "tool_call_ok",
    "tool_call_fail",
    "tool_session_called",
    "tool_session_no_call",
    "turn_budget_exhausted",
    "reply_evaluated",
    "reply_trimmed",
    "reply_retried",
    "reply_retry_failed",
    "reply_quality_silent",
    "persona_firewall_hit",
    "persona_firewall_retry",
    "output_filter_block",
    "reply_silenced",
})
_ROUTE_BUCKETS = frozenset({
    "plain_llm_chat",
    "alias",
    "ambient",
    "followup",
    "corpus_select",
})

_lock = threading.Lock()
_day_key = ""
_hydrated = False
_counters: dict[str, int] = {}


def normalize_llm_task_name(raw: str | None) -> str:
    task = str(raw or "").strip().lower()
    if task in _TASKS:
        return task
    if task:
        return "other"
    return "llm_chat"


def stats_file_path():
    data_dir = plugin_data_dir("pb_webui", create=True)
    return data_dir / "llm_task_stats.json"


def today_key() -> str:
    return time.strftime("%Y-%m-%d", time.localtime())


def reply_quality_rates(totals: dict[str, int]) -> dict[str, float | None]:
    evaluated = totals.get("reply_evaluated", 0)
    retried = totals.get("reply_retried", 0)
    return {
        "trim_rate": totals.get("reply_trimmed", 0) / evaluated if evaluated else None,
        "retry_rate": retried / evaluated if evaluated else None,
        "retry_failure_rate": totals.get("reply_retry_failed", 0) / retried if retried else None,
        "silence_rate": totals.get("reply_quality_silent", 0) / evaluated if evaluated else None,
    }


def record_reply_quality(task: str, *, action: str, retried: bool, trimmed: bool) -> None:
    events = ["reply_evaluated"]
    if trimmed:
        events.append("reply_trimmed")
    if retried:
        events.append("reply_retried")
        if action in {"fallback", "silent", "error"}:
            events.append("reply_retry_failed")
    if action == "silent":
        events.append("reply_quality_silent")
    name = normalize_llm_task_name(task)
    increment_counter(*(f"{name}:{event}" for event in events))


def snapshot_locked(*, day_override: str | None = None) -> dict[str, Any]:
    by_task: dict[str, dict[str, int]] = {}
    by_tool: dict[str, dict[str, int]] = {}
    totals = dict.fromkeys(_EVENTS, 0)
    for compound, value in _counters.items():
        if compound.startswith("tool:"):
            _, outcome, name = compound.split(":", 2)
            by_tool.setdefault(name, {})[outcome] = value
            continue
        if compound.startswith("route:"):
            _, task, route = compound.split(":", 2)
            row = by_task.setdefault(task, dict.fromkeys(_EVENTS, 0))
            route_counts = row.setdefault("route_counts", {})
            route_counts[route] = int(value)
            continue
        if ":" not in compound:
            continue
        task, metric = compound.split(":", 1)
        if metric not in _EVENTS:
            continue
        row = by_task.setdefault(task, dict.fromkeys(_EVENTS, 0))
        count = int(value)
        row[metric] = count
        totals[metric] += count
    return {
        "source": "bot",
        "day_key": day_override or _day_key or today_key(),
        "updated_at": time.time(),
        "by_task": by_task,
        "by_tool": by_tool,
        "totals": totals,
        "reply_quality": reply_quality_rates(totals),
    }


def _counters_from_snapshot(raw: dict[str, Any]) -> dict[str, int]:
    out: dict[str, int] = {}
    by_task = raw.get("by_task") if isinstance(raw.get("by_task"), dict) else {}
    for task, metrics in by_task.items():
        task_key = str(task or "").strip() or "other"
        if not isinstance(metrics, dict):
            continue
        for metric in _EVENTS:
            count = int(metrics.get(metric) or 0)
            if count > 0:
                out[f"{task_key}:{metric}"] = count
        route_counts = metrics.get("route_counts")
        if isinstance(route_counts, dict):
            for route, count in route_counts.items():
                c = int(count or 0)
                if c <= 0:
                    continue
                route_key = str(route or "").strip().lower() or "plain_llm_chat"
                out[f"route:{task_key}:{route_key}"] = c
    if out:
        return out
    # 兼容仅有 totals 的旧快照
    totals = raw.get("totals") if isinstance(raw.get("totals"), dict) else {}
    for metric in _EVENTS:
        count = int(totals.get(metric) or 0)
        if count > 0:
            out[f"llm_chat:{metric}"] = count
    return out


def _hydrate_from_disk_locked() -> None:
    global _hydrated  # noqa: PLW0603
    if _hydrated:
        return
    _hydrated = True
    today = str(_day_key or today_key()).strip()[:10]

    def apply_raw(raw: dict[str, Any]) -> None:
        if _counters:
            return
        loaded = _counters_from_snapshot(raw)
        if loaded:
            _counters.update(loaded)
        tools = raw.get("by_tool")
        if isinstance(tools, dict):
            for name, counts in tools.items():
                if not isinstance(counts, dict):
                    continue
                for outcome, count in counts.items():
                    if outcome in _TOOL_OUTCOMES and type(count) is int and count > 0:
                        _counters[f"tool:{outcome}:{name}"] = count

    path = stats_file_path()
    if not path.is_file():
        return
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(raw, dict) or not raw.get("day_key"):
        return
    file_day = str(raw.get("day_key") or "").strip()[:10]
    if file_day and file_day != today:
        try:
            from pallas.product.llm.llm_daily_stats_store import write_day_side

            write_day_side(file_day, "bot", {**raw, "day_key": file_day, "source": "bot"})
        except Exception:
            pass
        return
    apply_raw(raw)


def rollover_if_needed() -> None:
    global _day_key, _hydrated  # noqa: PLW0603
    today = today_key()
    if _day_key == today:
        return
    if _day_key:
        try:
            from pallas.product.llm.llm_daily_stats_store import write_day_side

            old_snapshot = snapshot_locked(day_override=_day_key)
            write_day_side(_day_key, "bot", old_snapshot)
        except Exception:
            pass
        _counters.clear()
        _day_key = today
        _hydrated = True
        return
    _day_key = today
    _hydrated = False


def record_bot_llm_task(task: str | None, event: str) -> None:
    if event not in _EVENTS:
        return
    increment_counter(f"{normalize_llm_task_name(task)}:{event}")


def record_tool_outcome(name: str, *, ok: bool, retried: bool) -> None:
    if retried:
        outcome = "retry_ok" if ok else "retry_failed"
    else:
        outcome = "first_ok" if ok else "failed"
    increment_counter(f"tool:{outcome}:{name}")


def increment_counter(*keys: str) -> None:
    try:
        with _lock:
            rollover_if_needed()
            _hydrate_from_disk_locked()
            for key in keys:
                _counters[key] = _counters.get(key, 0) + 1
    except Exception:
        pass


def normalize_llm_route_name(raw: str | None) -> str:
    route = str(raw or "").strip().lower()
    if route in _ROUTE_BUCKETS:
        return route
    return "plain_llm_chat"


def record_bot_llm_route(task: str | None, route: str | None) -> None:
    key = normalize_llm_task_name(task)
    route_key = normalize_llm_route_name(route)
    increment_counter(f"route:{key}:{route_key}")


def llm_task_metrics_snapshot() -> dict[str, Any]:
    with _lock:
        rollover_if_needed()
        _hydrate_from_disk_locked()
        return snapshot_locked()


@serialized_metric_flush
def flush_stats_sync() -> None:
    snapshot = llm_task_metrics_snapshot()
    if not snapshot.get("by_task") and not snapshot.get("by_tool") and not any(snapshot.get("totals", {}).values()):
        return
    path = stats_file_path()
    payload = {"v": _STORE_VER, **snapshot}
    write_metric_snapshot(path, payload)
    try:
        from pallas.product.llm.llm_daily_stats_store import write_day_side

        # 日汇总仍可用 cluster（读路径），此处写本进程；完整集群由 fetch 时 merge 写入
        write_day_side(str(snapshot.get("day_key") or today_key()), "bot", snapshot)
    except Exception:
        pass


def clear_llm_task_metrics_for_tests() -> None:
    global _day_key, _hydrated  # noqa: PLW0603
    with _lock:
        _day_key = today_key()
        _hydrated = True
        _counters.clear()

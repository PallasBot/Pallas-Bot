"""LLM runtime 调试：request snapshot 与 trace 落盘。"""

from __future__ import annotations

import copy
import json
import os
import re
import socket
import stat
import threading
import time
import uuid
from pathlib import Path  # noqa: TC003
from typing import Any

from nonebot import logger

from pallas.core.foundation.fs_lock import append_regular_file, try_interprocess_file_lock
from pallas.core.foundation.logging import log_rate_limited
from pallas.core.foundation.paths import plugin_data_dir
from pallas.product.llm.reply_grounding import VISION_INPUTS

_RETIRED_PERSONA_DEBUG_SECTION_RE = re.compile(
    r"(?ms)^【(?:本轮牛格塑形|情境触发|语料收尾参考|收尾变化参考)】.*?(?=^【|\Z)"
)
_RETIRED_PERSONA_DEBUG_SECTION_NAMES = ("本轮牛格塑形", "情境触发", "语料收尾参考", "收尾变化参考")
_RETIRED_PERSONA_DEBUG_FIELDS = ("dynamic_expression", "compare_note", "corpus_ending")
_TRACE_STATUSES = frozenset({
    "success",
    "skipped",
    "budget_exhausted",
    "failed",
    "required_tool_missing",
    "required_tool_failed",
    "max_rounds",
})
_CALLBACK_STATUSES = frozenset({"success", "failed"})
_TRACE_FINAL_STAGES = frozenset({
    "generate",
    "budget_exhausted",
    "final_answer",
    "required_tool_missing",
    "required_tool_failed",
    "chat.reply",
    "silence_after_side_effect",
    "budget_truncated",
    "max_rounds_fallback",
})
_TRACE_REPLY_SOURCES = (_TRACE_FINAL_STAGES - {"budget_exhausted", "final_answer"}) | {"wake_receipt"}
_TRACE_SKIP_REASONS = frozenset({"global_disabled_after_submit", "scope_disabled_after_submit"})
_TRACE_BUDGET_REASONS = frozenset({"deadline_exceeded", "http_attempts_exhausted"})
_TRACE_ERROR_CLASSES = frozenset({
    "APIConnectionError",
    "APIError",
    "APIStatusError",
    "APITimeoutError",
    "AuthenticationError",
    "BadRequestError",
    "ConnectionError",
    "ConnectError",
    "ConnectTimeout",
    "Exception",
    "FileNotFoundError",
    "HTTPError",
    "HTTPStatusError",
    "InternalServerError",
    "KeyError",
    "LookupError",
    "NotFoundError",
    "OtherError",
    "OSError",
    "PermissionError",
    "PermissionDeniedError",
    "RateLimitError",
    "ReadTimeout",
    "RequestError",
    "RuntimeError",
    "TimeoutError",
    "TimeoutException",
    "TypeError",
    "UnprocessableEntityError",
    "ValueError",
    "ValidationError",
    "WriteTimeout",
})
_TRACE_COUNTERS = frozenset({
    "tool_call_count",
    "tool_retry_count",
    "proposed_tool_call_count",
    "successful_query_call_count",
    "successful_side_effect_call_count",
    "dispatched_command_count",
    "successful_delivery_call_count",
    "failed_tool_call_count",
    "query_tool_failed_count",
    "query_tool_empty_count",
    "query_tool_hit_count",
    "duplicate_tool_call_blocked",
    "query_budget_blocked",
    "tool_schema_count",
    "budget_http_attempts_used",
    "budget_http_attempts_max",
    "budget_completed_tool_calls",
})
_TRACE_FLAGS = frozenset({
    "semantic_protocol_direct",
    "tool_loop_enabled",
    "budget_exhausted",
    "side_effect_started",
    "query_evidence",
    "web_evidence",
})
_TRACE_DURATION_FIELDS = frozenset({"generate", "output_firewall", "total", "pre_submit"})
_TRACE_PRE_SUBMIT_STAGES = frozenset({"routing_and_persona", "history", "context", "task_registration", "submit"})
_TRACE_PRE_SUBMIT_CONTEXT_STAGES = frozenset({
    "before_turn_decision",
    "turn_decision",
    "direct_context",
    "memory",
    "knowledge",
    "relationship",
    "person_facts",
    "mid_term",
    "last_assistant_reply",
    "login_nickname",
})
_TRACE_SNAPSHOT_ID_RE = re.compile(r"reqsnap_[0-9a-f]{16}")
_TRACE_SHARD_NAME = re.compile(r"runtime_traces-(\d{4}-\d{2}-\d{2})-v2-[a-zA-Z0-9_-]+\.jsonl")
_TRACE_MAX_COUNT = 1_000_000
_TRACE_MAX_DURATION_MS = 86_400_000
_SNAPSHOT_WRITE_LOCK = threading.RLock()
_SNAPSHOT_SHARD_DAY = ""
_SNAPSHOT_SHARD_ID = ""
_TRACE_WRITE_LOCK = threading.RLock()
_TRACE_SHARD_DAY = ""
_TRACE_SHARD_ID = ""


def runtime_debug_dir() -> Path:
    path = plugin_data_dir("pb_webui", create=True) / "llm_runtime"
    path.mkdir(parents=True, exist_ok=True)
    return path


def request_snapshot_path() -> Path:
    """Legacy snapshot path, retained for explicit historical tools."""
    return runtime_debug_dir() / "request_snapshots.jsonl"


def request_snapshot_write_path(created_at: int | None = None) -> Path:
    global _SNAPSHOT_SHARD_DAY, _SNAPSHOT_SHARD_ID

    host = re.sub(r"[^a-zA-Z0-9_-]+", "_", socket.gethostname())[:48] or "host"
    timestamp = int(time.time()) if created_at is None else created_at
    day = time.strftime("%Y-%m-%d", time.localtime(timestamp))
    with _SNAPSHOT_WRITE_LOCK:
        if day != _SNAPSHOT_SHARD_DAY:
            _SNAPSHOT_SHARD_DAY = day
            _SNAPSHOT_SHARD_ID = uuid.uuid4().hex[:12]
        return runtime_debug_dir() / f"request_snapshots-{day}-v2-{host}-{os.getpid()}-{_SNAPSHOT_SHARD_ID}.jsonl"


def request_snapshot_paths() -> list[Path]:
    root = runtime_debug_dir()
    paths = [root / "request_snapshots.jsonl"]
    paths.extend(sorted(root.glob("request_snapshots-*-v2-*.jsonl")))
    return [path for path in paths if path.is_file()]


def runtime_trace_path() -> Path:
    return runtime_debug_dir() / "runtime_traces.jsonl"


def runtime_trace_write_path(created_at: int | None = None) -> Path:
    global _TRACE_SHARD_DAY, _TRACE_SHARD_ID

    host = re.sub(r"[^a-zA-Z0-9_-]+", "_", socket.gethostname())[:48] or "host"
    timestamp = int(time.time()) if created_at is None else created_at
    day = time.strftime("%Y-%m-%d", time.localtime(timestamp))
    with _TRACE_WRITE_LOCK:
        if day != _TRACE_SHARD_DAY:
            _TRACE_SHARD_DAY = day
            _TRACE_SHARD_ID = uuid.uuid4().hex[:12]
        return (
            runtime_debug_dir()
            / "runtime_traces"
            / "v2"
            / f"runtime_traces-{day}-v2-{host}-{os.getpid()}-{_TRACE_SHARD_ID}.jsonl"
        )


def runtime_trace_paths() -> list[Path]:
    legacy = runtime_trace_path()
    trace_parent = legacy.parent / "runtime_traces"
    root = trace_parent / "v2"
    try:
        if not stat.S_ISDIR(trace_parent.lstat().st_mode) or not stat.S_ISDIR(root.lstat().st_mode):
            return [legacy]
        entries = sorted(root.iterdir())
    except FileNotFoundError:
        return [legacy]
    except OSError:
        logger.exception("Failed to list runtime trace directory [{}]", root.name)
        raise

    paths = [legacy]
    for path in entries:
        match = _TRACE_SHARD_NAME.fullmatch(path.name)
        if match is None:
            continue
        try:
            time.strptime(match.group(1), "%Y-%m-%d")
            if stat.S_ISREG(path.lstat().st_mode):
                paths.append(path)
        except ValueError:
            continue
        except FileNotFoundError:
            continue
        except OSError:
            logger.exception("Failed to inspect runtime trace shard [{}]", path.name)
            raise
    return paths


def select_pool_observation_path() -> Path:
    return runtime_debug_dir() / "select_pool_observations.jsonl"


def append_select_pool_observation(
    *,
    bot_id: int,
    group_id: int,
    user_id: int,
    source: str,
    diag: dict[str, Any],
) -> None:
    row = {
        "created_at": int(time.time()),
        "bot_id": int(bot_id),
        "group_id": int(group_id),
        "user_id": int(user_id),
        "source": str(source or ""),
        "diag": diag,
    }
    with select_pool_observation_path().open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def _preview_text(text: str, *, limit: int = 160) -> str:
    plain = str(text or "").strip()
    if len(plain) <= limit:
        return plain
    return plain[: limit - 1].rstrip() + "…"


def _last_user_message(messages: list[dict[str, Any]]) -> str:
    for item in reversed(messages):
        if str(item.get("role") or "").strip().lower() == "user":
            return str(item.get("content") or "").strip()
    return ""


def build_stage_inputs(
    *,
    system_prompt: str,
    messages: list[dict[str, Any]],
    metadata: dict[str, Any],
) -> dict[str, Any]:
    from pallas.product.persona.shaping_observe import build_persona_shaping_summary

    tool_catalog = metadata.get("tool_catalog") if isinstance(metadata.get("tool_catalog"), dict) else {}
    tools = tool_catalog.get("tools") if isinstance(tool_catalog.get("tools"), list) else []
    hybrid_trace = (
        metadata.get("hybrid_retrieval_trace") if isinstance(metadata.get("hybrid_retrieval_trace"), dict) else {}
    )
    last_user_text = _last_user_message(messages)
    base = {
        "message_count": len(messages),
        "last_user_message": _preview_text(last_user_text),
        "system_prompt_preview": _preview_text(system_prompt, limit=220),
    }
    return {
        "plan": {
            **base,
            "agent_stage_plan": list(metadata.get("agent_stage_plan") or []),
        },
        "retrieve": {
            "query_text": _preview_text(last_user_text),
            "sources": list(hybrid_trace.get("sources") or []),
            "memory": hybrid_trace.get("memory") or {},
            "knowledge": hybrid_trace.get("knowledge") or {},
            "relationship": hybrid_trace.get("relationship") or {},
        },
        "tool_loop": {
            "turn_tool_policy": metadata.get("turn_tool_policy"),
            "candidate_tool_count": metadata.get("candidate_tool_count"),
            "selection_source": metadata.get("selection_source"),
            "required": metadata.get("tool_choice_prefer") == "required",
            "tools_enabled": bool(metadata.get("tools_enabled")),
            "tool_schema_count": int(metadata.get("tool_schema_count") or len(tools)),
            "tool_names": [
                str(
                    item.get("name")
                    or ((item.get("function") or {}).get("name") if isinstance(item.get("function"), dict) else "")
                    or ""
                ).strip()
                for item in tools
                if isinstance(item, dict)
                and str(
                    item.get("name")
                    or ((item.get("function") or {}).get("name") if isinstance(item.get("function"), dict) else "")
                    or ""
                ).strip()
            ][:24],
        },
        "generate": {
            **base,
            "mode": metadata.get("mode"),
            "task": metadata.get("task"),
            "persona_shaping": build_persona_shaping_summary(
                metadata,
                system_prompt=system_prompt,
                task=str(metadata.get("task") or ""),
            ),
        },
    }


def append_request_snapshot(
    *,
    enabled: bool = False,
    request_id: str,
    task: str,
    system_prompt: str,
    messages: list[dict[str, Any]],
    metadata: dict[str, Any],
) -> str | None:
    if not enabled:
        return None
    snapshot_id = f"reqsnap_{uuid.uuid4().hex[:16]}"
    created_at = int(time.time())
    thread_lock_acquired = False
    try:
        stage_inputs = build_stage_inputs(
            system_prompt=system_prompt,
            messages=messages,
            metadata=metadata,
        )
        row = {
            "request_snapshot_id": snapshot_id,
            "request_id": request_id,
            "created_at": created_at,
            "task": task,
            "system_prompt": system_prompt,
            "messages": messages,
            "agent_stage_plan": list(metadata.get("agent_stage_plan") or []),
            "stage_inputs": stage_inputs,
            "tool_catalog": metadata.get("tool_catalog") or {},
            "persona_shaping": stage_inputs["generate"]["persona_shaping"],
            "metadata_subset": {
                "task": metadata.get("task"),
                "mode": metadata.get("mode"),
                "bot_id": metadata.get("bot_id"),
                "group_id": metadata.get("group_id"),
                "user_id": metadata.get("user_id"),
                "persona_shaping_active": metadata.get("persona_shaping_active"),
            },
        }
        line = json.dumps(row, ensure_ascii=False) + "\n"
        lock_deadline = time.monotonic() + 0.05
        thread_lock_acquired = _SNAPSHOT_WRITE_LOCK.acquire(timeout=max(0.0, lock_deadline - time.monotonic()))
        if not thread_lock_acquired:
            raise TimeoutError("runtime snapshot thread lock is busy")
        path = request_snapshot_write_path(created_at)
        with try_interprocess_file_lock(
            path.parent / ".shards.lock",
            timeout_sec=max(0.0, lock_deadline - time.monotonic()),
        ) as acquired:
            if not acquired:
                raise BlockingIOError("runtime snapshot shard lock is busy")
            append_regular_file(path, line)
    except Exception as exc:
        log_rate_limited(
            logger,
            "warning",
            "llm_runtime_debug_snapshot",
            "LLM runtime debug snapshot skipped for request [{}], exception [{}]",
            request_id,
            type(exc).__name__,
        )
        return None
    finally:
        if thread_lock_acquired:
            _SNAPSHOT_WRITE_LOCK.release()
    return snapshot_id


def append_runtime_trace(*, request_id: str, trace: dict[str, Any]) -> None:
    thread_lock_acquired = False
    lock_deadline = time.monotonic() + 0.05
    try:
        created_at = int(time.time())
        safe_trace = _sanitize_runtime_trace(trace)
        if not safe_trace:
            safe_trace = {"trace_state": "content_redacted"}
        row = {
            "request_id": request_id,
            "request_snapshot_id": _safe_snapshot_id(trace.get("request_snapshot_id")),
            "created_at": created_at,
            "trace": safe_trace,
        }
        line = json.dumps(row, ensure_ascii=False) + "\n"
        thread_lock_acquired = _TRACE_WRITE_LOCK.acquire(timeout=max(0.0, lock_deadline - time.monotonic()))
        if not thread_lock_acquired:
            raise TimeoutError("runtime trace thread lock is busy")
        path = runtime_trace_write_path(created_at)
        for directory in (path.parent.parent, path.parent):
            directory.mkdir(exist_ok=True)
            if not stat.S_ISDIR(directory.lstat().st_mode):
                raise OSError("runtime trace directory is not a real directory")
        with try_interprocess_file_lock(
            path.parent / ".shards.lock",
            timeout_sec=max(0.0, lock_deadline - time.monotonic()),
        ) as acquired:
            if not acquired:
                raise BlockingIOError("runtime trace shard lock is busy")
            append_regular_file(path, line)
    except Exception as exc:
        log_rate_limited(
            logger,
            "warning",
            "llm_runtime_debug_trace",
            "LLM runtime debug trace skipped for request [{}], exception [{}]",
            request_id,
            type(exc).__name__,
        )
    finally:
        if thread_lock_acquired:
            _TRACE_WRITE_LOCK.release()


def _safe_snapshot_id(value: object) -> str | None:
    return value if isinstance(value, str) and _TRACE_SNAPSHOT_ID_RE.fullmatch(value) else None


def _bounded_int(value: object, *, maximum: int) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return min(max(0, value), maximum)


def _safe_trace_summary(source: dict[str, Any], *, include_callback_status: bool = False) -> dict[str, Any]:
    safe: dict[str, Any] = {}
    enum_fields = {
        "status": _TRACE_STATUSES,
        "final_stage": _TRACE_FINAL_STAGES,
        "reply_source": _TRACE_REPLY_SOURCES,
        "skip_reason": _TRACE_SKIP_REASONS,
        "budget_exhaust_reason": _TRACE_BUDGET_REASONS,
        "vision_input": VISION_INPUTS,
    }
    if include_callback_status:
        enum_fields["callback_status"] = _CALLBACK_STATUSES
    for field, allowed in enum_fields.items():
        value = source.get(field)
        if isinstance(value, str) and value in allowed:
            safe[field] = value
    error_class = source.get("error_class")
    if isinstance(error_class, str) and error_class:
        safe["error_class"] = error_class if error_class in _TRACE_ERROR_CLASSES else "OtherError"
    snapshot_id = _safe_snapshot_id(source.get("request_snapshot_id"))
    if snapshot_id is not None:
        safe["request_snapshot_id"] = snapshot_id
    for field in _TRACE_COUNTERS:
        value = _bounded_int(source.get(field), maximum=_TRACE_MAX_COUNT)
        if value is not None:
            safe[field] = value
    for field in _TRACE_FLAGS:
        value = source.get(field)
        if isinstance(value, bool):
            safe[field] = value
    return safe


def _display_count(value: object) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def _safe_duration_map(value: object, allowed_fields: frozenset[str]) -> dict[str, int]:
    if not isinstance(value, dict):
        return {}
    safe: dict[str, int] = {}
    for field in sorted(allowed_fields):
        duration = _bounded_int(value.get(field), maximum=_TRACE_MAX_DURATION_MS)
        if duration is not None:
            safe[field] = duration
    return safe


def _sanitize_runtime_trace(trace: dict[str, Any]) -> dict[str, Any]:
    safe = _safe_trace_summary(trace, include_callback_status=True)
    for field, allowed in (
        ("stage_durations_ms", _TRACE_DURATION_FIELDS),
        ("pre_submit_stage_durations_ms", _TRACE_PRE_SUBMIT_STAGES),
        ("pre_submit_context_durations_ms", _TRACE_PRE_SUBMIT_CONTEXT_STAGES),
    ):
        durations = _safe_duration_map(trace.get(field), allowed)
        if durations:
            safe[field] = durations
    raw_agent_trace = trace.get("agent_trace")
    if isinstance(raw_agent_trace, dict):
        safe["agent_trace"] = _safe_trace_summary(raw_agent_trace)
    elif "agent_trace" in trace and raw_agent_trace is None:
        safe["agent_trace"] = None
    if safe.get("callback_status") and safe.keys() <= {"status", "callback_status"}:
        safe["trace_state"] = "content_redacted"
    return safe


def _tool_names_from_catalog(tools: list[Any]) -> list[str]:
    names: list[str] = []
    for item in tools:
        if not isinstance(item, dict):
            continue
        fn = item.get("function") if isinstance(item.get("function"), dict) else {}
        name = str(item.get("name") or fn.get("name") or "").strip()
        if name and name not in names:
            names.append(name)
    return names[:24]


def build_tool_trace_ui(
    *,
    snapshot: dict[str, Any] | None,
    agent_trace: dict[str, Any] | None,
) -> dict[str, Any]:
    """WebUI 工具轨迹摘要：下发 schema + 实际调用轮次。"""
    catalog: dict[str, Any] = {}
    stage_tool: dict[str, Any] = {}
    if isinstance(snapshot, dict):
        raw_catalog = snapshot.get("tool_catalog")
        if isinstance(raw_catalog, dict):
            catalog = raw_catalog
        stage_inputs = snapshot.get("stage_inputs")
        if isinstance(stage_inputs, dict):
            raw_stage = stage_inputs.get("tool_loop")
            if isinstance(raw_stage, dict):
                stage_tool = raw_stage
    tools = catalog.get("tools") if isinstance(catalog.get("tools"), list) else []
    catalog_names = _tool_names_from_catalog(tools)
    trace = agent_trace if isinstance(agent_trace, dict) else {}
    names = [
        str(item).strip()
        for item in list(trace.get("tool_names") or stage_tool.get("tool_names") or catalog_names)
        if str(item).strip()
    ][:24]
    selection = catalog.get("selection") if isinstance(catalog.get("selection"), dict) else {}
    callback_status = trace.get("callback_status")
    return {
        "tools_enabled": bool(stage_tool.get("tools_enabled") or names or tools),
        "tool_schema_count": _display_count(
            trace.get("tool_schema_count") or stage_tool.get("tool_schema_count") or len(tools) or len(names) or 0
        ),
        "tool_names": names,
        "selection": selection,
        "tool_call_count": _display_count(trace.get("tool_call_count")),
        "status": (
            callback_status
            if isinstance(callback_status, str) and callback_status in _CALLBACK_STATUSES
            else trace.get("status")
        ),
        "agent_trace": trace or None,
    }


def load_runtime_debug_bundle(*, request_id: str) -> dict[str, Any]:
    snapshot = find_request_snapshot(request_id=request_id)
    trace_row = find_runtime_trace(request_id=request_id)
    persona_shaping: dict[str, Any] | None = None
    if isinstance(snapshot, dict):
        raw = snapshot.get("persona_shaping")
        if isinstance(raw, dict):
            persona_shaping = raw
        else:
            from pallas.product.persona.shaping_observe import build_persona_shaping_summary

            persona_shaping = build_persona_shaping_summary(
                snapshot.get("metadata_subset") if isinstance(snapshot.get("metadata_subset"), dict) else {},
                system_prompt=str(snapshot.get("system_prompt") or ""),
                task=str(snapshot.get("task") or ""),
            )
    trace = (trace_row or {}).get("trace") if isinstance(trace_row, dict) else None
    return {
        "request_id": request_id,
        "snapshot": snapshot,
        "trace": trace,
        "persona_shaping": persona_shaping,
        "tool_trace": build_tool_trace_ui(
            snapshot=snapshot if isinstance(snapshot, dict) else None,
            agent_trace=trace if isinstance(trace, dict) else None,
        ),
    }


def build_runtime_debug_webui_view(bundle: dict[str, Any]) -> dict[str, Any]:
    """Hide retired prompt-shaping details from the console without changing replay input."""
    view = copy.deepcopy(bundle)
    snapshot = view.get("snapshot")
    removed_sections: list[str] = []
    removed_summary_fields: set[str] = set()
    if isinstance(snapshot, dict):
        system_prompt = snapshot.get("system_prompt")
        removed_sections = _retired_persona_debug_sections(system_prompt)
        snapshot["system_prompt"] = _strip_retired_persona_debug_sections(system_prompt)
        removed_summary_fields.update(_sanitize_persona_shaping_summary(snapshot.get("persona_shaping")))
        stage_inputs = snapshot.get("stage_inputs")
        if isinstance(stage_inputs, dict):
            generate = stage_inputs.get("generate")
            if isinstance(generate, dict):
                removed_summary_fields.update(_sanitize_persona_shaping_summary(generate.get("persona_shaping")))
    removed_summary_fields.update(_sanitize_persona_shaping_summary(view.get("persona_shaping")))
    view["debug_view"] = {
        "retired_persona_cleanup": {
            "system_prompt_sections": removed_sections,
            "persona_summary_fields": sorted(removed_summary_fields),
        }
    }
    return view


def _strip_retired_persona_debug_sections(value: object) -> str:
    return _RETIRED_PERSONA_DEBUG_SECTION_RE.sub("", str(value or "")).strip()


def _retired_persona_debug_sections(value: object) -> list[str]:
    plain = str(value or "")
    return [name for name in _RETIRED_PERSONA_DEBUG_SECTION_NAMES if f"【{name}】" in plain]


def _sanitize_persona_shaping_summary(value: object) -> tuple[str, ...]:
    if not isinstance(value, dict):
        return ()
    removed: list[str] = []
    for field in _RETIRED_PERSONA_DEBUG_FIELDS:
        if field in value:
            value.pop(field)
            removed.append(field)
    affect_block = str(value.get("affect_block") or "").strip()
    variation_hint = str(value.get("variation_hint") or "").strip()
    if affect_block.startswith("【本轮牛格塑形】"):
        for field in ("affect_block", "lines"):
            if field in value:
                value.pop(field)
                removed.append(field)
        affect_block = ""
    if variation_hint.startswith("【收尾变化参考】"):
        if "variation_hint" in value:
            value.pop("variation_hint")
            removed.append("variation_hint")
        variation_hint = ""
    if "persona_shaping_active" in value:
        value["persona_shaping_active"] = bool(affect_block or variation_hint)
    return tuple(removed)


def build_replay_payload(*, request_id: str, mode: str = "mock_tools") -> dict[str, Any]:
    snapshot = find_request_snapshot(request_id=request_id)
    if not isinstance(snapshot, dict):
        return {"request_id": request_id, "mode": mode, "error": "snapshot_not_found"}
    trace_row = find_runtime_trace(request_id=request_id)
    trace = trace_row.get("trace") if isinstance(trace_row, dict) else None
    return {
        "request_id": request_id,
        "request_snapshot_id": snapshot.get("request_snapshot_id"),
        "mode": mode,
        "task": snapshot.get("task"),
        "system_prompt": snapshot.get("system_prompt"),
        "messages": snapshot.get("messages"),
        "agent_stage_plan": snapshot.get("agent_stage_plan"),
        "stage_inputs": snapshot.get("stage_inputs") or {},
        "tool_catalog": snapshot.get("tool_catalog"),
        "metadata_subset": snapshot.get("metadata_subset"),
        "persona_shaping": snapshot.get("persona_shaping"),
        "trace": trace,
    }


def request_id_filter(request_id: str) -> bytes:
    # 只预筛聊天请求的 ULID，旧格式保留原来的解析和类型转换。
    return request_id.encode("ascii") if re.fullmatch(r"[0-9A-HJKMNP-TV-Z]{26}", request_id) else b""


def find_request_snapshot(*, request_id: str) -> dict[str, Any] | None:
    matched: dict[str, Any] | None = None
    needle = request_id_filter(request_id)
    for path in request_snapshot_paths():
        try:
            handle = path.open("rb")
        except FileNotFoundError:
            continue
        except OSError:
            logger.exception("Failed to open runtime request snapshot file [{}]", path.name)
            raise
        try:
            with handle:
                for raw_line in handle:
                    if needle not in raw_line and b"\\u" not in raw_line:
                        continue
                    try:
                        line = raw_line.decode("utf-8").strip()
                    except UnicodeDecodeError:
                        continue
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(row, dict) and str(row.get("request_id") or "") == request_id:
                        matched = row
        except OSError:
            logger.exception("Failed to read runtime request snapshot file [{}]", path.name)
            raise
    return matched


def find_runtime_trace(*, request_id: str) -> dict[str, Any] | None:
    matched: dict[str, Any] | None = None
    needle = request_id_filter(request_id)
    matched_priority: tuple[bool, int, bool, int, int] | None = None
    for path_index, path in enumerate(runtime_trace_paths()):
        try:
            handle = path.open("rb")
        except FileNotFoundError:
            continue
        except OSError:
            logger.exception("Failed to open runtime trace file [{}]", path.name)
            raise
        try:
            with handle:
                for line_index, raw_line in enumerate(handle):
                    if needle not in raw_line and b"\\u" not in raw_line:
                        continue
                    try:
                        line = raw_line.decode("utf-8").strip()
                    except UnicodeDecodeError:
                        continue
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(row, dict) and str(row.get("request_id") or "") == request_id:
                        created_at = row.get("created_at")
                        has_created_at = type(created_at) is int and 0 <= created_at <= 2**63 - 1
                        priority = (
                            has_created_at,
                            created_at if has_created_at else 0,
                            path_index > 0,
                            path_index,
                            line_index,
                        )
                        if matched_priority is None or priority >= matched_priority:
                            matched = row
                            matched_priority = priority
        except OSError:
            logger.exception("Failed to read runtime trace file [{}]", path.name)
            raise
    return matched

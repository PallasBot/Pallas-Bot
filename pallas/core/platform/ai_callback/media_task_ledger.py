"""媒体任务观测账本：记录提交、回调与投递结果，供控制台查询。"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import time
from contextlib import contextmanager
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Any

from pallas.core.foundation.fs_lock import atomic_write_text, interprocess_file_lock
from pallas.core.foundation.paths import plugin_data_dir
from pallas.core.platform.ai_callback.task_types import MEDIA_EXECUTION_FAILURES, MEDIA_TASK_TYPES

if TYPE_CHECKING:
    from collections.abc import Generator

_DEFAULT_RETENTION_SEC = 14 * 86_400
_DEFAULT_MAX_RECORDS = 1_000
_DEFAULT_ACTIVE_TIMEOUT_SEC = 3_600
_DEFAULT_DELIVERY_TIMEOUT_SEC = 300
_RECONCILE_GRACE_SEC = 300
_DETAIL_KEYS = (
    "song_id",
    "song_name",
    "song_artist",
    "speaker",
    "chunk_index",
    "key",
    "text_chars",
    "prompt_chars",
    "voice_only",
    "parent_task_type",
    "message_id",
)
_RESULT_KEYS = (
    "file_size",
    "song_id",
    "chunk_index",
    "key",
    "queue_wait_ms",
    "task_runtime_ms",
    "remote_task_id",
    "attempt",
    "failure_detail",
)
_ACTIVE_STATES = frozenset({"submitted", "queued", "running", "delivering"})
_TERMINAL_STATES = frozenset({"succeeded", "failed", "cancelled", "timeout", "interrupted"})
MEDIA_PROGRESS_STAGES = frozenset({
    "queued",
    "download",
    "slice",
    "separate",
    "svc",
    "mix",
    "splice",
    "synthesize",
    "select_song",
    "load_song",
    "cache_hit",
    "load_model",
    "worker",
})
LOCAL_DRAW_PROGRESS_STAGES = frozenset({
    "draw_references",
    "draw_generation",
    "draw_edit",
    "draw_download",
    "draw_delivery",
})
_MAX_PROGRESS_STAGES = 100

_STORE_LOCK = Lock()


class MediaTaskLedgerError(RuntimeError):
    """媒体任务账本读写失败。"""


def media_task_store_path() -> Path:
    env_dir = str(os.environ.get("PALLAS_DATA_DIR") or "").strip()
    if env_dir:
        path = Path(env_dir) / "pallas_llm" / "media_tasks.json"
    else:
        path = plugin_data_dir("pb_webui", create=True) / "pallas_llm" / "media_tasks.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def media_task_retention_sec() -> float:
    raw = str(os.environ.get("PALLAS_MEDIA_TASK_RETENTION_SEC") or "").strip()
    try:
        value = float(raw) if raw else float(_DEFAULT_RETENTION_SEC)
    except ValueError:
        value = float(_DEFAULT_RETENTION_SEC)
    return max(300.0, value)


def media_task_active_timeout_sec() -> float:
    raw = str(os.environ.get("PALLAS_MEDIA_TASK_TIMEOUT_SEC") or "").strip()
    try:
        value = float(raw) if raw else float(_DEFAULT_ACTIVE_TIMEOUT_SEC)
    except ValueError:
        value = float(_DEFAULT_ACTIVE_TIMEOUT_SEC)
    return max(60.0, value)


def media_task_delivery_timeout_sec() -> float:
    """Claim-to-completion budget; never reuse the pre-claim silence/registry TTL."""
    # NoneBot OneBot API uses driver config api_timeout (default 30s).
    # Allow a minimum 2 minutes for file decoding, tracking and pre/post-send work.
    try:
        from nonebot import get_driver

        api_timeout = get_driver().config.api_timeout
        send_budget = float(api_timeout) if api_timeout is not None else 0.0
    except (RuntimeError, AttributeError, TypeError, ValueError):
        send_budget = 30.0
    if not math.isfinite(send_budget) or send_budget < 0:
        send_budget = 30.0
    raw = str(os.environ.get("PALLAS_MEDIA_TASK_DELIVERY_TIMEOUT_SEC") or "").strip()
    try:
        configured = float(raw) if raw else float(_DEFAULT_DELIVERY_TIMEOUT_SEC)
    except ValueError:
        configured = float(_DEFAULT_DELIVERY_TIMEOUT_SEC)
    if not math.isfinite(configured):
        configured = float(_DEFAULT_DELIVERY_TIMEOUT_SEC)
    return max(60.0, configured, send_budget + 120.0)


def _origin_digest(value: Any) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) else None


def _finite_time(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value >= 0 else None


def media_task_max_records() -> int:
    raw = str(os.environ.get("PALLAS_MEDIA_TASK_MAX_RECORDS") or "").strip()
    try:
        value = int(raw) if raw else _DEFAULT_MAX_RECORDS
    except ValueError:
        value = _DEFAULT_MAX_RECORDS
    return max(50, min(value, 5000))


def _is_work_process() -> bool:
    return str(os.environ.get("PALLAS_BOT_ROLE") or "").strip().lower() == "work"


@contextmanager
def _locked_store() -> Generator[Path, None, None]:
    try:
        path = media_task_store_path()
        with _STORE_LOCK, interprocess_file_lock(path.with_suffix(".lock")):
            yield path
    except MediaTaskLedgerError:
        raise
    except OSError as exc:
        raise MediaTaskLedgerError("媒体任务存储不可用") from exc


def _load_records(path: Path) -> list[dict[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except UnicodeDecodeError as exc:
        raise MediaTaskLedgerError("媒体任务存储编码无效") from exc
    except OSError as exc:
        raise MediaTaskLedgerError("媒体任务存储读取失败") from exc
    try:
        raw = json.loads(text)
    except ValueError as exc:
        raise MediaTaskLedgerError("媒体任务存储内容无效") from exc
    if not isinstance(raw, list):
        raise MediaTaskLedgerError("媒体任务存储内容无效")
    return [item for item in raw if isinstance(item, dict) and str(item.get("request_id") or "").strip()]


def _save_records(path: Path, records: list[dict[str, Any]]) -> None:
    try:
        atomic_write_text(path, json.dumps(records, ensure_ascii=False, separators=(",", ":")) + "\n")
    except (OSError, TypeError, ValueError) as exc:
        raise MediaTaskLedgerError("媒体任务存储写入失败") from exc


def _int_or_none(raw: Any, *, minimum: int = 0) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value >= minimum else None


def _safe_scalar(raw: Any) -> Any:
    if raw is None or isinstance(raw, (bool, int)):
        return raw
    if isinstance(raw, float):
        return raw if math.isfinite(raw) else None
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    return text[:160]


def _safe_details(source: dict[str, Any], keys: tuple[str, ...] = _DETAIL_KEYS) -> dict[str, Any]:
    details: dict[str, Any] = {}
    for key in keys:
        if key not in source:
            continue
        raw = source.get(key)
        if key == "song_artist" and not isinstance(raw, str):
            continue
        value = _safe_scalar(raw)
        if value is not None:
            details[key] = value
    return details


def _normalize_record(raw: dict[str, Any]) -> dict[str, Any] | None:
    request_id = str(raw.get("request_id") or "").strip()
    capability = str(raw.get("capability") or "").strip()
    bot_id = _int_or_none(raw.get("bot_id"), minimum=1)
    if not request_id or capability not in MEDIA_TASK_TYPES or bot_id is None:
        return None
    now = time.time()
    submitted_at = float(raw.get("submitted_at") or now)
    state = str(raw.get("state") or "submitted").strip()
    if state not in _ACTIVE_STATES | _TERMINAL_STATES:
        state = "submitted"
    group_id = _int_or_none(raw.get("group_id"), minimum=0)
    user_id = _int_or_none(raw.get("user_id"), minimum=1)
    stages_raw = raw.get("stages")
    stages: list[dict[str, Any]] = []
    if isinstance(stages_raw, list):
        for stage in stages_raw:
            if not isinstance(stage, dict):
                continue
            event = str(stage.get("event") or "").strip()
            if not event:
                continue
            stage_row: dict[str, Any] = {
                "event": event,
                "at": float(stage.get("at") or submitted_at),
                "detail": _safe_scalar(stage.get("detail")),
            }
            status = str(stage.get("status") or "").strip()
            if status:
                stage_row["status"] = status[:32]
            stage_row.update({
                k: stage[k]
                for k in ("event_id", "occurred_at", "attempt", "failure_class", "failure_detail")
                if k in stage
            })
            stages.append(stage_row)
    if not stages:
        stages.append({"event": "submitted", "at": submitted_at, "detail": None})
    details = raw.get("details")
    return {
        "request_id": request_id,
        "capability": capability,
        "state": state,
        "bot_id": bot_id,
        "group_id": group_id if group_id is not None else 0,
        "user_id": user_id,
        "submitted_at": submitted_at,
        "callback_received_at": float(raw["callback_received_at"])
        if raw.get("callback_received_at") is not None
        else None,
        "delivery_started_at": _finite_time(raw.get("delivery_started_at")),
        "delivery_finished_at": _finite_time(raw.get("delivery_finished_at")),
        "processing_id": raw.get("processing_id"),
        "last_reconciled_at": _finite_time(raw.get("last_reconciled_at")),
        "media_submit_origin": _origin_digest(raw.get("media_submit_origin")),
        "local_draw_deadline": _finite_time(raw.get("local_draw_deadline")) if capability == "draw" else None,
        "finished_at": float(raw["finished_at"]) if raw.get("finished_at") is not None else None,
        "updated_at": float(raw.get("updated_at") or submitted_at),
        "failure_class": str(raw["failure_class"]) if raw.get("failure_class") else None,
        "error": str(raw["error"])[:500] if raw.get("error") else None,
        "error_logged": raw.get("error_logged") is True,
        "hard_timeout": raw.get("hard_timeout") is True,
        "observed_remote_terminal": raw.get("observed_remote_terminal") is True,
        "details": details if isinstance(details, dict) else {},
        "stages": stages,
    }


def _append_stage(
    record: dict[str, Any],
    event: str,
    at: float,
    detail: str | None = None,
    status: str | None = None,
    *,
    metadata: dict[str, Any] | None = None,
) -> bool:
    stages = record.setdefault("stages", [])
    if not isinstance(stages, list):
        stages = []
        record["stages"] = stages
    meta = metadata or {}
    event_id = meta.get("event_id")
    if event_id and any(row.get("event_id") == event_id for row in stages if isinstance(row, dict)):
        return False
    if (
        stages
        and isinstance(stages[-1], dict)
        and stages[-1].get("event") == event
        and stages[-1].get("detail") == detail
        and stages[-1].get("status") == status
        and stages[-1].get("attempt") == meta.get("attempt")
        and stages[-1].get("failure_class") == meta.get("failure_class")
    ):
        return False
    if (
        event == "stage"
        and sum(row.get("event") == "stage" for row in stages if isinstance(row, dict)) >= _MAX_PROGRESS_STAGES
    ):
        return False
    entry: dict[str, Any] = {"event": event, "at": at, "detail": detail, **meta}
    if status is not None:
        entry["status"] = status
    stages.append(entry)
    return True


def _new_record(task_id: str, task_status: dict[str, Any], now: float) -> dict[str, Any] | None:
    capability = str(task_status.get("task_type") or "").strip()
    if capability not in MEDIA_TASK_TYPES:
        return None
    bot_id = _int_or_none(task_status.get("bot_id"), minimum=1)
    if bot_id is None:
        return None
    raw_start = task_status.get("start_time")
    submitted_at = float(raw_start) if isinstance(raw_start, (int, float)) and not isinstance(raw_start, bool) else now
    group_id = _int_or_none(task_status.get("group_id"), minimum=0)
    user_id = _int_or_none(task_status.get("user_id"), minimum=1)
    return {
        "request_id": task_id,
        "capability": capability,
        "state": "submitted",
        "bot_id": bot_id,
        "group_id": group_id if group_id is not None else 0,
        "user_id": user_id,
        "submitted_at": submitted_at,
        "callback_received_at": None,
        "delivery_started_at": None,
        "delivery_finished_at": None,
        "processing_id": None,
        "last_reconciled_at": None,
        "media_submit_origin": _origin_digest(task_status.get("media_submit_origin")),
        "local_draw_deadline": None,
        "finished_at": None,
        "updated_at": now,
        "failure_class": None,
        "error": None,
        "hard_timeout": False,
        "observed_remote_terminal": False,
        "details": _safe_details(task_status),
        "stages": [{"event": "submitted", "at": submitted_at, "detail": None}],
    }


def _find_record(records: list[dict[str, Any]], task_id: str) -> dict[str, Any] | None:
    for record in records:
        if record.get("request_id") == task_id:
            return record
    return None


def _ensure_record(
    records: list[dict[str, Any]],
    task_id: str,
    task_status: dict[str, Any] | None,
    now: float,
) -> dict[str, Any] | None:
    record = _find_record(records, task_id)
    if record is not None:
        return record
    if not isinstance(task_status, dict):
        return None
    record = _new_record(task_id, task_status, now)
    if record is None:
        return None
    records.append(record)
    return record


def _prune(records: list[dict[str, Any]], now: float) -> list[dict[str, Any]]:
    cutoff = now - media_task_retention_sec()
    kept = [
        record
        for record in records
        if record.get("state") in _ACTIVE_STATES or float(record.get("updated_at") or 0) >= cutoff
    ]
    max_records = media_task_max_records()
    if len(kept) > max_records:
        older = sorted(
            (item for item in kept if item.get("state") not in _ACTIVE_STATES),
            key=lambda item: float(item.get("submitted_at") or 0),
        )
        # Let other tasks use spare capacity, but evict these recent errors last.
        errors = [
            item
            for item in older
            if item.get("capability") == "draw" and item.get("state") in {"failed", "timeout", "interrupted"}
        ]
        protected = {item["request_id"] for item in errors[-max(1, max_records // 5) :]}
        older.sort(key=lambda item: item["request_id"] in protected)
        overflow = len(kept) - max_records
        drop_ids = {item.get("request_id") for item in older[:overflow]}
        kept = [item for item in kept if item.get("request_id") not in drop_ids]
    return kept


def _mutate(mutator, *, now: float | None = None) -> Any:
    current = time.time() if now is None else now
    with _locked_store() as path:
        records = [_normalize_record(item) for item in _load_records(path)]
        normalized = [item for item in records if item is not None]
        before = copy.deepcopy(normalized)
        result = mutator(normalized, current)
        normalized = _prune(normalized, current)
        if normalized != before:
            _save_records(path, normalized)
        return result


def _safe_draw_routing(routing: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(routing, dict):
        return {}
    from pallas.product.llm.secret_guard import redact_secrets

    candidates: dict[str, str] = {}
    for key in (
        "requested_gateway",
        "requested_provider",
        "requested_model",
        "last_gateway",
        "last_provider",
        "last_model",
        "processed_gateway",
        "processed_provider",
        "processed_model",
        "delivered_gateway",
        "delivered_provider",
        "delivered_model",
        "response_model",
    ):
        raw = routing.get(key)
        if not isinstance(raw, str):
            continue
        value = raw.strip()
        if key.endswith("_gateway"):
            if re.fullmatch(r"(?:primary|fallback(?:-[0-9]{1,3})?)", value):
                candidates[key] = value
        elif (
            re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}", value)
            and "://" not in value
            and not value.lower().startswith(("http:", "https:", "file:", "data:", "base64:"))
        ):
            candidates[key] = value
    safe: dict[str, Any] = {}
    if candidates:
        # Redact configured credentials as well as recognized secret formats; never
        # copy a backend endpoint or an arbitrary response payload into the ledger.
        raw = "\n".join(candidates.values())
        clean, _ = redact_secrets(raw)
        safe.update({
            key: value
            for (key, value), cleaned in zip(candidates.items(), clean.split("\n"), strict=False)
            if value == cleaned
        })
    count = routing.get("reference_count")
    if isinstance(count, str) and re.fullmatch(r"[0-9]{1,3}", count):
        safe["reference_count"] = int(count)
    raw_status = routing.get("last_http_status")
    if isinstance(raw_status, str) and re.fullmatch(r"[1-5][0-9]{2}", raw_status):
        safe["last_http_status"] = int(raw_status)
    if type(routing.get("route_fallback")) is bool:
        safe["route_fallback"] = routing["route_fallback"]
    return safe


def _task_body_key(record: dict[str, Any]) -> str:
    # Bind the observation to the exact ledger identity; reusing a task ID cannot reveal old text.
    identity = [record.get(key) for key in ("request_id", "bot_id", "group_id", "user_id", "submitted_at")]
    return hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()


def read_media_task_body(record: dict[str, Any]) -> dict[str, Any] | None:
    if record.get("capability") != "draw":
        return None
    from pallas.core.foundation.task_body_observation import read_draw_previews, read_task_body

    key = _task_body_key(record)
    body = read_task_body("media", key)
    if body is not None:
        try:
            if previews := read_draw_previews(key):
                return {**body, "references": previews}
        except Exception as exc:
            _log_ledger_failure("draw_previews", key, exc)
    return body


def _capture_draw_body(record: dict[str, Any], *, input_text: str | None = None, delivered: bool = False) -> None:
    if record.get("capability") != "draw":
        return
    if not input_text and not delivered:
        return
    try:
        from pallas.core.foundation.task_body_observation import record_task_body

        record_task_body(
            "media",
            _task_body_key(record),
            input_text=input_text,
            output_text="已投递图片" if delivered else None,
        )
    except Exception as exc:  # noqa: BLE001 - diagnostic capture cannot affect delivery
        _log_ledger_failure("task_body", str(record.get("request_id") or ""), exc)


def _record_submitted(
    task_id: str,
    task_status: dict[str, Any],
    now: float,
    *,
    local_draw_deadline: float | None = None,
    user_request: str | None = None,
) -> None:
    if _is_work_process():
        return
    if str(task_status.get("task_type") or "").strip() not in MEDIA_TASK_TYPES:
        return
    if _int_or_none(task_status.get("bot_id"), minimum=1) is None:
        return

    def mutate(records: list[dict[str, Any]], current: float) -> dict[str, Any] | None:
        record = _find_record(records, task_id)
        if record is not None:
            return None
        created = _new_record(task_id, task_status, current)
        if created is not None:
            created["local_draw_deadline"] = local_draw_deadline
            records.append(created)
        return created

    created = _mutate(mutate, now=now)
    if created is not None:
        _capture_draw_body(created, input_text=user_request)


def record_media_task_submitted(task_id: str, task_status: dict[str, Any], *, user_request: str | None = None) -> None:
    try:
        _record_submitted(task_id, task_status, time.time(), user_request=user_request)
    except Exception as exc:  # noqa: BLE001
        _log_ledger_failure("submit", task_id, exc)


def record_media_task_cancelled(task_id: str) -> None:
    if _is_work_process():
        return
    try:
        _record_cancelled(task_id, time.time())
    except Exception as exc:  # noqa: BLE001
        _log_ledger_failure("cancel", task_id, exc)


def _record_cancelled(task_id: str, now: float) -> None:
    def mutate(records: list[dict[str, Any]], current: float) -> None:
        record = _find_record(records, task_id)
        if (
            record is None
            or record.get("state") not in _ACTIVE_STATES
            or record.get("callback_received_at") is not None
            or record.get("local_draw_deadline") is not None
        ):
            return
        record["state"] = "cancelled"
        record["finished_at"] = current
        record["updated_at"] = current
        record["failure_class"] = "cancelled"
        record["error"] = "cancelled"
        _append_stage(record, "cancelled", current)

    _mutate(mutate, now=now)


def record_media_task_timed_out(task_ids: list[str]) -> None:
    if not task_ids or _is_work_process():
        return
    try:
        _record_timed_out(task_ids, time.time())
    except Exception as exc:  # noqa: BLE001
        _log_ledger_failure("timeout", ",".join(task_ids[:3]), exc)


def _record_timed_out(task_ids: list[str], now: float) -> None:
    wanted = set(task_ids)

    def mutate(records: list[dict[str, Any]], current: float) -> None:
        for record in records:
            if (
                record.get("request_id") not in wanted
                or record.get("state") not in _ACTIVE_STATES | {"timeout"}
                or record.get("callback_received_at") is not None
                or record.get("local_draw_deadline") is not None
            ):
                continue
            if record.get("state") == "timeout":
                record["hard_timeout"] = True
                continue
            record["hard_timeout"] = True
            record["state"] = "timeout"
            record["finished_at"] = current
            record["updated_at"] = current
            record["failure_class"] = "timeout"
            record["error"] = "timeout"
            _append_stage(record, "timeout", current)
            _log_media_task_failure(record)

    _mutate(mutate, now=now)


def record_media_task_callback_received(
    task_id: str,
    task_status: dict[str, Any] | None = None,
    *,
    processing_id: str | None = None,
) -> None:
    """Record evidence only after authoritative one-shot task claim."""
    try:
        _record_callback_received(task_id, task_status, time.time(), processing_id=processing_id)
    except Exception as exc:  # noqa: BLE001
        _log_ledger_failure("callback", task_id, exc)


def _record_callback_received(
    task_id: str,
    task_status: dict[str, Any] | None,
    now: float,
    *,
    processing_id: str | None = None,
) -> None:
    if isinstance(task_status, dict) and str(task_status.get("task_type") or "").strip() not in MEDIA_TASK_TYPES:
        return

    def mutate(records: list[dict[str, Any]], current: float) -> None:
        record = _ensure_record(records, task_id, task_status, current)
        if (
            record is None
            or record.get("local_draw_deadline") is not None
            or record.get("callback_received_at") is not None
        ):
            return
        # A real claim may race observational expiry, but hard registry expiry itself
        # cannot yield a processing id. Legacy/unclaimed observation cannot revive it.
        if record.get("hard_timeout") and not processing_id:
            return
        observational = record.get("state") == "timeout" or record.get("observed_remote_terminal")
        if record.get("state") in _TERMINAL_STATES and not observational:
            return
        if observational:
            record["hard_timeout"] = False
            record["observed_remote_terminal"] = False
            record["finished_at"] = None
            record["failure_class"] = None
            record["error"] = None
        record["callback_received_at"] = current
        record["processing_id"] = processing_id
        record["updated_at"] = current
        record["state"] = "delivering"
        _append_stage(record, "callback_received", current)

    _mutate(mutate, now=now)


def record_media_task_delivery_started(task_id: str, *, processing_id: str | None, at: float) -> None:
    """Called immediately before entering the actual media-send interface."""
    try:

        def mutate(records: list[dict[str, Any]], current: float) -> None:
            record = _find_record(records, task_id)
            if (
                record is None
                or record.get("processing_id") != processing_id
                or record.get("delivery_started_at") is not None
                or record.get("callback_received_at") is None
                or record.get("state") not in {"delivering", "interrupted"}
            ):
                return
            record["delivery_started_at"] = current
            _append_stage(record, "delivery_started", current)

        _mutate(mutate, now=at)
    except Exception as exc:  # noqa: BLE001
        _log_ledger_failure("delivery_started", task_id, exc)


def record_media_task_outcome(
    task_id: str,
    *,
    succeeded: bool,
    task_status: dict[str, Any] | None = None,
    failure_class: str | None = None,
    error: str | None = None,
    result: dict[str, Any] | None = None,
    detail: str | None = None,
    processing_id: str | None = None,
    delivery_started_at: float | None = None,
    delivery_finished_at: float | None = None,
) -> None:
    try:
        _record_outcome(
            task_id,
            succeeded=succeeded,
            task_status=task_status,
            failure_class=failure_class,
            error=error,
            result=result,
            detail=detail,
            now=time.time(),
            processing_id=processing_id,
            delivery_started_at=delivery_started_at,
            delivery_finished_at=delivery_finished_at,
        )
    except Exception as exc:  # noqa: BLE001
        _log_ledger_failure("outcome", task_id, exc)


def _execution_failure_reason(record: dict[str, Any], fallback: str) -> str:
    """Use the latest trusted failed progress stage only for missing/generic terminal reasons."""
    if fallback != "task_failed" or record.get("local_draw_deadline") is not None:
        return fallback
    stages = record.get("stages")
    if isinstance(stages, list):
        for stage in reversed(stages):
            if not isinstance(stage, dict) or stage.get("event") != "stage":
                continue
            reason = stage.get("failure_class")
            if stage.get("status") == "failed" and isinstance(reason, str) and reason in MEDIA_EXECUTION_FAILURES:
                return reason
            break  # A newer started/completed stage supersedes an older attempt failure.
    return fallback


def _log_media_task_failure(record: dict[str, Any]) -> None:
    if record.get("error_logged"):
        return
    state = str(record.get("state") or "")
    if state not in {"failed", "interrupted", "timeout"}:
        return
    # Task errors include terminal business failures (such as content rejection).
    # They remain distinct from application exceptions in the task/media archive.
    from pallas.core.foundation.logging.task_errors import record_task_error

    capability = str(record.get("capability") or "media")
    if capability == "draw":
        from pallas.core.foundation.task_body_observation import retain_failed_draw

        try:
            retain_failed_draw(_task_body_key(record))
        except Exception as exc:
            _log_ledger_failure("task_body", str(record.get("request_id") or ""), exc)
    stages = record.get("stages") if isinstance(record.get("stages"), list) else []
    lines: list[str] = []
    for stage in stages[-12:]:
        if not isinstance(stage, dict):
            continue
        parts = [str(stage.get("event") or "stage")]
        if stage.get("status"):
            parts.append(f"status={stage['status']}")
        if stage.get("failure_class"):
            parts.append(f"failure={stage['failure_class']}")
        if stage.get("detail"):
            parts.append(f"detail={str(stage['detail'])[:160]}")
        if stage.get("failure_detail"):
            parts.append(f"reason={str(stage['failure_detail'])[:240]}")
        lines.append(" · ".join(parts))
    details = record.get("details")
    if capability == "draw" and isinstance(details, dict):
        status = details.get("last_http_status")
        if type(status) is int and 100 <= status <= 599:
            lines.append(f"绘图网关 HTTP 状态：[{status}]")
    if isinstance(details, dict) and details.get("failure_detail"):
        lines.append(f"失败原因：[{str(details['failure_detail'])[:240]}]")
    if record_task_error(
        kind="media",
        task_id=str(record.get("request_id") or ""),
        title=f"媒体任务 · {capability}",
        error_code=str(record.get("failure_class") or record.get("error") or state),
        detail="\n".join(lines),
        bot_id=_int_or_none(record.get("bot_id"), minimum=1),
        group_id=_int_or_none(record.get("group_id"), minimum=0),
    ):
        record["error_logged"] = True


def _finish_local_draw_timeout(record: dict[str, Any], now: float) -> None:
    record["state"] = "timeout"
    record["finished_at"] = now
    record["updated_at"] = now
    record["failure_class"] = "timeout"
    record["error"] = "timeout"
    _append_stage(record, "timeout", now)
    _log_media_task_failure(record)


def _record_outcome(
    task_id: str,
    *,
    succeeded: bool,
    task_status: dict[str, Any] | None,
    failure_class: str | None,
    error: str | None,
    result: dict[str, Any] | None,
    detail: str | None,
    now: float,
    processing_id: str | None = None,
    delivery_started_at: float | None = None,
    delivery_finished_at: float | None = None,
    local_draw_deadline: float | None = None,
    routing: dict[str, Any] | None = None,
) -> None:
    if isinstance(task_status, dict) and str(task_status.get("task_type") or "").strip() not in MEDIA_TASK_TYPES:
        return

    safe_routing: dict[str, Any] = {}
    if local_draw_deadline is not None and routing:
        try:
            safe_routing = _safe_draw_routing(routing)
        except Exception as exc:  # noqa: BLE001 - metadata must never interrupt the ledger outcome
            _log_ledger_failure("draw_routing", task_id, exc)

    def mutate(records: list[dict[str, Any]], current: float) -> dict[str, Any] | None:
        existing = _find_record(records, task_id)
        if local_draw_deadline is not None:
            # A local observation has no callback authority and may never finish a
            # record owned by the asynchronous task manager (or a different caller).
            if existing is not None and (
                existing.get("local_draw_deadline") is None
                or existing.get("capability") != "draw"
                or not isinstance(task_status, dict)
                or any(existing.get(key) != task_status.get(key) for key in ("bot_id", "group_id", "user_id"))
                or existing.get("submitted_at") != task_status.get("start_time")
                or existing.get("state") not in _ACTIVE_STATES
            ):
                return None
        elif existing is not None and existing.get("local_draw_deadline") is not None:
            return None
        record = _ensure_record(records, task_id, task_status, current)
        if record is None:
            return None
        if local_draw_deadline is not None and existing is None:
            record["local_draw_deadline"] = local_draw_deadline
        if record.get("state") == "cancelled" or record.get("hard_timeout"):
            return None
        if record.get("processing_id") != processing_id:
            return None
        if record.get("state") in {"succeeded", "failed"}:
            return None
        if record.get("state") == "interrupted":
            # Only the very same claimed processing instance may correct a cutoff.
            if not processing_id or record.get("failure_class") != "delivery_unknown":
                return None
            if not succeeded and failure_class == "delivery_unknown":
                return None
        if safe_routing:
            details = record.setdefault("details", {})
            if isinstance(details, dict):
                details.update(safe_routing)
        if local_draw_deadline is not None and not succeeded and failure_class == "timeout":
            _finish_local_draw_timeout(record, current)
            return None
        if result:
            details = record.setdefault("details", {})
            if isinstance(details, dict):
                details.update(_safe_details(result, _RESULT_KEYS))
        start = _finite_time(delivery_started_at)
        end = _finite_time(delivery_finished_at)
        if record.get("delivery_started_at") is None and start is not None:
            record["delivery_started_at"] = start
            _append_stage(record, "delivery_started", start)
        if failure_class != "delivery_unknown" and end is not None:
            record["delivery_finished_at"] = end
        record["updated_at"] = current
        record["finished_at"] = current
        if succeeded:
            record["state"] = "succeeded"
            record["failure_class"] = None
            record["error"] = None
            _append_stage(record, "succeeded", current, detail)
            return record if local_draw_deadline is not None or end is not None else None
        record["state"] = "interrupted" if failure_class == "delivery_unknown" else "failed"
        if local_draw_deadline is not None and failure_class == "cancelled":
            record["state"] = "cancelled"
        record["failure_class"] = _execution_failure_reason(record, failure_class or "task_failed")
        # Never store a raw exception string.
        record["error"] = record["failure_class"]
        _append_stage(record, record["state"], current, detail or record["failure_class"])
        _log_media_task_failure(record)
        return None

    delivered = _mutate(mutate, now=now)
    if delivered is not None:
        _capture_draw_body(delivered, delivered=True)


def record_media_task_progress(
    request_id: str,
    *,
    stage: str,
    status: str = "completed",
    detail: str | None = None,
    event_id: str | None = None,
    occurred_at: float | None = None,
    attempt: int | None = None,
    failure_class: str | None = None,
    failure_detail: str | None = None,
) -> bool:
    metadata = {
        key: value
        for key, value in {
            "event_id": event_id,
            "occurred_at": occurred_at,
            "attempt": attempt,
            "failure_class": failure_class if failure_class in MEDIA_EXECUTION_FAILURES else None,
            "failure_detail": _safe_scalar(failure_detail)[:240]
            if status == "failed" and isinstance(failure_detail, str) and failure_detail.strip()
            else None,
        }.items()
        if value is not None
    }
    try:
        return _record_progress(
            request_id, stage=stage, status=status, detail=detail, now=time.time(), metadata=metadata
        )
    except Exception as exc:  # noqa: BLE001
        _log_ledger_failure("progress", request_id, exc)
        return False


def _record_progress(
    request_id: str,
    *,
    stage: str,
    status: str,
    detail: str | None,
    now: float,
    metadata: dict[str, Any],
) -> bool:
    clean_stage = str(stage or "").strip()[:64]
    clean_status = str(status or "").strip()[:32]
    if clean_stage not in MEDIA_PROGRESS_STAGES or clean_status not in {"started", "completed", "failed"}:
        return False
    _ = detail

    def mutate(records: list[dict[str, Any]], current: float) -> bool:
        record = _find_record(records, request_id)
        if record is None:
            return False
        record_state = str(record.get("state") or "")
        # Only the authoritative callback may reconcile a timeout; progress cannot resurrect a task.
        if (
            record_state in _TERMINAL_STATES
            or record.get("callback_received_at") is not None
            or record.get("local_draw_deadline") is not None
        ):
            return False
        if _expire_unlocked([record], current):
            return False
        if _append_stage(record, "stage", current, detail=clean_stage, status=clean_status, metadata=metadata):
            record["updated_at"] = current
            if clean_stage == "queued":
                if record_state == "submitted":
                    record["state"] = "queued"
            elif record_state in {"submitted", "queued"} and clean_status != "failed":
                record["state"] = "running"
        return True

    return bool(_mutate(mutate, now=now))


def record_local_draw_progress(
    request_id: str,
    *,
    stage: str,
    status: str,
    attempt: int | None = None,
) -> bool:
    if (
        not isinstance(stage, str)
        or not isinstance(status, str)
        or stage not in LOCAL_DRAW_PROGRESS_STAGES
        or status not in {"started", "completed", "failed"}
    ):
        return False
    if attempt is not None and (type(attempt) is not int or attempt < 1):
        return False
    try:
        return _record_local_draw_progress(
            request_id,
            stage=stage,
            status=status,
            attempt=attempt,
            now=time.time(),
        )
    except Exception as exc:  # noqa: BLE001
        _log_ledger_failure("local_draw_progress", request_id, exc)
        return False


def _record_local_draw_progress(
    request_id: str,
    *,
    stage: str,
    status: str,
    attempt: int | None,
    now: float,
) -> bool:
    def mutate(records: list[dict[str, Any]], current: float) -> bool:
        record = _find_record(records, request_id)
        if (
            record is None
            or record.get("capability") != "draw"
            or record.get("local_draw_deadline") is None
            or record.get("callback_received_at") is not None
            or record.get("state") not in _ACTIVE_STATES
        ):
            return False
        if _expire_unlocked([record], current):
            return False
        metadata = {} if attempt is None else {"attempt": attempt}
        if _append_stage(record, "stage", current, detail=stage, status=status, metadata=metadata):
            record["updated_at"] = current
        return True

    return bool(_mutate(mutate, now=now))


def _reconciliation_eligible(record: dict[str, Any], now: float) -> bool:
    from pallas.core.platform.shard.coord.ai_task_registry import ai_task_ttl_sec

    if (
        record.get("callback_received_at") is not None
        or record.get("hard_timeout")
        or record.get("observed_remote_terminal")
        or not _origin_digest(record.get("media_submit_origin"))
        or record.get("capability") not in {"sing", "tts", "play", "request"}
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", str(record.get("request_id") or ""))
        or now >= record["submitted_at"] + ai_task_ttl_sec()
    ):
        return False
    if record.get("state") in _ACTIVE_STATES:
        return True
    finished = record.get("finished_at")
    return bool(record.get("state") == "timeout" and finished is not None and now <= finished + _RECONCILE_GRACE_SEC)


def reconciliation_candidates(*, limit: int = 16, now: float | None = None) -> list[dict[str, Any]]:
    """Fair persistent round robin with submission/deadline order for never-checked tasks.

    Only actual attempts get advanced, so a total-budget cancellation can't lose the tail.
    """
    current = time.time() if now is None else now

    with _locked_store() as path:
        rows = [item for item in (_normalize_record(row) for row in _load_records(path)) if item is not None]
        candidates = [record for record in rows if _reconciliation_eligible(record, current)]
        candidates.sort(
            key=lambda row: (
                row["last_reconciled_at"] if row["last_reconciled_at"] is not None else row["submitted_at"],
                row["updated_at"],
                row["request_id"],
            )
        )
        # Give one imminently expiring active task a priority slot before the
        # normal round robin; don't let an entire batch of near-deadline or
        # previously slow tasks starve the tail. Compare by actual attempt age.
        deadline = current + 60.0
        urgent = next(
            (
                record
                for record in candidates
                if record.get("state") in _ACTIVE_STATES
                and record["updated_at"] + media_task_active_timeout_sec() <= deadline
                and (record["last_reconciled_at"] is None or record["last_reconciled_at"] <= current - 60.0)
            ),
            None,
        )
        if urgent is not None:
            candidates.remove(urgent)
            candidates.insert(0, urgent)
        return candidates[:limit]


def note_reconciliation_attempt(
    request_id: str,
    origin: str,
    *,
    expected_last_reconciled_at: float | None,
    now: float | None = None,
) -> bool:
    def mutate(records: list[dict[str, Any]], current: float) -> bool:
        record = _find_record(records, request_id)
        if (
            record is None
            or record.get("media_submit_origin") != origin
            or record.get("last_reconciled_at") != expected_last_reconciled_at
            or not _reconciliation_eligible(record, current)
        ):
            return False
        record["last_reconciled_at"] = current
        return True

    return bool(_mutate(mutate, now=now))


def record_remote_media_failure(
    request_id: str,
    capability: str,
    remote_state: str,
    failure: Any,
    *,
    origin: str | None = None,
) -> None:
    """Record trusted execution failure/timeout without touching the callback registration."""
    if remote_state not in {"failed", "cancelled", "timeout"}:
        return
    reason = failure if isinstance(failure, str) and failure in MEDIA_EXECUTION_FAILURES else "task_failed"
    if remote_state == "cancelled":
        reason = "worker_lost"
    elif remote_state == "timeout":
        reason = "timeout"

    def mutate(records: list[dict[str, Any]], now: float) -> None:
        record = _find_record(records, request_id)
        if (
            record is None
            or record.get("capability") != capability
            or record.get("local_draw_deadline") is not None
            or record.get("callback_received_at") is not None
            or record.get("hard_timeout")
            or record.get("observed_remote_terminal")
        ):
            return
        # The live reconcile path always provides its verified origin. Older direct
        # internal callers may only update active records (never bypass grace).
        if origin is not None:
            if record.get("media_submit_origin") != origin or not _reconciliation_eligible(record, now):
                return
        elif record.get("state") not in _ACTIVE_STATES:
            return
        was_soft_timeout = record.get("state") == "timeout"
        record["state"] = {"cancelled": "interrupted", "failed": "failed", "timeout": "timeout"}[remote_state]
        record["observed_remote_terminal"] = True
        terminal_reason = _execution_failure_reason(record, reason)
        record["failure_class"] = terminal_reason
        record["error"] = terminal_reason
        if not was_soft_timeout:
            record["finished_at"] = now
            record["updated_at"] = now
        _append_stage(record, record["state"], now, terminal_reason)
        _log_media_task_failure(record)

    _mutate(mutate)


def _public_record(record: dict[str, Any]) -> dict[str, Any]:
    submitted_at = float(record.get("submitted_at") or 0)
    callback_at = record.get("callback_received_at")
    finished_at = record.get("finished_at")

    def elapsed(start: float | None, end: float | None) -> int | None:
        if (
            start is None
            or end is None
            or not math.isfinite(start)
            or not math.isfinite(end)
            or start < 0
            or end < start
        ):
            return None
        return int((end - start) * 1000)

    details = record.get("details") or {}
    duration_ms = elapsed(submitted_at, finished_at)
    public = dict(record)
    public["callback_binding_expired"] = public.pop("hard_timeout", None) is True
    public.pop("error_logged", None)
    public.pop("observed_remote_terminal", None)
    public.pop("processing_id", None)
    public.pop("local_draw_deadline", None)
    public.pop("last_reconciled_at", None)
    public.pop("media_submit_origin", None)
    public["queue_wait_ms"] = details.get("queue_wait_ms")
    public["task_runtime_ms"] = details.get("task_runtime_ms")
    public["duration_ms"] = duration_ms
    public["callback_wait_ms"] = elapsed(submitted_at, callback_at)
    public["delivery_ms"] = elapsed(record.get("delivery_started_at"), record.get("delivery_finished_at"))
    return public


def _expire_unlocked(records: list[dict[str, Any]], now: float, *, soft: bool = True) -> int:
    from pallas.core.platform.shard.coord.ai_task_registry import ai_task_ttl_sec

    cutoff = now - media_task_active_timeout_sec()
    hard_cutoff = now - ai_task_ttl_sec()
    delivery_timeout = media_task_delivery_timeout_sec()
    changed = 0
    for record in records:
        local_deadline = record.get("local_draw_deadline")
        if local_deadline is not None:
            if record.get("state") in _ACTIVE_STATES and now >= local_deadline:
                _finish_local_draw_timeout(record, now)
                changed += 1
            # Local observations never have an expiring callback binding.
            continue
        callback_at = record.get("callback_received_at")
        if callback_at is not None:
            if record.get("state") in _ACTIVE_STATES and now >= callback_at + delivery_timeout:
                record["state"] = "interrupted"
                record["finished_at"] = now
                record["updated_at"] = now
                record["failure_class"] = "delivery_unknown"
                record["error"] = "delivery_unknown"
                _append_stage(record, "interrupted", now, "delivery_unknown")
                _log_media_task_failure(record)
                changed += 1
            continue
        hard = float(record["submitted_at"]) <= hard_cutoff
        if (
            hard
            and (record.get("state") == "timeout" or record.get("observed_remote_terminal"))
            and not record.get("hard_timeout")
        ):
            record["hard_timeout"] = True
            changed += 1
        if record.get("state") not in _ACTIVE_STATES:
            continue
        updated = float(record.get("updated_at") or record["submitted_at"])
        if not hard and (not soft or updated > cutoff):
            continue
        record["state"] = "timeout"
        record["hard_timeout"] = hard
        record["finished_at"] = now
        record["updated_at"] = now
        record["failure_class"] = "timeout"
        record["error"] = "timeout"
        _append_stage(record, "timeout", now)
        _log_media_task_failure(record)
        changed += 1
    return changed


def expire_stale_media_tasks(*, now: float | None = None, soft: bool = True) -> int:
    current = time.time() if now is None else now
    with _locked_store() as path:
        raw = _load_records(path)
        records = [item for item in (_normalize_record(row) for row in raw) if item is not None]
        changed = _expire_unlocked(records, current, soft=soft)
        retained = _prune(records, current)
        if changed or len(retained) != len(records):
            _save_records(path, retained)
        return changed


def _read_normalized(now: float) -> list[dict[str, Any]]:
    with _locked_store() as path:
        try:
            records = [item for item in (_normalize_record(row) for row in _load_records(path)) if item is not None]
        except (ValueError, TypeError, OverflowError) as exc:
            raise MediaTaskLedgerError("媒体任务存储内容无效") from exc
        changed = _expire_unlocked(records, now)
        retained = _prune(records, now)
        if changed or len(retained) != len(records):
            _save_records(path, retained)
        return retained


def latest_media_failures(*, now: float | None = None) -> dict[str, str]:
    """Return only identifiers for the newest observed failure per capability."""
    result: dict[str, tuple[float, str]] = {}
    for record in _read_normalized(time.time() if now is None else now):
        capability = str(record.get("capability") or "")
        if capability not in {"sing", "tts", "request", "play"} or record.get("state") not in {
            "failed",
            "timeout",
            "interrupted",
        }:
            continue
        task_id = str(record.get("request_id") or "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", task_id):
            continue
        current = float(record.get("finished_at") or record.get("updated_at") or record["submitted_at"])
        if capability not in result or (current, task_id) > result[capability]:
            result[capability] = (current, task_id)
    return {key: value[1] for key, value in result.items()}


def list_media_tasks(
    *,
    bot_id: int | None = None,
    group_id: int | None = None,
    capability: str | None = None,
    state: str = "all",
    submitted_from: float | None = None,
    submitted_to: float | None = None,
    q: str | None = None,
    offset: int = 0,
    limit: int = 50,
    now: float | None = None,
) -> dict[str, Any]:
    current = time.time() if now is None else now
    records = _read_normalized(current)
    scoped: list[dict[str, Any]] = []
    for record in records:
        if bot_id is not None and record.get("bot_id") != bot_id:
            continue
        if group_id is not None and record.get("group_id") != group_id:
            continue
        if capability and record.get("capability") != capability:
            continue
        submitted_at = float(record.get("submitted_at") or 0)
        if submitted_from is not None and submitted_at < submitted_from:
            continue
        if submitted_to is not None and submitted_at >= submitted_to:
            continue
        if q and q.strip():
            details = record.get("details") or {}
            searchable = [record.get(key) for key in ("request_id", "bot_id", "group_id", "user_id", "capability")]
            searchable.extend(details.get(key) for key in ("song_id", "song_name", "speaker", "message_id"))
            if not any(q.strip().casefold() in str(value).casefold() for value in searchable if value is not None):
                continue
        scoped.append(record)
    counts = {
        "all": len(scoped),
        "active": 0,
        "succeeded": 0,
        "failed": 0,
        "cancelled": 0,
        "timeout": 0,
        "interrupted": 0,
    }
    for record in scoped:
        record_state = str(record.get("state") or "")
        if record_state in counts:
            counts[record_state] += 1
        if record_state in _ACTIVE_STATES:
            counts["active"] += 1
    if state == "active":
        filtered = [record for record in scoped if record.get("state") in _ACTIVE_STATES]
    elif state != "all":
        filtered = [record for record in scoped if record.get("state") == state]
    else:
        filtered = scoped
    filtered.sort(
        key=lambda item: (float(item.get("submitted_at") or 0), str(item.get("request_id") or "")), reverse=True
    )
    page = filtered[offset : offset + limit]
    return {
        "scope": {"bot_id": bot_id, "group_id": group_id},
        "capability": capability,
        "state": state,
        "submitted_from": submitted_from,
        "submitted_to": submitted_to,
        "q": q,
        "counts": counts,
        "total": len(filtered),
        "count": len(page),
        "offset": offset,
        "limit": limit,
        "items": [_public_record(item) for item in page],
    }


def get_media_task(
    request_id: str,
    *,
    bot_id: int | None = None,
    group_id: int | None = None,
    now: float | None = None,
) -> dict[str, Any] | None:
    current = time.time() if now is None else now
    records = _read_normalized(current)
    record = _find_record(records, request_id)
    if record is None:
        return None
    if bot_id is not None and record.get("bot_id") != bot_id:
        return None
    if group_id is not None and record.get("group_id") != group_id:
        return None
    return _public_record(record)


def _log_ledger_failure(action: str, task_id: str, exc: Exception) -> None:
    try:
        from nonebot import logger

        from pallas.core.foundation.logging.throttle import log_rate_limited

        log_rate_limited(
            logger,
            "debug",
            f"media_ledger.{action}",
            "Media task ledger {} failed for task [{}]: {}",
            action,
            task_id[:128],
            type(exc).__name__,
        )
    except Exception:  # noqa: BLE001
        pass

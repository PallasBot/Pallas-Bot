"""Best-effort local draw observations, separate from callback dispatch authority."""

from __future__ import annotations

import asyncio
import base64
import re
import time
from io import BytesIO

from PIL import Image

from pallas.core.platform.ai_callback import media_task_ledger as ledger

# Bound the local observation lifetime independently of the callback registry.
# Allow time for the configured draw deadline and for cleanup/send bookkeeping.
_MAX_LOCAL_TIMEOUT_SEC = 86_400.0
_FINISH_GRACE_SEC = 120.0
_SAFE_FAILURES = frozenset({
    "task_failed",
    "delivery_failed",
    "timeout",
    "cancelled",
    "auth_failed",
    "connect_error",
    "provider_unavailable",
    "unsupported_operation",
    "invalid_upstream_response",
    "rate_limited",
    "internal_error",
    "download_failed",
    "upstream_timeout",
    "upstream_rejected",
    "content_rejected",
    "local_content_rejected",
})


def _identity(raw: str | int, minimum: int) -> int | None:
    if type(raw) is int:
        return raw if raw >= minimum else None
    if isinstance(raw, str) and re.fullmatch(r"[0-9]{1,20}", raw):
        return ledger._int_or_none(raw, minimum=minimum)
    return None


def _record_local_draw(
    request_id: str,
    *,
    bot_id: str,
    group_id: int,
    user_id: int,
    start_time: float,
    timeout_sec: float | None,
    succeeded: bool | None = None,
    failure_class: str | None = None,
    user_request: str | None = None,
    routing: dict[str, str | bool] | None = None,
    references: list[tuple[str, str]] | None = None,
) -> None:
    if ledger._is_work_process():
        return
    if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", request_id):
        return
    try:
        bot = _identity(bot_id, minimum=1)
        group = _identity(group_id, minimum=0)
        user = _identity(user_id, minimum=1)
        started_at = ledger._finite_time(start_time)
        now = time.time()
        if bot is None or group is None or user is None or started_at is None or started_at > now:
            return
        timeout = ledger._finite_time(timeout_sec)
        if timeout is None or timeout <= 0:
            timeout = ledger.media_task_active_timeout_sec()
        deadline = started_at + min(timeout, _MAX_LOCAL_TIMEOUT_SEC) + _FINISH_GRACE_SEC
        # Prevent stale duplicate finish attempts from recreating pruned history.
        if now > deadline + ledger.media_task_retention_sec():
            return
        task = {
            "task_type": "draw",
            "bot_id": bot,
            "group_id": group,
            "user_id": user,
            "start_time": started_at,
        }
        if succeeded is None:
            ledger._record_submitted(request_id, task, now, local_draw_deadline=deadline, user_request=user_request)
        else:
            if references:
                capture_previews(
                    ledger._task_body_key({**task, "request_id": request_id, "submitted_at": started_at}), references
                )
            ledger._record_outcome(
                request_id,
                succeeded=succeeded,
                task_status=task,
                failure_class=failure_class
                if isinstance(failure_class, str) and failure_class in _SAFE_FAILURES
                else "task_failed",
                error=None,
                result=None,
                detail=None,
                now=now,
                local_draw_deadline=deadline,
                routing=routing,
            )
    except Exception as exc:  # noqa: BLE001 - observations cannot break draw execution
        ledger._log_ledger_failure("local_draw", request_id, exc)


async def begin_local_draw_observation(
    request_id: str,
    *,
    bot_id: str,
    group_id: int,
    user_id: int,
    start_time: float,
    timeout_sec: float | None = None,
    user_request: str | None = None,
) -> None:
    """Observe actual local draw execution without creating a callback binding."""
    await asyncio.to_thread(
        _record_local_draw,
        request_id,
        bot_id=bot_id,
        group_id=group_id,
        user_id=user_id,
        start_time=start_time,
        timeout_sec=timeout_sec,
        user_request=user_request,
    )


async def finish_local_draw_observation(
    request_id: str,
    *,
    bot_id: str,
    group_id: int,
    user_id: int,
    start_time: float,
    succeeded: bool,
    failure_class: str | None = None,
    timeout_sec: float | None = None,
    routing: dict[str, str | bool] | None = None,
    references: list[tuple[str, str]] | None = None,
) -> None:
    """Record a known draw result; reconstruct only its original identity if missing."""
    if type(succeeded) is not bool:
        return
    await asyncio.to_thread(
        _record_local_draw,
        request_id,
        bot_id=bot_id,
        group_id=group_id,
        user_id=user_id,
        start_time=start_time,
        timeout_sec=timeout_sec,
        succeeded=succeeded,
        failure_class=failure_class,
        routing=routing,
        references=references,
    )


async def progress_local_draw_observation(
    request_id: str,
    *,
    stage: str,
    status: str,
    attempt: int | None = None,
) -> bool:
    """Record a fixed local draw timeline stage without callback authority."""
    return await asyncio.to_thread(
        ledger.record_local_draw_progress,
        request_id,
        stage=stage,
        status=status,
        attempt=attempt,
    )


def capture_previews(key: str, references: list[tuple[str, str]]) -> None:
    from pallas.core.foundation.task_body_observation import save_draw_previews, task_body_enabled

    if not task_body_enabled():
        return
    try:
        previews = []
        for name, data in references[:4]:
            if not data.startswith("data:image/png;base64,") or len(data) > 21_000_000:
                continue
            raw = base64.b64decode(data.split(",", 1)[1], validate=True)
            with Image.open(BytesIO(raw), formats=["PNG"]) as image:
                if image.width * image.height > 32_000_000:
                    continue
                image.thumbnail((240, 300))
                buf = BytesIO()
                image.save(buf, format="WEBP", quality=75)
                if buf.tell() <= 65536:
                    previews.append({
                        "name": name[:48],
                        "thumbnail": "data:image/webp;base64," + base64.b64encode(buf.getvalue()).decode(),
                    })
        if previews:
            save_draw_previews(key, previews)
    except Exception as exc:
        ledger._log_ledger_failure("draw_previews", key, exc)

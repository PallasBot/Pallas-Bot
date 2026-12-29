"""Bot / WebUI 在线更新进度、最近任务和跨重启确认。"""

from __future__ import annotations

import asyncio
import json
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from nonebot import logger

from pallas.console.webui.update_manager import BotGitUpdateError, public_git_recovery_fields
from pallas.core.foundation.fs_lock import atomic_write_text

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

JobPhase = Literal["queued", "running", "done", "failed"]
UpdateKind = Literal["webui", "bot", "auto"]
_HISTORY_LOCK = threading.RLock()
_runtime_version = ""
_runtime_commit = ""
_runtime_started_at = time.time()


def history_path():
    from pallas.console.webui.update_manager import pb_webui_data_dir

    return pb_webui_data_dir() / "update-jobs.json"


def boot_id() -> str:
    from packages.pb_webui.restart_state import get_boot_id

    return get_boot_id()


def register_update_runtime(version: str, commit: str) -> None:
    global _runtime_version, _runtime_commit
    _runtime_version, _runtime_commit = version, commit


def runtime_commit() -> str:
    return _runtime_commit


def redact(text: str) -> str:
    text = re.sub(r"https?://\S+", "[URL]", text)
    return re.sub(r"(?i)(?:github_pat_|gh[pousr]_|pls_)[\w-]+", "[已隐藏]", text)[:1600]


def result_targets(result: dict[str, Any]) -> dict[str, Any]:
    return result.get("tick", result).get("targets", {})


def restart_summary(result: dict[str, Any]) -> dict[str, Any]:
    targets = result_targets(result)
    if not targets:
        return result
    bot = targets.get("bot", {})
    plugins = targets.get("plugins", {})
    return {
        **result,
        "tag": bot.get("tag", ""),
        "target_commit": bot.get("target_commit", ""),
        **({"recovery_ref": bot["recovery_ref"]} if "recovery_ref" in bot else {}),
        "previous_commit": bot.get("previous_commit", ""),
        **({"source_dependencies": bot["source_dependencies"]} if "source_dependencies" in bot else {}),
        "restart_scheduled": bool(bot.get("restart_scheduled") or plugins.get("restart_scheduled")),
        "restart_requested": any(row.get("result") in {"applied", "partial"} for row in (bot, plugins)),
    }


def sanitize_git_recovery_result(data: dict[str, Any]) -> None:
    fields = public_git_recovery_fields(data)
    for key in ("error_code", "recovery_ref", "stash_sha", "conflict_files"):
        data.pop(key, None)
    data.update(fields)
    if isinstance(data.get("tick"), dict):
        sanitize_git_recovery_result(data["tick"])
    if isinstance(data.get("targets"), dict):
        for row in data["targets"].values():
            if isinstance(row, dict):
                sanitize_git_recovery_result(row)


@dataclass
class UpdateApplyJob:
    job_id: str
    kind: UpdateKind
    phase: JobPhase = "queued"
    message: str = ""
    progress_percent: int = 0
    result: dict[str, Any] | None = None
    error: str = ""
    restart: bool = False
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    events: list[dict[str, Any]] = field(default_factory=list)
    previous_boot_id: str = field(default_factory=lambda: boot_id())
    previous_version: str = field(default_factory=lambda: _runtime_version)
    target: str = ""
    activation: str = ""

    def push(
        self,
        phase: JobPhase,
        message: str = "",
        *,
        progress_percent: int | None = None,
        result: dict[str, Any] | None = None,
        error: str = "",
    ) -> None:
        if self.phase in {"done", "failed"}:
            return
        before = (self.phase, self.progress_percent // 5)
        self.phase = phase
        if message:
            self.message = message
        if progress_percent is not None:
            self.progress_percent = max(0, min(100, int(progress_percent)))
        if result is not None:
            self.result = result
        if error:
            self.error = error
        if phase in ("done", "failed") and self.result is not None:
            sanitize_git_recovery_result(self.result)
            self.result = restart_summary(self.result)
            self.result["previous_boot_id"] = self.previous_boot_id
            self.target = self.result.get("tag") or self.target
            bot = result_targets(self.result).get("bot", self.result)
            if phase == "failed" and bot.get("error_code"):
                self.restart = False
                self.result["restart_scheduled"] = False
                self.activation = "not_scheduled"
            elif self.result.get("restart_scheduled"):
                self.activation = "waiting"
                self.result.setdefault("restart_at", time.time())
            elif self.restart or self.result.get("restart_requested"):
                self.activation = "not_scheduled"
            elif self.kind == "bot" and phase == "done":
                self.activation = "manual"
            self.result["activation"] = self.activation
        self.updated_at = time.time()
        self.events.append({
            "phase": phase,
            "message": message or self.message,
            "progress_percent": self.progress_percent,
            "error": error,
            "ts": self.updated_at,
        })
        if phase != "running" or before != (phase, self.progress_percent // 5):
            save_history()

    def fail_bot_git_update(self, error: BotGitUpdateError) -> None:
        self.push(
            "failed",
            error=error.detail,
            progress_percent=self.progress_percent,
            result=error.failure_result() if error.error_code else None,
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "kind": self.kind,
            "phase": self.phase,
            "message": self.message,
            "progress_percent": self.progress_percent,
            "result": self.result,
            "error": self.error,
            "restart": self.restart,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "previous_boot_id": self.previous_boot_id,
            "previous_version": self.previous_version,
            "target": self.target,
            "activation": self.activation,
        }


_JOBS: dict[str, UpdateApplyJob] = {}
_JOBS_LOCK = asyncio.Lock()
_loaded_path = None


def save_history() -> None:
    with _HISTORY_LOCK:
        rows = [history_row(job) for job in list(_JOBS.values())]
        try:
            atomic_write_text(history_path(), json.dumps(rows, ensure_ascii=False))
        except OSError as exc:
            logger.warning("更新记录写入失败 [{}]", exc)


def history_row(job: UpdateApplyJob) -> dict[str, Any]:
    row = job.as_dict()
    row["message"] = redact(job.message)
    row["error"] = redact(job.error)
    row["result"] = durable_result(job.result) if job.result else None
    return row


def durable_result(data: dict[str, Any]) -> dict[str, Any]:
    keys = {
        "tag",
        "from_tag",
        "version",
        "target_commit",
        "previous_commit",
        "previous_boot_id",
        "restart_scheduled",
        "restart_at",
        "activation",
        "message",
        "reason",
        "error",
        "result",
    }
    out = {
        k: redact(v) if isinstance(v, str) else v
        for k, v in data.items()
        if k in keys and isinstance(v, (str, int, float, bool))
    }
    out.update(public_git_recovery_fields(data))
    source = data.get("source_dependencies")
    if isinstance(source, dict):
        source_keys = {
            "package",
            "installed_version",
            "recommended_version",
            "candidate_version",
            "status",
            "automatic_sync",
            "manual_sync",
            "preview",
            "requires_stop",
        }
        out["source_dependencies"] = {
            k: redact(v) if isinstance(v, str) else v
            for k, v in source.items()
            if k in source_keys and (v is None or isinstance(v, (str, bool)))
        }
    if "tick" in data:
        out["tick"] = durable_result(data["tick"])
    if "targets" in data:
        out["targets"] = {k: durable_result(v) for k, v in data["targets"].items()}
    return out


def load_history() -> None:
    global _loaded_path
    path = history_path()
    with _HISTORY_LOCK:
        if path == _loaded_path:
            return
        _loaded_path = path
        _JOBS.clear()
        if not path.exists():
            return
        try:
            rows = json.loads(path.read_text(encoding="utf-8"))
            jobs = [UpdateApplyJob(**row) for row in rows[-32:]]
        except (ValueError, TypeError, OSError, KeyError) as exc:
            logger.warning("无法读取更新记录 [{}]", exc)
            return
        for job in jobs:
            if isinstance(job.result, dict):
                sanitize_git_recovery_result(job.result)
            if job.phase in ("queued", "running"):
                job.phase = "failed"
                job.error = "进程中断，未确认更新完成，请检查当前版本和日志"
            _JOBS[job.job_id] = job


def reconcile(job: UpdateApplyJob) -> None:
    if job.activation != "waiting" or not job.result:
        return
    commit = job.result.get("target_commit")
    from packages.pb_webui.restart_state import restart_runtime_fields

    if job.result.get("source_dependencies", {}).get("automatic_sync") is True:
        from pallas.console.cli.source_supervisor import read_state
        from pallas.core.foundation.paths import PROJECT_ROOT

        try:
            managed = read_state(PROJECT_ROOT)
        except (ValueError, OSError):
            return
        if managed.get("target_commit") == commit:
            if managed.get("phase") != "idle":
                return
            if managed.get("last_result") in {"rolled_back", "rejected"}:
                job.activation = "mismatch"
                job.result["activation"] = job.activation
                save_history()
                return

    current_boot = boot_id()
    observed_at = time.time() if job.previous_boot_id == current_boot else _runtime_started_at
    if job.previous_boot_id == current_boot and restart_runtime_fields().get("restart_failed"):
        job.activation = "failed"
    elif job.previous_boot_id != current_boot and _runtime_version:
        matches = commit == _runtime_commit if commit else not job.target or job.target == _runtime_version
        job.activation = "online" if matches else "mismatch"
    elif observed_at - job.result.get("restart_at", job.updated_at) > 180:
        job.activation = "timeout"
    else:
        return
    job.result["activation"] = job.activation
    save_history()


def reconcile_history() -> None:
    load_history()
    for job in list(_JOBS.values()):
        reconcile(job)


def update_history() -> list[dict[str, Any]]:
    reconcile_history()
    return [history_row(job) for job in sorted(_JOBS.values(), key=lambda item: item.created_at, reverse=True)]


async def create_update_apply_job(kind: UpdateKind, *, restart: bool = False, target: str = "") -> UpdateApplyJob:
    load_history()
    if kind == "webui":
        from pallas.console.webui.update_manager import get_installed_webui_version

        previous = get_installed_webui_version().get("tag", "")
    else:
        previous = _runtime_version
    job = UpdateApplyJob(
        job_id=uuid.uuid4().hex, kind=kind, restart=restart, target=redact(target), previous_version=previous
    )
    async with _JOBS_LOCK:
        _JOBS[job.job_id] = job
        if len(_JOBS) > 32:
            oldest = sorted(_JOBS.values(), key=lambda j: j.created_at)[: len(_JOBS) - 32]
            for old in oldest:
                _JOBS.pop(old.job_id, None)
        job.push("queued", "已排队", progress_percent=0)
    return job


def clear_update_apply_jobs_for_tests() -> None:
    """仅供单元测试清理进程内 job 表。"""
    global _loaded_path
    _loaded_path = None
    _JOBS.clear()


def get_update_apply_job(job_id: str) -> UpdateApplyJob | None:
    load_history()
    job = _JOBS.get((job_id or "").strip())
    if job:
        reconcile(job)
    return job


def get_active_update_apply_job(
    *,
    kinds: tuple[UpdateKind, ...] | None = None,
) -> UpdateApplyJob | None:
    running = [
        job for job in _JOBS.values() if job.phase in ("queued", "running") and (kinds is None or job.kind in kinds)
    ]
    if not running:
        return None
    return max(running, key=lambda j: j.updated_at)


def has_active_update_apply_job(
    *,
    exclude_job_id: str | None = None,
    kinds: tuple[UpdateKind, ...] | None = None,
) -> bool:
    """是否存在排队中或执行中的更新任务。

    exclude_job_id：忽略自身（例如 auto run-once 任务在跑目标时）。
    kinds：仅匹配指定 kind；默认全部。目标 runner 应传 ``("webui", "bot")``，
    避免把本轮的 ``auto`` job 当成 busy。
    """
    exclude = (exclude_job_id or "").strip() or None
    for job in _JOBS.values():
        if exclude and job.job_id == exclude:
            continue
        if kinds is not None and job.kind not in kinds:
            continue
        if job.phase in ("queued", "running"):
            return True
    return False


async def run_update_apply_job(
    job: UpdateApplyJob,
    runner: Callable[[UpdateApplyJob], Awaitable[None]],
) -> None:
    try:
        job.push("running", "开始执行", progress_percent=max(job.progress_percent, 1))
        await runner(job)
        if job.phase not in {"failed", "done"}:
            job.push(
                "done",
                job.message or "完成",
                progress_percent=100,
                result=job.result,
            )
    except asyncio.CancelledError:
        job.push("failed", error="更新中断，请检查实际版本")
        raise
    except BotGitUpdateError as e:
        job.fail_bot_git_update(e)
    except Exception as e:  # noqa: BLE001
        job.push("failed", error=str(e), progress_percent=job.progress_percent)


async def iter_update_apply_job_sse(job_id: str) -> AsyncIterator[str]:
    job = get_update_apply_job(job_id)
    if job is None:
        yield f"data: {json.dumps({'type': 'error', 'error': 'job_not_found'}, ensure_ascii=False)}\n\n"
        return
    cursor = 0
    yield f"data: {json.dumps({'type': 'ready', 'job_id': job_id, 'kind': job.kind}, ensure_ascii=False)}\n\n"
    while True:
        while cursor < len(job.events):
            payload = {"type": "progress", **job.events[cursor]}
            cursor += 1
            yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
        if job.phase in ("done", "failed"):
            final = {
                "type": "complete",
                "phase": job.phase,
                "message": job.message,
                "error": job.error,
                "result": job.result,
                "progress_percent": job.progress_percent,
                "kind": job.kind,
            }
            yield f"data: {json.dumps(final, ensure_ascii=False)}\n\n"
            return
        yield ": heartbeat\n\n"
        await asyncio.sleep(0.35)

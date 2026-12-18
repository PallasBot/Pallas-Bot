"""AI Runtime 源码安装进度（内存 job、最小磁盘快照与 SSE）。

百分比策略：clone / bootstrap / writeback 用估算里程碑；
bootstrap 过程按输出行在 ``[bootstrap_base, bootstrap_cap]`` 内缓升。
"""

from __future__ import annotations

import asyncio
import copy
import json
import math
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

import psutil
from pydantic import BaseModel, Field

from pallas.console.cli.media_redis_install import MediaRedisPlan
from pallas.core.foundation.fs_lock import atomic_write_text, interprocess_file_lock
from pallas.core.foundation.paths import plugin_data_dir

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable
    from pathlib import Path

JobPhase = Literal["queued", "running", "done", "failed"]
InstallAction = Literal["clone", "bootstrap", "clone_and_bootstrap", "update"]
InstallStep = Literal[
    "preflight",
    "clone",
    "update",
    "token",
    "redis",
    "bootstrap",
    "writeback",
    "verify",
    "capabilities",
    "models",
    "extensions",
    "self_check",
]

# clone_and_bootstrap / update 里程碑
PCT_QUEUED = 0
PCT_START = 5
PCT_CLONE = 10
PCT_CLONE_DONE = 40
PCT_UPDATE = 12
PCT_UPDATE_DONE = 40
PCT_BOOTSTRAP = 45
PCT_BOOTSTRAP_CAP = 88
PCT_WRITEBACK = 92
PCT_DONE = 100

_MAX_LOG_LINES = 500
_OWNER_INSTANCE = uuid.uuid4().hex
_STEPS = frozenset((
    "preflight",
    "clone",
    "update",
    "token",
    "redis",
    "bootstrap",
    "writeback",
    "verify",
    "capabilities",
    "models",
    "extensions",
    "self_check",
))
_SHA = re.compile(r"^[a-f0-9]{40,64}$")
_EVIDENCE = frozenset((
    "passed",
    "script_completed",
    "runtime_verified",
    "capability_verified",
    "exit_code",
    "asset_download_started",
    "asset_download_completed",
    "extension_installed",
    "probe_completed",
    "redis_verified",
    "redis_rollback_stopped",
))
_SNAPSHOT_FIELDS = (
    "job_id",
    "action",
    "phase",
    "step",
    "progress_percent",
    "created_at",
    "updated_at",
    "input_digest",
    "target_version",
    "steps",
    "owner",
    "owner_instance",
    "child_process",
    "snapshot_version",
    "recovery_state",
    "recovery_blocked",
    "allowed_actions",
    "requested_options",
    "last_recheck_at",
    "recheck_code",
    "redis_plan",
)
_SAFE_ACTIONS = frozenset(("recheck", "recover_config", "resume", "cancel"))


class InstallStepSnapshot(BaseModel):
    step: InstallStep
    status: Literal["intent", "complete", "failed"]
    started_at: float
    completed_at: float | None
    input_digest: str | None
    target_version: str | None
    artifact_ids: list[str] = Field(default_factory=list)
    evidence: dict[str, bool | int] = Field(default_factory=dict)
    failure_code: str | None = None
    retry_count: int = 0


class InstallRequestedOptions(BaseModel):
    no_start: bool = False
    remote_only: bool = False
    with_media: bool = True
    use_gpu: bool = False
    prepare_media_token: bool = False
    prepare_capabilities: list[Literal["sing", "tts", "play", "request"]] = Field(default_factory=list)


class InstallJobSnapshot(BaseModel):
    job_id: str
    action: InstallAction
    phase: JobPhase
    step: InstallStep
    message: str
    progress_percent: int
    result: dict[str, Any] | None = None
    error: str
    created_at: float
    updated_at: float
    log_lines: list[str] = Field(default_factory=list)
    steps: list[InstallStepSnapshot] = Field(default_factory=list)
    input_digest: str | None = None
    target_version: str | None = None
    recovery_state: Literal["none", "active", "complete", "requires_recheck"] = "none"
    recovery_blocked: str | None = None
    allowed_actions: list[str] = Field(default_factory=list)
    requested_options: InstallRequestedOptions | None = None
    last_recheck_at: float | None = None
    recheck_code: str | None = None


_RECHECK_CODES = frozenset((
    "verified",
    "not_ready",
    "target_changed",
    "legacy_unknown",
    "config_restore_required",
    "config_recovered",
))


def safe_requested_options(options: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(options, dict):
        return None
    allowed = {
        key: options[key]
        for key in (
            "no_start",
            "remote_only",
            "with_media",
            "use_gpu",
            "prepare_media_token",
        )
        if isinstance(options.get(key), bool)
    }
    caps = options.get("prepare_capabilities", [])
    if not isinstance(caps, list):
        return None
    allowed["prepare_capabilities"] = list(
        dict.fromkeys(cap for cap in caps if cap in ("sing", "tts", "play", "request"))
    )
    return InstallRequestedOptions(**allowed).model_dump()


class InstallJournalError(RuntimeError):
    """The install cannot safely mutate state without a durable intent."""


def safe_redis_plan(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    plan = MediaRedisPlan.model_validate(value)
    if plan.reason_code not in {
        "redis_external_configured",
        "redis_connection_failed",
        "redis_configuration_conflict",
        "redis_config_invalid",
        "redis_managed_create",
        "redis_managed_verified",
        "redis_managed_restart",
        "redis_managed_recheck",
        "redis_external_required",
        "redis_package_unavailable",
        "redis_not_confirmed",
        "redis_plan_stale",
    } or (
        plan.package_version is not None and not re.fullmatch(r"\d+\.\d+\.\d+-\d+\+deb\d+u\d+", plan.package_version)
    ):
        raise ValueError("invalid redis plan")
    return plan.model_dump()


def process_identity(pid: int) -> list[int | float] | None:
    try:
        process = psutil.Process(pid)
        if process.status() == psutil.STATUS_ZOMBIE:
            return None
        return [pid, process.create_time()]
    except psutil.Error:
        return None


def process_identity_alive(identity: list[int | float] | None) -> bool:
    return bool(
        isinstance(identity, list)
        and len(identity) == 2
        and isinstance(identity[0], int)
        and isinstance(identity[1], (int, float))
        and process_identity(identity[0]) == identity
    )


def safe_digest(value: str | None) -> str | None:
    return value if isinstance(value, str) and _SHA.fullmatch(value) else None


def safe_artifact(value: str) -> bool:
    if safe_digest(value):
        return True
    if not isinstance(value, str):
        return False
    try:
        parsed = uuid.UUID(value)
        return value in (parsed.hex, str(parsed))
    except ValueError:
        return False


def new_step_record(
    step: InstallStep, now: float, input_digest: str | None, target_version: str | None
) -> dict[str, Any]:
    return {
        "step": step,
        "status": "intent",
        "started_at": now,
        "completed_at": None,
        "input_digest": input_digest,
        "target_version": target_version,
        "artifact_ids": [],
        "evidence": {},
        "failure_code": None,
        "retry_count": 0,
    }


@dataclass
class AiInstallJob:
    job_id: str
    action: InstallAction
    phase: JobPhase = "queued"
    message: str = ""
    step: InstallStep = "preflight"
    progress_percent: int = 0
    result: dict[str, Any] | None = None
    error: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    events: list[dict[str, Any]] = field(default_factory=list)
    log_lines: list[str] = field(default_factory=list)
    input_digest: str | None = None
    target_version: str | None = None
    steps: list[dict[str, Any]] = field(default_factory=list)
    owner: list[int | float] | None = None
    owner_instance: str = ""
    child_process: list[int | float] | None = None
    snapshot_version: int = 2
    recovery_state: str = "none"
    recovery_blocked: str | None = None
    allowed_actions: list[str] = field(default_factory=list)
    requested_options: dict[str, Any] | None = None
    last_recheck_at: float | None = None
    recheck_code: str | None = None
    redis_plan: dict[str, Any] | None = None

    def record_step_evidence(
        self,
        *,
        evidence: dict[str, bool | int] | None = None,
        artifact_ids: list[str] | None = None,
        target_version: str | None = None,
    ) -> None:
        if not self.steps:
            raise InstallJournalError("安装步骤未登记")
        previous = copy.deepcopy(self.steps)
        record = self.steps[-1]
        record["evidence"].update({
            key: value for key, value in (evidence or {}).items() if key in _EVIDENCE and isinstance(value, (bool, int))
        })
        if artifact_ids is not None:
            record["artifact_ids"] = [item for item in artifact_ids if safe_artifact(item)]
        if target_version is not None:
            record["target_version"] = safe_digest(target_version)
        try:
            _save_install_snapshot(self)
        except InstallJournalError:
            self.steps = previous
            raise

    def mark_child_process(self, pid: int) -> None:
        identity = process_identity(pid)
        if identity is None:
            raise InstallJournalError("无法核验安装子进程")
        self.child_process = identity
        _save_install_snapshot(self)

    def clear_child_process(self) -> None:
        # Never discard evidence of a still-living installer.
        if process_identity_alive(self.child_process):
            raise InstallJournalError("安装子进程仍在运行")
        self.child_process = None
        _save_install_snapshot(self)

    def push(
        self,
        phase: JobPhase,
        message: str = "",
        *,
        progress_percent: int | None = None,
        step: InstallStep | None = None,
        result: dict[str, Any] | None = None,
        error: str = "",
        line: str | None = None,
    ) -> None:
        previous_phase, previous_step = self.phase, self.step
        next_step = step if step is not None else self.step
        transition = (phase, next_step) != (previous_phase, previous_step) or not self.steps
        # Persist intent before exposing a transition to a caller that will mutate files.
        # On write failure, the old durable state remains the recovery boundary.
        if transition:
            previous = copy.deepcopy(self.__dict__)
            now = time.time()
            if self.steps and next_step != previous_step:
                record = self.steps[-1]
                if record["status"] == "intent":
                    record["status"], record["completed_at"] = "complete", now
            if not self.steps or next_step != previous_step:
                self.steps.append(new_step_record(next_step, now, self.input_digest, self.target_version))
            if phase == "done":
                self.steps[-1]["status"] = "complete"
                self.steps[-1]["completed_at"] = now
                self.recovery_state = "complete"
            elif phase == "failed":
                self.steps[-1]["status"] = "failed"
                self.steps[-1]["completed_at"] = now
                self.steps[-1]["failure_code"] = "step_failed"
                self.recovery_state = "requires_recheck"
                self.allowed_actions = ["recheck"]
            else:
                self.recovery_state = "active"
        self.phase, self.step = phase, next_step
        if message:
            self.message = message
        if progress_percent is not None:
            self.progress_percent = max(0, min(100, int(progress_percent)))
        if result is not None:
            self.result = result
        if error:
            self.error = error
        self.updated_at = time.time()
        if transition:
            try:
                _save_install_snapshot(self)
            except InstallJournalError:
                self.__dict__.update(previous)
                raise
        if line is not None:
            text = str(line).rstrip("\n")
            self.log_lines.append(text)
            if len(self.log_lines) > _MAX_LOG_LINES:
                self.log_lines = self.log_lines[-(_MAX_LOG_LINES - 100) :]
        event: dict[str, Any] = {
            "phase": phase,
            "step": self.step,
            "message": message or self.message,
            "progress_percent": self.progress_percent,
            "error": error,
            "ts": self.updated_at,
        }
        if line is not None:
            event["line"] = str(line).rstrip("\n")
        self.events.append(event)

    def as_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "action": self.action,
            "phase": self.phase,
            "step": self.step,
            "message": self.message,
            "progress_percent": self.progress_percent,
            "result": {**(self.result or {}), "redis": self.redis_plan} if self.redis_plan else self.result,
            "error": self.error,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "log_lines": list(self.log_lines[-80:]),
            "steps": copy.deepcopy(self.steps),
            "input_digest": self.input_digest,
            "target_version": self.target_version,
            "recovery_state": self.recovery_state,
            "recovery_blocked": self.recovery_blocked,
            "allowed_actions": list(self.allowed_actions),
            "requested_options": self.requested_options,
            "last_recheck_at": self.last_recheck_at,
            "recheck_code": self.recheck_code,
        }


_JOBS: dict[str, AiInstallJob] = {}


def _install_snapshot_path() -> Path:
    return plugin_data_dir("pb_webui", create=True) / "media_install_job.json"


def _save_install_snapshot(job: AiInstallJob) -> None:
    # Exclude all stdout, error strings, configuration and credentials from disk.
    snapshot = {key: getattr(job, key) for key in _SNAPSHOT_FIELDS}
    try:
        path = _install_snapshot_path()
        atomic_write_text(path, json.dumps(snapshot))
        with path.open("rb") as file:
            os.fsync(file.fileno())
        if os.name == "posix":
            fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    except (OSError, ValueError, TypeError):
        raise InstallJournalError("安装恢复记录无法保存，已停止后续写入") from None


def read_install_snapshot(*, strict: bool = False) -> AiInstallJob | None:
    try:
        raw = json.loads(_install_snapshot_path().read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or not isinstance(raw.get("job_id"), str):
            raise ValueError("invalid snapshot")
        job = AiInstallJob(**{key: raw[key] for key in _SNAPSHOT_FIELDS if key in raw})
        uuid.UUID(job.job_id)
        if (
            job.step not in _STEPS
            or job.phase not in ("queued", "running", "done", "failed")
            or job.action not in ("clone", "bootstrap", "clone_and_bootstrap", "update")
            or job.snapshot_version != 2
        ):
            raise ValueError("invalid snapshot")
        job.input_digest = safe_digest(job.input_digest)
        job.target_version = safe_digest(job.target_version)
        if job.recovery_state not in ("none", "active", "complete", "requires_recheck"):
            raise ValueError("invalid recovery status")
        job.allowed_actions = [value for value in job.allowed_actions if value in _SAFE_ACTIONS]
        job.requested_options = safe_requested_options(job.requested_options)
        job.redis_plan = safe_redis_plan(job.redis_plan)
        if job.recheck_code not in _RECHECK_CODES:
            job.recheck_code = None
        if not isinstance(job.last_recheck_at, (int, float)) or not math.isfinite(job.last_recheck_at):
            job.last_recheck_at = None
        if job.recovery_blocked not in ("process_active", "config_pending"):
            job.recovery_blocked = None
        safe_steps = []
        for step in job.steps:
            if (
                not isinstance(step, dict)
                or step.get("step") not in _STEPS
                or step.get("status") not in ("intent", "complete", "failed")
            ):
                raise ValueError("invalid step")
            record = new_step_record(
                step["step"],
                float(step["started_at"]),
                safe_digest(step.get("input_digest")),
                safe_digest(step.get("target_version")),
            )
            record["status"] = step["status"]
            if isinstance(step.get("completed_at"), (int, float)) and math.isfinite(step["completed_at"]):
                record["completed_at"] = step["completed_at"]
            if step.get("failure_code") == "step_failed":
                record["failure_code"] = "step_failed"
            retry_count = step.get("retry_count", 0)
            if isinstance(retry_count, int) and 0 <= retry_count <= 1000:
                record["retry_count"] = retry_count
            record["artifact_ids"] = [value for value in step.get("artifact_ids", []) if safe_artifact(value)]
            record["evidence"] = {
                key: value
                for key, value in step.get("evidence", {}).items()
                if key in _EVIDENCE and isinstance(value, (int, bool))
            }
            safe_steps.append(record)
        job.steps = safe_steps
        return job
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        if strict:
            raise InstallJournalError("最近安装恢复记录无法读取；请先核对，禁止重复安装") from None
        return None


def restored_job(job: AiInstallJob) -> AiInstallJob:
    if job.phase in ("queued", "running"):
        # A live owner in another worker can continue, but the same-process
        # in-memory job has vanished (e.g. crash recovery in tests/reload).
        if process_identity_alive(job.owner) and job.owner is not None and job.owner[0] != os.getpid():
            job.recovery_state = "active"
            return job
        job.phase = "failed"
        job.recovery_state = "requires_recheck"
        job.recovery_blocked = "process_active" if process_identity_alive(job.child_process) else None
        job.error = "安装进度因 Bot 重启中断；请重新预检并检查已有媒体服务后再试"
        if job.recovery_blocked:
            job.error = "Bot 重启后安装子进程仍在运行；请先核对进程，禁止重复安装"
        job.allowed_actions = ["recheck"]
    if process_identity_alive(job.child_process):
        job.recovery_state = "requires_recheck" if job.phase == "failed" else job.recovery_state
        job.recovery_blocked = "process_active"
        job.allowed_actions = []
    else:
        if job.recovery_blocked == "process_active":
            job.recovery_blocked = None
        if job.phase == "failed":
            job.allowed_actions = list(dict.fromkeys(["recheck", *job.allowed_actions]))
    if job.recheck_code == "verified" and job.phase == "done":
        job.message = "已复检目标版本与所选能力"
    elif job.recheck_code == "config_recovered":
        job.message = "原配置已恢复；请重新预检"
    elif job.recheck_code:
        job.message = "已复检现有安装；请根据就绪情况重新预检"
    return job


def _restore_install_snapshot(job_id: str) -> AiInstallJob | None:
    job = read_install_snapshot()
    if job is None or job.job_id != job_id:
        return None
    return restored_job(job)


def create_ai_install_job(
    action: InstallAction,
    *,
    input_digest: str | None = None,
    target_version: str | None = None,
    requested_options: dict[str, Any] | None = None,
) -> AiInstallJob:
    path = _install_snapshot_path()
    with interprocess_file_lock(path.with_suffix(".lock")):
        read_install_snapshot(strict=True)
        previous = get_active_ai_install_job()
        if previous is not None:
            raise InstallJournalError("已有安装任务或子进程仍在运行；请先核对进度")
        job = AiInstallJob(
            job_id=str(uuid.uuid4()),
            action=action,
            input_digest=safe_digest(input_digest),
            target_version=safe_digest(target_version),
            owner=process_identity(os.getpid()),
            owner_instance=_OWNER_INSTANCE,
            requested_options=safe_requested_options(requested_options),
        )
        job.push("queued", "已排队", progress_percent=PCT_QUEUED)
        _JOBS[job.job_id] = job
        if len(_JOBS) > 32:
            oldest = sorted(_JOBS.values(), key=lambda j: j.created_at)[: len(_JOBS) - 32]
            for old in oldest:
                _JOBS.pop(old.job_id, None)
        return job


def get_ai_install_job(job_id: str) -> AiInstallJob | None:
    return _JOBS.get(job_id) or _restore_install_snapshot(job_id)


def get_latest_ai_install_job() -> AiInstallJob | None:
    job = read_install_snapshot()
    if job is None:
        return None
    return _JOBS.get(job.job_id) or restored_job(job)


def get_active_ai_install_job() -> AiInstallJob | None:
    running = [j for j in _JOBS.values() if j.phase in ("queued", "running") or process_identity_alive(j.child_process)]
    if running:
        return max(running, key=lambda j: j.updated_at)
    latest = get_latest_ai_install_job()
    if latest is not None and (latest.phase in ("queued", "running") or latest.recovery_blocked == "process_active"):
        return latest
    return None


def save_install_recheck(
    job_id: str,
    updated_at: float,
    *,
    code: str,
    verified: bool,
    recovery_allowed: bool = False,
    recovery_pending: bool = False,
    redis_plan: dict[str, str | None] | None = None,
    finalize: Callable[[], None] | None = None,
) -> AiInstallJob:
    """Persist fresh evidence only for the still-current interrupted installation."""
    if code not in _RECHECK_CODES:
        raise InstallJournalError("安装复检结果无效")
    path = _install_snapshot_path()
    with interprocess_file_lock(path.with_suffix(".lock")):
        read_install_snapshot(strict=True)
        job = get_latest_ai_install_job()
        if (
            job is None
            or job.job_id != job_id
            or job.updated_at != updated_at
            or job.phase != "failed"
            or process_identity_alive(job.child_process)
            or get_active_ai_install_job() is not None
        ):
            raise InstallJournalError("安装任务状态已变化或仍在执行；请刷新后重试")
        # Do not let a failed final journal write publish an in-memory success.
        job = copy.deepcopy(job)
        if redis_plan is not None:
            job.redis_plan = safe_redis_plan(redis_plan)
        if finalize is not None:
            # Durable recovery intent precedes any private config rollback or cleanup.
            job.recheck_code = "config_restore_required"
            job.recovery_blocked = "config_pending"
            _save_install_snapshot(job)
            finalize()
        now = time.time()
        job.last_recheck_at = now
        job.recheck_code = code
        job.updated_at = now
        job.message = "已复检现有安装；请重新预检未完成的操作"
        job.allowed_actions = ["recheck"] + (["recover_config"] if recovery_allowed else [])
        job.recovery_blocked = "config_pending" if recovery_pending else None
        if verified:
            # Preserve historical unconfirmed intent. New evidence proves the
            # present result, not that the interrupted side effect succeeded.
            job.steps.append(new_step_record("verify", now, job.input_digest, job.target_version))
            job.steps[-1].update(status="complete", completed_at=now, evidence={"passed": True})
            job.step, job.phase, job.progress_percent = "verify", "done", PCT_DONE
            job.recovery_state = "complete"
            job.allowed_actions = []
            job.recovery_blocked = None
            job.message, job.error = "已复检目标版本与所选能力", ""
        else:
            job.recovery_state = "requires_recheck"
        _save_install_snapshot(job)
        _JOBS[job.job_id] = job
        return job


def bootstrap_line_progress(line_index: int) -> int:
    """bootstrap 输出行对应的缓升百分比（不含封顶后的 writeback）。"""
    return min(PCT_BOOTSTRAP_CAP, PCT_BOOTSTRAP + max(0, int(line_index)))


async def run_ai_install_job(
    job: AiInstallJob,
    runner: Callable[[AiInstallJob], None],
    *,
    after_runner: Callable[[AiInstallJob], Awaitable[None]] | None = None,
) -> None:
    try:
        if job.phase == "queued":
            job.push("running", "开始执行", progress_percent=max(job.progress_percent, PCT_START))
        await asyncio.to_thread(runner, job)
        if after_runner is not None and job.phase not in ("done", "failed"):
            await after_runner(job)
        if job.phase not in ("done", "failed"):
            job.push(
                "done",
                job.message or "完成",
                progress_percent=PCT_DONE,
                result=job.result,
            )
    except InstallJournalError:
        # Storage may still be unavailable. Report a safe failure in memory,
        # leaving persisted intent for the next process to recheck.
        job.phase = "failed"
        job.error = "安装恢复记录无法保存，已停止后续写入"
        job.recovery_state = "requires_recheck"
        job.allowed_actions = []
        job.recovery_blocked = "process_active" if process_identity_alive(job.child_process) else None
    except Exception:  # noqa: BLE001
        if job.phase not in ("done", "failed"):
            try:
                job.push(
                    "failed", error="安装执行失败；请重新预检并核对运行状态", progress_percent=job.progress_percent
                )
            except InstallJournalError:
                job.phase = "failed"
                job.error = "安装恢复记录无法保存，已停止后续写入"
                job.recovery_state = "requires_recheck"


async def iter_ai_install_job_sse(job_id: str) -> AsyncIterator[str]:
    job = get_ai_install_job(job_id)
    if job is None:
        yield f"data: {json.dumps({'type': 'error', 'error': 'job_not_found'}, ensure_ascii=False)}\n\n"
        return
    cursor = 0
    yield f"data: {json.dumps({'type': 'ready', 'job_id': job_id, 'action': job.action}, ensure_ascii=False)}\n\n"
    while True:
        while cursor < len(job.events):
            payload = {"type": "progress", **job.events[cursor]}
            cursor += 1
            yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
        if job.phase in ("done", "failed"):
            final = {
                "type": "complete",
                "phase": job.phase,
                "step": job.step,
                "message": job.message,
                "error": job.error,
                "result": job.as_dict()["result"],
                "progress_percent": job.progress_percent,
                "action": job.action,
                "log_lines": list(job.log_lines[-80:]),
                "steps": copy.deepcopy(job.steps),
                "recovery_state": job.recovery_state,
                "recovery_blocked": job.recovery_blocked,
                "allowed_actions": list(job.allowed_actions),
                "requested_options": job.requested_options,
                "last_recheck_at": job.last_recheck_at,
                "recheck_code": job.recheck_code,
            }
            yield f"data: {json.dumps(final, ensure_ascii=False)}\n\n"
            return
        yield ": heartbeat\n\n"
        await asyncio.sleep(0.35)
        if job_id not in _JOBS:
            latest = get_ai_install_job(job_id)
            if latest is None:
                return
            if latest.updated_at != job.updated_at or latest.phase != job.phase:
                cursor = 0
                job = latest
                yield f"data: {json.dumps({'type': 'progress', **job.as_dict()}, ensure_ascii=False)}\n\n"

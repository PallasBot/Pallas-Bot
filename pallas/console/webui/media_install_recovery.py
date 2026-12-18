"""Inspect interrupted installations using current evidence, not saved percentages."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pallas.console.cli.ai_ops import managed_ai_root, resolve_ai_repo_root
from pallas.console.cli.ai_supervisor import is_managed_ai_root, running_in_docker
from pallas.console.webui.media_install_preflight import git_read
from pallas.console.webui.media_token_sync import media_token_recovery_status

if TYPE_CHECKING:
    from pathlib import Path

    from pallas.console.webui.ai_install_progress import AiInstallJob


@dataclass(frozen=True)
class InstallRecoveryInspection:
    code: str
    verified: bool = False
    config_pending: bool = False
    config_rollback_allowed: bool = False
    config_finish_allowed: bool = False


def target_matches(job: AiInstallJob, root: Path | None) -> bool:
    return bool(
        root is not None
        and not running_in_docker()
        and root.resolve() == managed_ai_root().resolve()
        and is_managed_ai_root(root)
        and job.target_version
        and git_read(root, "rev-parse", "HEAD") == job.target_version
        and git_read(root, "status", "--porcelain", "--untracked-files=no") == ""
        and (root / "scripts" / "ai_bootstrap.sh").is_file()
    )


async def inspect_install_recovery(job: AiInstallJob) -> InstallRecoveryInspection:
    from pallas.console.webui.media_capability_prepare import managed_endpoint_verified
    from pallas.console.webui.media_probe_client import fetch_probe
    from pallas.console.webui.media_readiness import media_readiness
    from pallas.product.llm.media_assets import ai_media_assets_base

    root = await asyncio.to_thread(resolve_ai_repo_root)
    config = await asyncio.to_thread(media_token_recovery_status, ai_root=root, recovery_id=job.job_id)
    pending = config["pending"]
    rollback_allowed, finish_allowed = config["can_rollback"], config["can_finish"]

    def inspection(code: str, verified: bool = False) -> InstallRecoveryInspection:
        return InstallRecoveryInspection(
            code="config_restore_required" if pending and (not verified or not finish_allowed) else code,
            verified=verified and (not pending or finish_allowed),
            config_pending=pending,
            config_rollback_allowed=rollback_allowed,
            config_finish_allowed=finish_allowed,
        )

    if job.target_version is None:
        return inspection("legacy_unknown")
    if not await asyncio.to_thread(target_matches, job, root):
        return inspection("target_changed")
    if job.action == "clone":
        return inspection("verified", verified=True)
    options = job.requested_options or {}
    capabilities = options.get("prepare_capabilities") or []
    if not capabilities or options.get("no_start"):
        # Existing old jobs omit the selected capability list and no-start jobs
        # cannot claim a working runtime. Never infer full installation success.
        return inspection("legacy_unknown")
    try:
        base = ai_media_assets_base()
        if root is None or not await asyncio.to_thread(managed_endpoint_verified, root, base):
            return inspection("not_ready")
        proof = await fetch_probe(selected=capabilities, explicit=True)
        if base != ai_media_assets_base() or not await asyncio.to_thread(managed_endpoint_verified, root, base):
            return inspection("not_ready")
        rows = proof.get("capabilities", {})
        if not rows or proof.get("expires_at", 0) <= time.time():
            return inspection("not_ready")
        for cap in capabilities:
            row = rows.get(cap) or {}
            if not all(
                row.get(key) == "passed" for key in ("api_auth", "queue_consumer", "callback", "capability_registered")
            ):
                return inspection("not_ready")
        readiness = await media_readiness(probe_data=proof)
        states = {row.id: row.state for row in readiness.capabilities}
        if readiness.mode != "local" or not all(states.get(cap) == "ready" for cap in capabilities):
            return inspection("not_ready")
        # Source/ownership and original selected capabilities still have to agree
        # after potentially slow probes. Do not rerun a previous install step.
        if not await asyncio.to_thread(target_matches, job, root):
            return inspection("target_changed")
        if base != ai_media_assets_base() or not await asyncio.to_thread(managed_endpoint_verified, root, base):
            return inspection("not_ready")
        config = await asyncio.to_thread(media_token_recovery_status, ai_root=root, recovery_id=job.job_id)
        pending = config["pending"]
        rollback_allowed, finish_allowed = config["can_rollback"], config["can_finish"]
        return inspection("verified", verified=True)
    except Exception:
        return inspection("not_ready")

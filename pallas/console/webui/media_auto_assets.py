"""Install only confirmed missing assets supported by the new AI write protocol."""

from __future__ import annotations

import asyncio
import re
import time
from typing import TYPE_CHECKING, Any

from pallas.product.llm.media_assets import ai_media_assets_base, fetch_media_assets_status, media_asset_request

if TYPE_CHECKING:
    from pathlib import Path

    from pallas.console.webui.ai_install_progress import AiInstallJob


async def prepare_confirmed_assets(
    job: AiInstallJob,
    root: Path,
    chosen: list[str],
    outcome: dict[str, Any],
    *,
    confirmed_manifest_version: str | None,
    confirmed_manifest_digest: str | None,
) -> None:
    missing = outcome.get("missing_assets") or []
    if not missing or outcome.get("unknown_assets") or not confirmed_manifest_version or not confirmed_manifest_digest:
        return
    from pallas.console.webui.media_capability_prepare import managed_endpoint_verified
    from pallas.console.webui.media_install_preflight import read_manifest

    base = ai_media_assets_base()
    if not await asyncio.to_thread(managed_endpoint_verified, root, base):
        return
    local, revision, digest = await asyncio.to_thread(read_manifest, root)
    if revision != confirmed_manifest_version or digest != confirmed_manifest_digest:
        return
    try:
        response = await media_asset_request("GET", f"{base}/manifest?capabilities={','.join(chosen)}", timeout_sec=5)
        data = response.json() if response.status_code == 200 else {}
    except Exception:
        return
    if not isinstance(data, dict) or data.get("safe_write") is not True or data.get("asset_lock_version") != 1:
        return
    if data.get("deploy_mode") != "source" or data.get("revision") != revision:
        return
    remote_assets = data.get("assets")
    local_assets = local.get("assets")
    if not isinstance(remote_assets, dict) or not isinstance(local_assets, dict):
        return
    filtered = []
    for asset in missing:
        row, expected = remote_assets.get(asset), local_assets.get(asset)
        if not isinstance(row, dict) or not isinstance(expected, dict):
            return
        if row.get("ready") is True:
            continue
        sha = expected.get("sha256")
        size = expected.get("download_bytes")
        if (
            row.get("ready") is not False
            or row.get("automatic_download_allowed") is not True
            or not isinstance(sha, str)
            or not re.fullmatch(r"[a-f0-9]{64}", sha)
            or type(size) is not int
            or size <= 0
            or row.get("sha256") != sha
            or row.get("download_bytes") != size
            or row.get("revision") != expected.get("revision")
        ):
            return
        filtered.append(asset)
    if not filtered:
        return
    if not await asyncio.to_thread(managed_endpoint_verified, root, base) or base != ai_media_assets_base():
        return
    # Once submitted, never replay a timed-out or ambiguous POST.
    job.push("running", "下载所选缺失素材…", step="models", progress_percent=97)
    try:
        response = await media_asset_request(
            "POST", f"{base}/download", body={"assets": filtered, "automatic": True}, timeout_sec=30
        )
        body = response.json()
        job_id = body.get("job_id") if isinstance(body, dict) else None
        if response.status_code != 200 or not isinstance(job_id, str) or not re.fullmatch(r"[a-f0-9-]{32,36}", job_id):
            outcome["asset_download_state"] = "busy" if response.status_code == 409 else "unknown"
            return
    except Exception:
        outcome["asset_download_state"] = "unknown"
        return
    outcome["download_started"] = True
    outcome["asset_download_job_id"] = job_id
    job.record_step_evidence(evidence={"asset_download_started": True}, artifact_ids=[job_id])
    deadline = time.monotonic() + 1800
    while time.monotonic() < deadline:
        if base != ai_media_assets_base() or not await asyncio.to_thread(managed_endpoint_verified, root, base):
            outcome["asset_download_state"] = "unknown"
            return
        try:
            response = await media_asset_request("GET", f"{base}/download/jobs/{job_id}", timeout_sec=5)
            data = response.json() if response.status_code == 200 else {}
            if not isinstance(data, dict):
                break
            phase = data.get("phase") or data.get("state")
            if phase in {"done", "succeeded", "completed"}:
                job.record_step_evidence(evidence={"asset_download_completed": True})
                outcome["asset_download_state"] = "done"
                outcome["restart_required"] = data.get("restart_required") is True
                if base != ai_media_assets_base() or not await asyncio.to_thread(managed_endpoint_verified, root, base):
                    outcome["asset_download_state"] = "unknown"
                    return
                status = await fetch_media_assets_status(timeout_sec=5)
                rows = status.get("assets") if status.get("ok") else None
                if isinstance(rows, dict):
                    outcome["missing_assets"] = [
                        asset
                        for asset in outcome["required_assets"]
                        if isinstance(rows.get(asset), dict) and rows[asset].get("ready") is False
                    ]
                    outcome["unknown_assets"] = [
                        asset
                        for asset in outcome["required_assets"]
                        if not isinstance(rows.get(asset), dict) or not isinstance(rows[asset].get("ready"), bool)
                    ]
                return
            if phase in {"failed", "error", "cancelled", "interrupted"}:
                outcome["asset_download_state"] = "failed"
                return
        except Exception:
            # Preserve job identity and keep rechecking; never submit again.
            pass
        await asyncio.sleep(2)
    outcome["asset_download_state"] = "unknown"

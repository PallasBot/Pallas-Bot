"""Authenticated read-only readiness snapshots and explicitly requested harmless probes."""

from __future__ import annotations

import copy
import hashlib
import math
import re
import time
from typing import Any

from pallas.core.platform.ai_callback.ai_bearer import resolve_ai_bearer_token
from pallas.core.platform.ai_callback.media_probe import issue_media_probe, revoke_media_probe
from pallas.product.llm.media_assets import ai_media_assets_base, media_asset_request

_CAPS = ("sing", "tts", "play", "request")
_last_probe: tuple[tuple[str, ...], dict[str, Any]] | None = None


def endpoint_identity() -> tuple[str, ...]:
    from pallas.console.cli.ai_ops import resolve_ai_repo_root
    from pallas.core.foundation.config.repo_settings import repo_settings_disk_revision

    base = ai_media_assets_base()
    bearer = hashlib.sha256(resolve_ai_bearer_token().encode()).hexdigest()
    try:
        root = resolve_ai_repo_root()
        stamps = []
        if root is not None:
            for relative in (".env", "data/media_models.json", "resource/media-assets-manifest.json"):
                try:
                    path = root / relative
                    st = path.stat()
                    if st.st_size > 1024**2:
                        raise OSError("revision_too_large")
                    stamps.append((st.st_mtime_ns, st.st_size, st.st_ino, hashlib.sha256(path.read_bytes()).digest()))
                except FileNotFoundError:
                    stamps.append(None)
        revision = hashlib.sha256(repr((str(root), repo_settings_disk_revision(), stamps)).encode()).hexdigest()
    except OSError:
        # Do not reuse proof when the current configuration cannot be verified.
        revision = ""
    return base, bearer, revision


def finite(value: Any) -> float | None:
    return float(value) if type(value) in (int, float) and math.isfinite(value) else None


def normalize_probe(data: Any, *, static: bool = False) -> dict[str, Any]:
    if not isinstance(data, dict) or data.get("probe_version") != 1:
        return {}
    checked, expires = finite(data.get("checked_at")), finite(data.get("expires_at"))
    now = time.time()
    if checked is None or checked > now + 5:
        return {}
    if not static and (expires is None or expires <= now or expires - checked > 600):
        return {}
    rows = data.get("capabilities")
    if not isinstance(rows, dict):
        return {}
    result = {}
    for cap in _CAPS:
        row = rows.get(cap)
        if not isinstance(row, dict) or not isinstance(row.get("checks"), dict):
            continue
        checks = {}
        for key in (
            "api_auth",
            "queue_consumer",
            "capability_registered",
            "callback",
            "assets",
            "device",
            "audio_tools",
            "voice",
            "model_inference",
            "asset_generation",
            "model_config",
            "source",
        ):
            value = row["checks"].get(key)
            value = value.get("status") if isinstance(value, dict) else None
            if isinstance(value, str) and value in {"passed", "unknown", "failed", "not_required"}:
                # GET never authorizes cached live-consumer or callback claims from a different request.
                if not static or key in {"api_auth", "assets", "voice", "model_config"} or value == "failed":
                    checks[key] = value
        result[cap] = checks
    revision = data.get("evidence_revision")
    revision = revision if isinstance(revision, str) and re.fullmatch(r"[a-zA-Z0-9._-]{1,128}", revision) else None
    return {
        "checked_at": None if static else checked,
        "expires_at": None if static else expires,
        "evidence_revision": revision,
        "capabilities": result,
    }


async def fetch_probe(*, selected: list[str] | None = None, explicit: bool = False) -> dict[str, Any]:
    global _last_probe
    chosen = [cap for cap in _CAPS if selected is None or cap in selected]
    endpoint = endpoint_identity()
    probe_id = issue_media_probe() if explicit else None
    consumed = False
    try:
        response = await media_asset_request(
            "POST" if explicit else "GET",
            f"{endpoint[0]}/readiness/probe"
            if explicit
            else f"{endpoint[0]}/readiness?capabilities={','.join(chosen)}",
            body={"capabilities": chosen, "callback_probe_id": probe_id} if explicit else None,
            timeout_sec=25 if explicit else 3,
        )
        data = normalize_probe(response.json(), static=not explicit) if response.status_code == 200 else {}
    except Exception:
        data = {}
    finally:
        if probe_id:
            consumed = revoke_media_probe(probe_id)
    if endpoint != endpoint_identity() or not data:
        _last_probe = None
        return {}
    if explicit:
        for checks in data["capabilities"].values():
            if checks.get("callback") == "passed" and not consumed:
                checks["callback"] = "unknown"
        data["probed_capabilities"] = list(data["capabilities"])
        _last_probe = (endpoint, copy.deepcopy(data)) if endpoint[-1] else None
        return data

    cached = _last_probe
    if not cached or cached[0] != endpoint or not endpoint[-1] or cached[1]["expires_at"] <= time.time():
        _last_probe = None
        return data
    if cached[1].get("evidence_revision") != data.get("evidence_revision"):
        _last_probe = None
        return data
    if any(row.get("api_auth") != "passed" for row in data["capabilities"].values()):
        _last_probe = None
        return data
    merged = copy.deepcopy(data)
    live = cached[1]
    active = []
    for cap, checks in merged["capabilities"].items():
        if cap in live["capabilities"]:
            if any(status == "failed" for status in checks.values()):
                live["capabilities"].pop(cap, None)
                continue
            prior = live["capabilities"][cap]
            # Fresh static failures override and invalidate the corresponding cached proof.
            # Do not turn unexecuted GET observations into live probe evidence.
            current = {**prior, **checks}
            for key in ("api_auth", "assets", "voice", "model_config"):
                if key in prior and key not in checks:
                    current[key] = "unknown"
            merged["capabilities"][cap] = current
            active.append(cap)
    merged["probed_capabilities"] = active
    if not live["capabilities"]:
        _last_probe = None
    # Keep the original probe window; GET never extends it.
    merged["checked_at"] = live["checked_at"]
    merged["expires_at"] = live["expires_at"]
    return merged

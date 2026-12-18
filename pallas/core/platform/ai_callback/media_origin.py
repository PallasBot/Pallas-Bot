"""Stable origin fingerprint for local media task binding; never store URLs or credentials."""

from __future__ import annotations

import hashlib
from urllib.parse import urlsplit


def media_submit_origin(base: str) -> str | None:
    try:
        parts = urlsplit(base.rstrip("/"))
        host = parts.hostname
        if (
            parts.scheme not in {"http", "https"}
            or not host
            or parts.username is not None
            or parts.password is not None
            or "?" in base
            or "#" in base
        ):
            return None
        port = parts.port if parts.port is not None else (443 if parts.scheme == "https" else 80)
        if not 1 <= port <= 65535:
            return None
        host = f"[{host}]" if ":" in host else host
        canonical = f"{parts.scheme}://{host.lower()}:{port}{parts.path.rstrip('/')}"
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    except (AttributeError, ValueError):
        return None

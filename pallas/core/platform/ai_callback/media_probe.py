"""Short-lived, one-use callback observations; never register or claim media tasks."""

from __future__ import annotations

import secrets
import threading
import time

_lock = threading.Lock()
_pending: dict[str, float] = {}
_observed: dict[str, float] = {}
_TTL = 60.0
_MAX = 64


def issue_media_probe() -> str:
    with _lock:
        now = time.monotonic()
        for key in list(_pending):
            if _pending[key] <= now:
                del _pending[key]
        for key in list(_observed):
            if _observed[key] <= now:
                del _observed[key]
        if len(_pending) + len(_observed) >= _MAX:
            raise RuntimeError("media_probe_busy")
        probe_id = secrets.token_hex(16)
        _pending[probe_id] = now + _TTL
        return probe_id


def consume_media_probe(probe_id: str) -> bool:
    with _lock:
        expires = _pending.pop(probe_id, None)
        if expires is None or time.monotonic() >= expires:
            return False
        _observed[probe_id] = expires
        return True


def revoke_media_probe(probe_id: str) -> bool:
    with _lock:
        _pending.pop(probe_id, None)
        expires = _observed.pop(probe_id, None)
        return expires is not None and expires > time.monotonic()

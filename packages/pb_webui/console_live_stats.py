"""单进程控制台指标快照。"""

from __future__ import annotations

import json
import os
import stat
import threading
import time
from hashlib import blake2b
from typing import TYPE_CHECKING, Any

from packages.pb_webui.daily_stats_store import interprocess_stats_lock
from packages.pb_webui.data_dir import pb_webui_data_dir

if TYPE_CHECKING:
    from pathlib import Path

_STORE_VER = 1
_CACHE_LOCK = threading.Lock()
type DiskSignature = tuple[int, int, int, int, int]
_disk_cache: tuple[str, DiskSignature, dict[str, Any], bytes] | None = None
_tmp_cleanup: tuple[str, float] | None = None


def live_stats_path():
    return pb_webui_data_dir() / "console_live_stats.json"


def _read_raw() -> dict[str, Any]:
    p = live_stats_path()
    if not p.is_file():
        return {"v": _STORE_VER, "bots": {}}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"v": _STORE_VER, "bots": {}}
    if not isinstance(raw, dict):
        return {"v": _STORE_VER, "bots": {}}
    bots = raw.get("bots")
    if not isinstance(bots, dict):
        raw["bots"] = {}
    raw.setdefault("v", _STORE_VER)
    return raw


def read_bots_for_boot() -> dict[str, dict[str, Any]]:
    bots = _read_raw().get("bots")
    if not isinstance(bots, dict):
        return {}
    return {str(k): v for k, v in bots.items() if isinstance(v, dict)}


def preserve_matcher_hist_from_disk(
    bots: dict[str, Any],
    *,
    current: dict[str, Any] | None = None,
) -> dict[str, Any]:
    old_bots = (current if current is not None else _read_raw()).get("bots")
    if not isinstance(old_bots, dict):
        return bots
    merged: dict[str, Any] = {}
    for sid, rec in bots.items():
        row = dict(rec) if isinstance(rec, dict) else {}
        prev = old_bots.get(sid)
        if isinstance(prev, dict):
            hist = prev.get("matcher_hist")
            if isinstance(hist, list) and hist:
                row["matcher_hist"] = hist
        merged[str(sid)] = row
    return merged


def clear_live_stats_cache() -> None:
    global _disk_cache, _tmp_cleanup
    with _CACHE_LOCK:
        _disk_cache = None
        _tmp_cleanup = None


def disk_signature(path: Path) -> DiskSignature | None:
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def clean_stale_stats_temps(path: Path) -> None:
    from pallas.console.cli.process_util import pid_alive

    global _tmp_cleanup
    path_key = str(path)
    now = time.monotonic()
    if _tmp_cleanup is not None and _tmp_cleanup[0] == path_key and now < _tmp_cleanup[1]:
        return
    _tmp_cleanup = (path_key, now + 3600)
    cutoff = time.time() - 60
    for tmp in path.parent.glob(f"{path.stem}.*.tmp"):
        pid_text = tmp.stem.removeprefix(f"{path.stem}.")
        if not (pid_text.isascii() and pid_text.isdecimal()):
            continue
        try:
            pid = int(pid_text)
            if pid == os.getpid():
                continue
            st = tmp.lstat()
            if stat.S_ISREG(st.st_mode) and st.st_mtime < cutoff and not pid_alive(pid):
                tmp.unlink(missing_ok=True)
        except (OSError, ValueError, OverflowError):
            continue


def encode_bots(bots: dict[str, Any]) -> bytes:
    return json.dumps(bots, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def write_stats_body(path: Path, body: bytes) -> None:
    tmp = path.with_name(f"{path.stem}.{os.getpid()}.tmp")
    try:
        with tmp.open("wb") as handle:
            handle.write(f'{{"v":{_STORE_VER},"updated_at":{time.time()},"bots":'.encode())
            handle.write(body)
            handle.write(b"}")
        tmp.replace(path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def write_bots_sync(bots: dict[str, Any], *, preserve_matcher_hist: bool = False) -> bool:
    """Persist a private runtime snapshot whose rows may be retained by the cache."""
    global _disk_cache
    path = live_stats_path()
    path_key = str(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _CACHE_LOCK, interprocess_stats_lock():
        clean_stale_stats_temps(path)
        signature = disk_signature(path)
        current: dict[str, Any] = {}
        previous_digest = None
        if signature is None:
            _disk_cache = None
        elif _disk_cache is not None and _disk_cache[:2] == (path_key, signature):
            _, _, current, previous_digest = _disk_cache
        else:
            current = _read_raw()["bots"]
            previous_digest = blake2b(encode_bots(current)).digest()
            _disk_cache = (path_key, signature, current, previous_digest)

        updates = preserve_matcher_hist_from_disk(bots, current={"bots": current}) if preserve_matcher_hist else bots
        body_bots = current | updates
        if not body_bots and signature is None:
            return False
        body = encode_bots(body_bots)
        digest = blake2b(body).digest()
        if digest == previous_digest:
            return False
        write_stats_body(path, body)
        signature = disk_signature(path)
        _disk_cache = (path_key, signature, body_bots, digest) if signature is not None else None
        return True

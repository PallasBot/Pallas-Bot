"""自动记忆写入共享状态：跨进程冷却、摘要去重签名与摘要 in-flight 租约。

状态落在 ``data/pb_webui/pallas_llm/memory_auto_state.json``（遵守 ``PALLAS_DATA_DIR``），
所有写操作使用跨进程文件锁和原子替换；读取异常按无状态降级，不阻断记忆写入主流程。
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from nonebot import logger

from pallas.core.foundation.fs_lock import atomic_write_text, interprocess_file_lock
from pallas.core.foundation.logging import log_rate_limited
from pallas.core.foundation.paths import plugin_data_dir

DEFAULT_INFLIGHT_TTL_SEC = 300

_STATE_VERSION = 1
_STATE_CACHE_LOCK = threading.Lock()
_STATE_CACHE: dict[str, tuple[tuple[int, int, int] | None, dict[str, Any]]] = {}


def memory_auto_state_path() -> Path:
    override = str(os.environ.get("PALLAS_MEMORY_AUTO_STATE_PATH") or "").strip()
    if override:
        return Path(override)
    env_dir = str(os.environ.get("PALLAS_DATA_DIR") or "").strip()
    root = Path(env_dir) / "pallas_llm" if env_dir else plugin_data_dir("pb_webui", create=True) / "pallas_llm"
    root.mkdir(parents=True, exist_ok=True)
    return root / "memory_auto_state.json"


def _empty_state() -> dict[str, Any]:
    return {
        "version": _STATE_VERSION,
        "cooldown": {},
        "summary_signature": {},
        "inflight": {},
    }


def _normalize_state(raw: object) -> dict[str, Any]:
    state = _empty_state()
    if not isinstance(raw, dict):
        return state
    cooldown = raw.get("cooldown")
    if isinstance(cooldown, dict):
        state["cooldown"] = {str(key): float(value or 0.0) for key, value in cooldown.items() if str(key)}
    signatures = raw.get("summary_signature")
    if isinstance(signatures, dict):
        state["summary_signature"] = {str(key): str(value) for key, value in signatures.items() if str(key)}
    inflight = raw.get("inflight")
    if isinstance(inflight, dict):
        state["inflight"] = {str(key): float(value or 0.0) for key, value in inflight.items() if str(key)}
    return state


def _read_state(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _empty_state()
    except OSError as exc:
        log_rate_limited(
            logger,
            "warning",
            "llm.memory_auto_state.read_failed",
            "自动记忆共享状态读取失败，按无状态处理：[{}]",
            exc,
        )
        return _empty_state()
    if not text.strip():
        return _empty_state()
    try:
        raw = json.loads(text)
    except (OSError, ValueError) as exc:
        log_rate_limited(
            logger,
            "warning",
            "llm.memory_auto_state.read_failed",
            "自动记忆共享状态 JSON 无法解析，按无状态处理：[{}]",
            exc,
        )
        return _empty_state()
    return _normalize_state(raw)


def _state_file_sig(path: Path) -> tuple[int, int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def _read_state_cached(path: Path) -> dict[str, Any]:
    """只读热路径缓存：按 (mtime_ns, size) 复用已解析状态，跨进程写入后自动失效。"""
    key = str(path)
    sig = _state_file_sig(path)
    with _STATE_CACHE_LOCK:
        cached = _STATE_CACHE.get(key)
        if cached is not None and cached[0] == sig:
            return cached[1]
    state = _empty_state() if sig is None else _read_state(path)
    with _STATE_CACHE_LOCK:
        _STATE_CACHE[key] = (sig, state)
    return state


def _write_state(path: Path, state: dict[str, Any]) -> None:
    atomic_write_text(path, json.dumps(state, ensure_ascii=False, indent=2) + "\n")
    with _STATE_CACHE_LOCK:
        _STATE_CACHE.pop(str(path), None)


def _state_key(bot_id: int, group_id: int, scope: str = "") -> str:
    prefix = f"{scope}:" if scope else ""
    return f"{prefix}{int(bot_id)}:{int(group_id)}"


def _cleanup_expired_inflight(state: dict[str, Any], *, now: float) -> bool:
    inflight = state.get("inflight")
    if not isinstance(inflight, dict):
        return False
    expired = [key for key, expires in inflight.items() if float(expires or 0.0) <= now]
    for key in expired:
        inflight.pop(key, None)
    return bool(expired)


def cooldown_ok(bot_id: int, group_id: int, *, cooldown_sec: int, scope: str = "episode") -> bool:
    if int(cooldown_sec) <= 0:
        return True
    state = _read_state_cached(memory_auto_state_path())
    last = float(state["cooldown"].get(_state_key(bot_id, group_id, scope)) or 0.0)
    if last <= 0:
        return True
    return (time.time() - last) >= float(cooldown_sec)


def mark_cooldown(bot_id: int, group_id: int, *, scope: str = "episode") -> None:
    path = memory_auto_state_path()
    key = _state_key(bot_id, group_id, scope)
    with interprocess_file_lock(path.with_suffix(path.suffix + ".lock")):
        state = _read_state(path)
        state["cooldown"][key] = time.time()
        _write_state(path, state)


def extraction_path(task: str) -> Path:
    path = memory_auto_state_path()
    return path.with_name(f"{path.stem}_{task}.json")


def extraction_count(task: str) -> int:
    return len(_read_state_cached(extraction_path(task))["cooldown"])


def extraction_ready(task: str, key: str, cooldown: int) -> bool:
    state = _read_state_cached(extraction_path(task))
    now = time.time()
    return state["inflight"].get(key, 0) <= now and state["cooldown"].get(key, 0) + cooldown <= now


def reserve_extraction(task: str, key: str, signature: str, cooldown: int, limit: int) -> bool:
    from pallas.product.llm.daily_budget import reserve_today
    from pallas.product.llm.task_metrics import record_bot_llm_task

    path = extraction_path(task)
    with interprocess_file_lock(path.with_suffix(".lock")):
        state = _read_state(path)
        now = time.time()
        _cleanup_expired_inflight(state, now=now)
        for old, ts in list(state["cooldown"].items()):
            if now - ts > 7 * 86400:
                del state["cooldown"][old]
                state["summary_signature"].pop(old, None)
        if key in state["inflight"] or state["cooldown"].get(key, 0) + cooldown > now:
            return False
        if state["summary_signature"].get(key) == signature:
            record_bot_llm_task(task, "extract_duplicate")
            return False
        if not reserve_today(task, limit=limit):
            return False
        state["cooldown"][key] = now
        state["inflight"][key] = now + DEFAULT_INFLIGHT_TTL_SEC
        _write_state(path, state)
        return True


def finish_extraction(task: str, key: str, signature: str | None) -> None:
    path = extraction_path(task)
    with interprocess_file_lock(path.with_suffix(".lock")):
        state = _read_state(path)
        state["inflight"].pop(key, None)
        if signature:
            state["summary_signature"][key] = signature
        _write_state(path, state)


def summary_signature_matches(bot_id: int, group_id: int, signature: str) -> bool:
    state = _read_state(memory_auto_state_path())
    return state["summary_signature"].get(_state_key(bot_id, group_id)) == str(signature)


def remember_summary_signature(bot_id: int, group_id: int, signature: str) -> None:
    path = memory_auto_state_path()
    key = _state_key(bot_id, group_id)
    with interprocess_file_lock(path.with_suffix(path.suffix + ".lock")):
        state = _read_state(path)
        state["summary_signature"][key] = str(signature)
        _write_state(path, state)


def summary_inflight_active(bot_id: int, group_id: int) -> bool:
    state = _read_state(memory_auto_state_path())
    return float(state["inflight"].get(_state_key(bot_id, group_id)) or 0.0) > time.time()


def acquire_summary_inflight(
    bot_id: int,
    group_id: int,
    *,
    ttl_sec: int = DEFAULT_INFLIGHT_TTL_SEC,
) -> bool:
    path = memory_auto_state_path()
    key = _state_key(bot_id, group_id)
    now = time.time()
    with interprocess_file_lock(path.with_suffix(path.suffix + ".lock")):
        state = _read_state(path)
        _cleanup_expired_inflight(state, now=now)
        if float(state["inflight"].get(key) or 0.0) > now:
            _write_state(path, state)
            return False
        state["inflight"][key] = now + max(1, int(ttl_sec))
        _write_state(path, state)
        return True


def release_summary_inflight(bot_id: int, group_id: int) -> None:
    path = memory_auto_state_path()
    key = _state_key(bot_id, group_id)
    now = time.time()
    with interprocess_file_lock(path.with_suffix(path.suffix + ".lock")):
        state = _read_state(path)
        changed = _cleanup_expired_inflight(state, now=now)
        if key in state["inflight"]:
            state["inflight"].pop(key, None)
            changed = True
        if changed:
            _write_state(path, state)


def clear_memory_auto_state_for_tests() -> None:
    path = memory_auto_state_path()
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass


def auto_state_snapshot() -> dict[str, Any]:
    state = _read_state(memory_auto_state_path())
    now = time.time()
    return {
        "tracked_groups": len(state["cooldown"]),
        "in_flight": sum(1 for expires in state["inflight"].values() if float(expires or 0.0) > now),
        "summary_signatures": len(state["summary_signature"]),
    }

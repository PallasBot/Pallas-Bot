from __future__ import annotations

import json
import threading
import time
from collections import deque
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from pallas.core.foundation.fs_lock import atomic_write_text
from pallas.core.foundation.paths import plugin_data_dir

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

_TRACE_LOCK = threading.Lock()
_MAX_LINES = 5000
_COMPACT_HIGH_WATER = 6000
type TraceRevision = tuple[int, int, int, int, int]
_trace_state_path = ""
_trace_state_revision: TraceRevision | None = None
_trace_state_line_count: int | None = None


def repeater_opportunity_trace_path() -> Path:
    return plugin_data_dir("pb_webui", create=True) / "repeater_opportunity_trace.jsonl"


def _trace_path_key(path: Path) -> str:
    return str(path.absolute())


def _trace_revision(path: Path) -> TraceRevision | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


def _trace_line_count(path: Path) -> int:
    global _trace_state_path, _trace_state_revision, _trace_state_line_count
    path_key = _trace_path_key(path)
    revision = _trace_revision(path)
    if _trace_state_path == path_key and _trace_state_revision == revision and _trace_state_line_count is not None:
        return _trace_state_line_count
    line_count = 0
    if revision is not None:
        try:
            with path.open("rb") as handle:
                line_count = sum(1 for _ in handle)
        except OSError:
            pass
    _trace_state_path = path_key
    _trace_state_revision = revision
    _trace_state_line_count = line_count
    return line_count


def _note_trace_append(path: Path, line_count: int) -> None:
    global _trace_state_path, _trace_state_revision, _trace_state_line_count
    _trace_state_path = _trace_path_key(path)
    _trace_state_revision = _trace_revision(path)
    _trace_state_line_count = line_count


@contextmanager
def interprocess_trace_lock(path: Path) -> Generator[None, None, None]:
    """跨 hub/worker 互斥，避免共用固定 .tmp 时 os.replace 竞态。"""
    from pallas.core.foundation.fs_lock import interprocess_file_lock

    with interprocess_file_lock(path.with_suffix(path.suffix + ".lock")):
        yield


def append_repeater_opportunity_trace(row: dict[str, Any]) -> bool:
    payload = {
        "ts": int(time.time()),
        **dict(row or {}),
    }
    line = json.dumps(payload, ensure_ascii=False)
    path = repeater_opportunity_trace_path()
    with _TRACE_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with interprocess_trace_lock(path):
                line_count = _trace_line_count(path)
                if line_count < _COMPACT_HIGH_WATER:
                    with path.open("a", encoding="utf-8") as handle:
                        handle.write(line + "\n")
                    _note_trace_append(path, line_count + 1)
                else:
                    with path.open(encoding="utf-8") as handle:
                        previous = [row.rstrip("\n") for row in handle]
                    previous.append(line)
                    previous = previous[-_MAX_LINES:]
                    atomic_write_text(path, "\n".join(previous) + "\n")
                    _note_trace_append(path, len(previous))
            return True
        except OSError:
            # 埋点失败不应打断消息处理
            return False


def read_recent_repeater_opportunity_trace(*, limit: int = 200) -> list[dict[str, Any]]:
    path = repeater_opportunity_trace_path()
    if not path.is_file():
        return []
    try:
        with path.open(encoding="utf-8") as handle:
            lines = deque(handle, maxlen=max(1, int(limit)))
    except OSError:
        return []
    rows: list[dict[str, Any]] = []
    for line in lines:
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def append_conversation_decision_trace(trace_row: dict[str, Any]) -> bool:
    payload = dict(trace_row or {})
    payload.setdefault("kind", "conversation_decision_trace")
    return append_repeater_opportunity_trace(payload)

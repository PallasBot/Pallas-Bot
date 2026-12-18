"""AI 扩展日志文件尾部 SSE（按实际文件字节偏移续传）。"""

from __future__ import annotations

import asyncio
import json
import os
import stat
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pallas.console.web.ai_extension_log_remote import log_error

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable
    from pathlib import Path

MAX_LOG_READ_BYTES = 256_000


def _sse_data(payload: dict[str, Any], *, event_id: int | None = None) -> str:
    body = json.dumps(payload, ensure_ascii=False)
    if event_id is None:
        return f"data: {body}\n\n"
    return f"id: {event_id}\ndata: {body}\n\n"


def log_path_present(path: Path) -> bool:
    """不可读但已配置的文件进入本机错误处理；仅缺失时回退远端。"""
    try:
        path.stat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def open_log_fd(path: Path, allowed: Callable[[str], bool]) -> int:
    """检查解析后的路径，并在支持 dir_fd 的平台无链接地逐级打开。"""
    path = path.resolve()
    if not allowed(str(path)):
        raise PermissionError("log path denied")
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    if os.open in os.supports_dir_fd and hasattr(os, "O_NOFOLLOW"):
        dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        current = os.open(path.anchor, dir_flags)
        try:
            for component in path.parts[1:-1]:
                next_fd = os.open(component, dir_flags, dir_fd=current)
                os.close(current)
                current = next_fd
            fd = os.open(path.name, flags | os.O_NOFOLLOW, dir_fd=current)
        finally:
            os.close(current)
    else:
        fd = os.open(path, flags | getattr(os, "O_BINARY", 0))
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("not a regular log file")
        if not allowed(str(path.resolve())) or not os.path.samestat(info, path.stat()):
            raise PermissionError("log path changed")
    except BaseException:
        os.close(fd)
        raise
    return fd


@dataclass
class LogReadBatch:
    offset: int
    records: list[tuple[int, str]]
    identity: tuple[int, int]
    skipping_line: bool = False
    gap: bool = False
    has_more: bool = False


def read_log_records(
    path: Path,
    *,
    offset: int,
    initial_tail_bytes: int,
    allowed: Callable[[str], bool],
    last_identity: tuple[int, int] | None = None,
    skipping_line: bool = False,
) -> LogReadBatch:
    """有界读取，完整行保留真实字节偏移；轮转、截断时重置游标。"""
    with os.fdopen(open_log_fd(path, allowed), "rb") as fh:
        info = os.fstat(fh.fileno())
        identity = (info.st_dev, info.st_ino)
        size = info.st_size
        if size < offset or last_identity is not None and last_identity != identity:
            offset = 0
            skipping_line = False
        start = offset
        tail = min(MAX_LOG_READ_BYTES, initial_tail_bytes)
        if offset == 0 and tail > 0 and size > tail:
            start = size - tail
            # 截取起点刚好是行首时不能删去完整行。
            fh.seek(start - 1)
            skipping_line = fh.read(1) != b"\n"
        fh.seek(start)
        raw = fh.read(min(MAX_LOG_READ_BYTES, max(0, size - start)))
    if skipping_line and raw:
        nl = raw.find(b"\n")
        if nl < 0:
            end = start + len(raw)
            return LogReadBatch(end, [], identity, skipping_line=True, has_more=end < size)
        raw = raw[nl + 1 :]
        start += nl + 1
        skipping_line = False
    records = []
    pos = start
    for line in raw.split(b"\n")[:-1]:
        pos += len(line) + 1
        records.append((pos, line.removesuffix(b"\r").decode("utf-8", errors="replace")))
    if not records and len(raw) == MAX_LOG_READ_BYTES:
        # 单条日志超过上限：只提示一次并持续跳过到换行，绝不将片段当完整行。
        end = start + len(raw)
        return LogReadBatch(end, [], identity, skipping_line=True, gap=True, has_more=end < size)
    return LogReadBatch(pos, records, identity, skipping_line=skipping_line, has_more=bool(records) and pos < size)


def read_ai_log_chunk(
    path: Path,
    *,
    offset: int,
    initial_tail_bytes: int = 64_000,
    allowed: Callable[[str], bool] | None = None,
) -> tuple[int, list[str]]:
    """从 offset 读完整行；offset==0 且文件较大时先跳至尾部。"""
    check = allowed or (lambda _path: True)
    batch = read_log_records(
        path,
        offset=offset,
        initial_tail_bytes=initial_tail_bytes,
        allowed=check,
    )
    return batch.offset, [line for _, line in batch.records]


async def iter_ai_log_file_sse(
    path: Path,
    *,
    kind: str,
    last_event_id: int | None = None,
    poll_interval_sec: float = 0.75,
    initial_tail_bytes: int = 64_000,
    missing_message: str | None = None,
    allowed: Callable[[str], bool] | None = None,
    reselect_empty: Callable[[], bool] | None = None,
) -> AsyncIterator[str]:
    """跟读本地日志文件；事件 id 为读完该行后的真实字节偏移。"""
    path_s = str(path)
    offset = max(0, int(last_event_id or 0))
    check = allowed or (lambda _path: True)
    identity = None
    skipping_line = False
    first = True
    while True:
        try:
            batch = await asyncio.to_thread(
                read_log_records,
                path,
                offset=offset,
                initial_tail_bytes=initial_tail_bytes if first else 0,
                allowed=check,
                last_identity=identity,
                skipping_line=skipping_line,
            )
            offset, identity = batch.offset, batch.identity
            skipping_line = batch.skipping_line
        except FileNotFoundError:
            if not first:
                # 轮转中的短暂缺失不终止连接，下次打开新文件检查身份。
                yield ": heartbeat\n\n"
                await asyncio.sleep(poll_interval_sec)
                continue
            error = log_error(kind, path_s, "local", "log_missing")
            if missing_message:
                error["error"] = missing_message
            yield _sse_data({"type": "error", **{k: v for k, v in error.items() if k != "lines"}})
            return
        except (OSError, RuntimeError, ValueError) as exc:
            code = "path_denied" if isinstance(exc, PermissionError) and not check(path_s) else "log_unreadable"
            error = log_error(kind, path_s, "local", code)
            yield _sse_data({"type": "error", **{k: v for k, v in error.items() if k != "lines"}})
            return
        if first:
            yield _sse_data({"type": "ready", "kind": kind, "path": path_s, "source": "local"})
            first = False
        if batch.gap:
            yield _sse_data({
                "type": "warning",
                "kind": kind,
                "path": path_s,
                "source": "local",
                "code": "window_gap",
                "message": "本机日志存在超长行，已跳过无法完整读取的内容",
            })
        elif not batch.records:
            # A formerly empty standard launcher log may now have data in its
            # same-installation alias. Close, so the client reconnects with a
            # fresh source and byte cursor; never mix offsets from two files.
            if offset == 0 and reselect_empty and await asyncio.to_thread(reselect_empty):
                return
            yield ": heartbeat\n\n"
        for pos, line in batch.records:
            yield _sse_data(
                {"type": "line", "kind": kind, "path": path_s, "line": line, "source": "local"},
                event_id=pos,
            )
        await asyncio.sleep(0 if batch.has_more else poll_interval_sec)

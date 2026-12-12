"""跨进程文件锁与原子写，供分片多 worker 共用落盘。"""

from __future__ import annotations

import errno
import os
import stat
import sys
import threading
import time
from contextlib import contextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

_WIN_LOCK_TIMEOUT_SEC = 10.0


def append_regular_file(path: Path, text: str) -> None:
    """Append UTF-8 text through a non-blocking, no-follow open to a regular file."""
    if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_NONBLOCK"):
        raise NotImplementedError("safe non-blocking append is unavailable")

    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    fd = os.open(path, flags, 0o666)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "append target is not a regular file", os.fspath(path))
        remaining = memoryview(text.encode("utf-8"))
        while remaining:
            try:
                written = os.write(fd, remaining)
            except InterruptedError:
                continue
            if written <= 0:
                raise OSError(errno.EIO, "short append write", os.fspath(path))
            remaining = remaining[written:]
    finally:
        os.close(fd)


def _open_lock_file(lock_path: Path) -> int:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        existing = lock_path.lstat()
    except FileNotFoundError:
        existing = None
    if existing is not None and not stat.S_ISREG(existing.st_mode):
        raise OSError(errno.EINVAL, "lock path is not a regular file", str(lock_path))
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(lock_path), flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "lock path is not a regular file", str(lock_path))
    except BaseException:
        os.close(fd)
        raise
    return fd


def _open_lock_file_at(directory_fd: int, lock_name: str) -> int:
    if not lock_name or lock_name in {".", ".."} or "/" in lock_name or "\\" in lock_name:
        raise ValueError("lock name must be a single path component")
    if not hasattr(os, "O_NOFOLLOW") or os.open not in os.supports_dir_fd:
        raise NotImplementedError("secure relative lock files are not supported")
    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW
    fd = os.open(lock_name, flags, 0o666, dir_fd=directory_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "lock path is not a regular file", lock_name)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _is_win32_lock_contention(exc: OSError) -> bool:
    return exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK) or getattr(exc, "winerror", None) in (32, 33)


def _acquire_win32_lock(fd: int) -> None:
    import msvcrt

    if os.fstat(fd).st_size < 1:
        os.write(fd, b"\0")
    # LK_LOCK 阻塞式等待是每秒轮询一次（最长 ~10s 后抛错）：锁释放后
    # 等待者仍要等满一个轮询周期才拿到锁。改用非阻塞 LK_NBLCK 短轮询，
    # 锁持有段都是毫秒级临界区，等待延迟随之降到毫秒级。
    deadline = time.monotonic() + _WIN_LOCK_TIMEOUT_SEC
    while True:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return
        except OSError as exc:
            if not _is_win32_lock_contention(exc):
                raise
            if time.monotonic() >= deadline:
                raise TimeoutError("timed out waiting for Windows file lock") from exc
            time.sleep(0.01)


def _release_win32_lock(fd: int) -> None:
    import msvcrt

    os.lseek(fd, 0, os.SEEK_SET)
    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


@contextmanager
def interprocess_file_lock(lock_path: Path) -> Generator[None, None, None]:
    """跨进程排他锁；Unix 用 fcntl，Windows 用 msvcrt。"""
    fd = _open_lock_file(lock_path)
    acquired = False
    try:
        if sys.platform == "win32":
            _acquire_win32_lock(fd)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
        acquired = True
        yield
    finally:
        if acquired:
            try:
                if sys.platform == "win32":
                    _release_win32_lock(fd)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass


@contextmanager
def try_interprocess_file_lock(
    lock_path: Path | str,
    *,
    timeout_sec: float = 0.0,
    dir_fd: int | None = None,
) -> Generator[bool, None, None]:
    """限时获取跨进程排他锁；超时则 yield False。可相对目录 fd 安全打开锁文件。"""
    fd = _open_lock_file(lock_path) if dir_fd is None else _open_lock_file_at(dir_fd, os.fspath(lock_path))
    acquired = False
    try:
        deadline = time.monotonic() + max(0.0, timeout_sec)
        if sys.platform == "win32":
            import msvcrt

            if os.fstat(fd).st_size < 1:
                os.write(fd, b"\0")
            while True:
                os.lseek(fd, 0, os.SEEK_SET)
                try:
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    acquired = True
                    break
                except OSError as exc:
                    if not _is_win32_lock_contention(exc):
                        raise
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    time.sleep(min(0.005, remaining))
        else:
            import fcntl

            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                    break
                except BlockingIOError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    time.sleep(min(0.005, remaining))
        if not acquired:
            yield False
            return
        yield True
    finally:
        if acquired:
            try:
                if sys.platform == "win32":
                    _release_win32_lock(fd)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass


def atomic_write_text(path: Path, text: str, *, encoding: str = "utf-8") -> None:
    """唯一 tmp + replace，避免分片下共用固定 .tmp 竞态。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.stem}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(text, encoding=encoding)
        tmp.replace(path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass

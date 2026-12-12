from __future__ import annotations

import concurrent.futures
import errno
import os
import sys
import types

import pytest

from pallas.core.foundation import fs_lock
from pallas.core.foundation.fs_lock import atomic_write_text, interprocess_file_lock, try_interprocess_file_lock


def test_atomic_write_text_unique_tmp(tmp_path) -> None:
    path = tmp_path / "rows.jsonl"

    def write_one(i: int) -> None:
        with interprocess_file_lock(path.with_suffix(path.suffix + ".lock")):
            previous = path.read_text(encoding="utf-8") if path.is_file() else ""
            atomic_write_text(path, previous + f"{i}\n")

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(write_one, range(40)))

    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 40
    assert not list(tmp_path.glob("*.tmp"))


def test_file_lock_closes_descriptor_when_unlock_fails(tmp_path, monkeypatch) -> None:
    opened: list[int] = []
    original_open = os.open

    def record_open(*args, **kwargs):
        fd = original_open(*args, **kwargs)
        opened.append(fd)
        return fd

    def fail_unlock(fd: int) -> None:
        raise OSError("unlock failed")

    monkeypatch.setattr(fs_lock.os, "open", record_open)
    monkeypatch.setattr(fs_lock.sys, "platform", "win32")
    monkeypatch.setattr(fs_lock, "_acquire_win32_lock", lambda fd: None)
    monkeypatch.setattr(fs_lock, "_release_win32_lock", fail_unlock)

    with interprocess_file_lock(tmp_path / "settings.lock"):
        pass

    with pytest.raises(OSError):
        os.fstat(opened[0])


def test_win32_lock_propagates_permanent_system_error_without_retry(tmp_path, monkeypatch) -> None:
    calls = []
    msvcrt = types.SimpleNamespace(LK_NBLCK=1)

    def fail_lock(*_args):
        calls.append(True)
        raise OSError(errno.EINVAL, "invalid lock operation")

    msvcrt.locking = fail_lock
    monkeypatch.setitem(sys.modules, "msvcrt", msvcrt)
    monkeypatch.setattr(fs_lock.time, "sleep", lambda *_args: pytest.fail("permanent error must not retry"))
    fd = os.open(tmp_path / "lock", os.O_CREAT | os.O_RDWR)
    try:
        with pytest.raises(OSError, match="invalid lock operation"):
            fs_lock._acquire_win32_lock(fd)
    finally:
        os.close(fd)

    assert calls == [True]


def test_win32_lock_contention_has_a_bounded_wait(tmp_path, monkeypatch) -> None:
    msvcrt = types.SimpleNamespace(LK_NBLCK=1)
    calls = []

    def contention(*_args):
        calls.append(True)
        raise OSError(errno.EACCES, "lock held")

    msvcrt.locking = contention
    monkeypatch.setitem(sys.modules, "msvcrt", msvcrt)
    now = iter((0.0, 11.0))
    monkeypatch.setattr(fs_lock.time, "monotonic", lambda: next(now))
    monkeypatch.setattr(fs_lock.time, "sleep", lambda *_args: None)
    fd = os.open(tmp_path / "lock", os.O_CREAT | os.O_RDWR)
    try:
        with pytest.raises(TimeoutError, match="timed out"):
            fs_lock._acquire_win32_lock(fd)
    finally:
        os.close(fd)

    assert calls == [True]


def test_try_file_lock_returns_false_without_waiting_on_contention(tmp_path, monkeypatch) -> None:
    msvcrt = types.SimpleNamespace(LK_NBLCK=1)

    def contention(*_args):
        raise OSError(errno.EACCES, "lock held")

    msvcrt.locking = contention
    monkeypatch.setitem(sys.modules, "msvcrt", msvcrt)
    monkeypatch.setattr(fs_lock.sys, "platform", "win32")

    with try_interprocess_file_lock(tmp_path / "busy.lock") as acquired:
        assert acquired is False

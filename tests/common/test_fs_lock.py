from __future__ import annotations

import concurrent.futures
import os

import pytest

from pallas.core.foundation import fs_lock
from pallas.core.foundation.fs_lock import atomic_write_text, interprocess_file_lock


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

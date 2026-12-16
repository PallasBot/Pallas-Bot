from __future__ import annotations

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from pallas.product.llm.orchestration import task_store


def isolate_task_store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setattr(task_store, "plugin_data_dir", lambda _name, create=True: tmp_path)
    return task_store._path()


def reminder(name: str, run_at: int, *, owner: bool = True) -> dict[str, object]:
    row: dict[str, object] = {
        "task_id": name,
        "name": "reminder",
        "status": "pending",
        "payload": {"text": name},
        "run_at": run_at,
        "expires_at": run_at + 1000,
        "interval_sec": 0,
    }
    if owner:
        row.update(bot_id=1, group_id=2, user_id=3)
    return row


def count_loads(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    original = task_store._load_unlocked
    calls = [0]

    def counted(path: Path):
        calls[0] += 1
        return original(path)

    monkeypatch.setattr(task_store, "_load_unlocked", counted)
    return calls


def test_unchanged_file_skips_until_earliest_due(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = isolate_task_store(monkeypatch, tmp_path)
    path.write_text(json.dumps([reminder("first", 200), reminder("second", 500)]), encoding="utf-8")
    loads = count_loads(monkeypatch)

    assert task_store.claim_due_wake(now=100) is None
    assert task_store.claim_due_wake(now=199) is None
    assert loads[0] == 1

    first = task_store.claim_due_wake(now=200)
    assert first is not None
    assert first.task_id == "first"
    assert loads[0] == 2
    assert task_store.claim_due_wake(now=201) is None
    assert loads[0] == 3
    task_store.finish_wake(first, None)
    second = task_store.claim_due_wake(now=500)
    assert second is not None
    assert second.task_id == "second"
    assert loads[0] == 5
    task_store.finish_wake(second, None)
    rows = task_store._load_unlocked(path)
    assert [(row.task_id, row.status) for row in rows] == [("first", "done"), ("second", "done")]


def test_poll_cache_handles_unowned_cancelled_and_clock_rollback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = isolate_task_store(monkeypatch, tmp_path)
    path.write_text(
        json.dumps([
            reminder("due", 100),
            reminder("later", 300),
            reminder("unowned", 50, owner=False),
        ]),
        encoding="utf-8",
    )
    loads = count_loads(monkeypatch)

    due = task_store.claim_due_wake(now=200)
    assert due is not None
    assert due.task_id == "due"
    assert loads[0] == 1
    assert task_store.claim_due_wake(now=50) is None

    cancelled = task_store.cancel_task("later", owner=(1, 2, 3))
    assert cancelled is not None
    assert cancelled.status == "cancelled"
    assert task_store.claim_due_wake(now=60) is None

    task_store.finish_wake(due, None)
    rows = task_store._load_unlocked(path)
    assert [(row.task_id, row.status) for row in rows] == [
        ("due", "done"),
        ("later", "cancelled"),
        ("unowned", "failed"),
    ]


def test_missing_or_changed_store_is_not_cached_as_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = isolate_task_store(monkeypatch, tmp_path)
    loads = count_loads(monkeypatch)

    assert task_store.settle_due_reminders(now=100) == 0
    path.write_text("[]", encoding="utf-8")
    assert task_store.settle_due_reminders(now=100) == 0
    assert loads[0] == 2

    task_store.create_task(
        "reminder",
        {"text": "created"},
        bot_id=1,
        group_id=2,
        user_id=3,
        run_at=200,
        expires_at=300,
    )
    assert task_store.claim_due_wake(now=200) is not None
    assert loads[0] >= 4


def test_due_bad_payload_is_cached_until_it_can_be_failed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = isolate_task_store(monkeypatch, tmp_path)
    invalid = reminder("expired-invalid", 100)
    invalid["payload"] = {"unexpected": "value"}
    invalid["expires_at"] = 110
    path.write_text(json.dumps([invalid]), encoding="utf-8")
    loads = count_loads(monkeypatch)

    assert task_store.settle_due_reminders(now=99) == 0
    assert task_store.settle_due_reminders(now=120) == 1
    assert loads[0] == 2

    row = task_store._load_unlocked(path)[0]
    assert row.status == "failed"
    assert row.error == "task_expired"


def test_corrupt_file_is_retried_instead_of_cached(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = isolate_task_store(monkeypatch, tmp_path)
    path.write_text("{broken", encoding="utf-8")
    loads = count_loads(monkeypatch)

    for _ in range(2):
        with pytest.raises(task_store.TaskStoreError):
            task_store.settle_due_reminders(now=100)
    assert loads[0] == 2
    assert path.read_text(encoding="utf-8") == "{broken"


@pytest.mark.parametrize("atomic_replace", [False, True])
def test_warmed_cache_does_not_hide_file_corruption(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    atomic_replace: bool,
) -> None:
    path = isolate_task_store(monkeypatch, tmp_path)
    path.write_text("[]", encoding="utf-8")
    assert task_store.settle_due_reminders(now=1) == 0

    if atomic_replace:
        replacement = tmp_path / "replacement.json"
        replacement.write_text("{broken", encoding="utf-8")
        replacement.replace(path)
    else:
        path.write_text("{broken", encoding="utf-8")

    with pytest.raises(task_store.TaskStoreError):
        task_store.settle_due_reminders(now=1)


def test_stat_error_fails_closed_and_invalidates_cached_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = isolate_task_store(monkeypatch, tmp_path)
    path.write_text("[]", encoding="utf-8")
    loads = count_loads(monkeypatch)
    assert task_store.settle_due_reminders(now=1) == 0
    assert loads[0] == 1

    original_stat = Path.stat

    def denied_stat(self: Path, *args, **kwargs):
        if self == path:
            raise PermissionError("blocked")
        return original_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", denied_stat)
    with pytest.raises(task_store.TaskStoreError):
        task_store.settle_due_reminders(now=1)
    monkeypatch.setattr(Path, "stat", original_stat)

    assert task_store.settle_due_reminders(now=1) == 0
    assert loads[0] == 2


def test_failed_settlement_write_is_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = isolate_task_store(monkeypatch, tmp_path)
    path.write_text(json.dumps([reminder("retry", 100)]), encoding="utf-8")
    loads = count_loads(monkeypatch)
    assert task_store.settle_due_reminders(now=50) == 0
    assert loads[0] == 1

    original_save = task_store._save_unlocked

    def fail_save(_path: Path, _rows) -> None:
        raise task_store.TaskStoreError("temporary write failure")

    monkeypatch.setattr(task_store, "_save_unlocked", fail_save)
    with pytest.raises(task_store.TaskStoreError):
        task_store.claim_due_wake(now=100)
    assert loads[0] == 2

    monkeypatch.setattr(task_store, "_save_unlocked", original_save)
    claimed = task_store.claim_due_wake(now=100)
    assert claimed is not None
    assert loads[0] == 3
    assert task_store._load_unlocked(path)[0].status == "running"


def test_external_replace_after_settlement_is_found_on_next_poll(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = isolate_task_store(monkeypatch, tmp_path)
    path.write_text(json.dumps([reminder("settled", 100)]), encoding="utf-8")
    loads = count_loads(monkeypatch)

    original_save = task_store._save_unlocked
    replacement = path.with_name("external-tasks.json")
    replaced = [False]

    def save_then_replace(file_path: Path, rows) -> None:
        original_save(file_path, rows)
        if not replaced[0]:
            replaced[0] = True
            external_rows = json.loads(file_path.read_text(encoding="utf-8"))
            external_rows.append(reminder("external", 150))
            replacement.write_text(json.dumps(external_rows), encoding="utf-8")
            replacement.replace(file_path)

    monkeypatch.setattr(task_store, "_save_unlocked", save_then_replace)
    first = task_store.claim_due_wake(now=100)
    assert first is not None
    second = task_store.claim_due_wake(now=200)
    assert second is not None
    assert loads[0] == 2
    task_store.finish_wake(first, None)
    task_store.finish_wake(second, None)
    rows = task_store.list_tasks()
    assert [(row.task_id, row.status) for row in rows] == [("settled", "done"), ("external", "done")]


def test_concurrent_settlement_is_single_and_consistent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    isolate_task_store(monkeypatch, tmp_path).write_text(
        json.dumps([reminder("threaded", 100)]),
        encoding="utf-8",
    )
    barrier = Barrier(8)

    def settle(_index: int):
        barrier.wait(timeout=5)
        return task_store.claim_due_wake(now=100)

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(settle, range(8)))

    winners = [item for item in results if item is not None]
    assert len(winners) == 1
    assert [(row.task_id, row.status) for row in task_store.list_tasks()] == [("threaded", "running")]


def test_cross_process_write_invalidates_poll_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = isolate_task_store(monkeypatch, tmp_path)
    path.write_text("[]", encoding="utf-8")
    loads = count_loads(monkeypatch)
    assert task_store.settle_due_reminders(now=1) == 0
    assert loads[0] == 1

    root = Path(__file__).resolve().parents[3]
    script = """
import sys
from pathlib import Path
from pallas.core.foundation import paths
paths.plugin_data_dir = lambda _name, create=True: Path(sys.argv[1])
from pallas.product.llm.orchestration.task_store import create_task
create_task("reminder", {"text": "from child"}, bot_id=1, group_id=2, user_id=3, run_at=2, expires_at=20)
"""
    subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)],
        cwd=root,
        env=os.environ.copy(),
        check=True,
        capture_output=True,
        text=True,
    )

    assert task_store.claim_due_wake(now=2) is not None
    assert loads[0] == 2


def test_new_process_starts_with_an_empty_poll_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = isolate_task_store(monkeypatch, tmp_path)
    path.write_text(json.dumps([reminder("restart", 100)]), encoding="utf-8")
    loads = count_loads(monkeypatch)
    assert task_store.settle_due_reminders(now=50) == 0
    assert loads[0] == 1

    root = Path(__file__).resolve().parents[3]
    script = """
import sys
from pathlib import Path
from pallas.core.foundation import paths
paths.plugin_data_dir = lambda _name, create=True: Path(sys.argv[1])
from pallas.product.llm.orchestration import task_store
original = task_store._load_unlocked
calls = 0
def counted(path):
    global calls
    calls += 1
    return original(path)
task_store._load_unlocked = counted
settled = task_store.settle_due_reminders(now=50)
print("CACHE_STATE", settled, calls)
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)],
        cwd=root,
        env=os.environ.copy(),
        check=True,
        capture_output=True,
        text=True,
    )

    assert "CACHE_STATE 0 1" in result.stdout


def test_large_history_cache_hit_avoids_full_json_parse(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = isolate_task_store(monkeypatch, tmp_path)
    rows = [
        {
            "task_id": f"old-{index}",
            "name": "completed",
            "status": "done",
            "payload": {"text": "x"},
        }
        for index in range(12_000)
    ]
    path.write_text(json.dumps(rows), encoding="utf-8")
    loads = count_loads(monkeypatch)

    assert task_store.settle_due_reminders(now=100) == 0
    assert task_store.settle_due_reminders(now=100) == 0

    assert loads[0] == 1
    assert path.stat().st_size > 1_000_000

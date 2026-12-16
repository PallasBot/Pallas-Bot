from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from pallas.product.llm.orchestration import task_store
from pallas.product.llm.orchestration.subagent import create_subagent_run, run_subagent_job
from pallas.product.llm.orchestration.task_store import cancel_task, create_task, list_tasks
from pallas.product.llm.tools.contracts import ProactiveDeliveryContract, TaskContract, ToolCapability


def isolate_task_store(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(task_store, "plugin_data_dir", lambda _name, create=True: tmp_path)


_DUE_TASK_SCRIPT = """
import sys
from pathlib import Path
import pallas.core.foundation.paths as paths
paths.plugin_data_dir = lambda _name, create=True: Path(sys.argv[1])
from pallas.product.llm.orchestration.task_store import claim_due_wake, finish_wake
task = claim_due_wake(now=int(sys.argv[2]))
if task is not None:
    finish_wake(task, None)
print("CLAIMED", task.task_id if task is not None else "")
"""


def _run_due_tasks_in_new_process(data_root: Path, now: int) -> str:
    root = Path(__file__).resolve().parents[3]
    result = subprocess.run(
        [sys.executable, "-c", _DUE_TASK_SCRIPT, str(data_root), str(now)],
        cwd=root,
        env={**os.environ, "PYTHONPATH": str(root)},
        check=True,
        capture_output=True,
        text=True,
    )
    return next(line.split(" ", 1)[1] for line in result.stdout.splitlines() if line.startswith("CLAIMED ")).strip()


def _run_due_tasks_in_processes(data_root: Path, now: int, process_count: int) -> list[str]:
    root = Path(__file__).resolve().parents[3]
    env = {**os.environ, "PYTHONPATH": str(root)}
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", _DUE_TASK_SCRIPT, str(data_root), str(now)],
            cwd=root,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(process_count)
    ]
    results = []
    for process in processes:
        stdout, stderr = process.communicate(timeout=20)
        assert process.returncode == 0, stderr
        results.append(
            next(line.split(" ", 1)[1] for line in stdout.splitlines() if line.startswith("CLAIMED ")).strip()
        )
    return results


def test_tool_capability_and_contracts() -> None:
    assert ToolCapability.EXTERNAL_NETWORK.value == "external_network"
    task = TaskContract(task_id="t1", name="remind", group_id=1)
    assert task.status == "pending"
    delivery = ProactiveDeliveryContract(group_id=1, text="hello")
    assert delivery.source == "task"


def test_task_store_create_and_cancel(tmp_path, monkeypatch) -> None:
    isolate_task_store(monkeypatch, tmp_path)
    task = create_task("once", {"text": "hi"}, group_id=733291779)
    assert task.task_id.startswith("task-")
    assert any(item.task_id == task.task_id for item in list_tasks())
    cancelled = cancel_task(task.task_id)
    assert cancelled is not None
    assert cancelled.status == "cancelled"


def test_existing_scheduler_helpers_keep_their_signatures(tmp_path, monkeypatch) -> None:
    isolate_task_store(monkeypatch, tmp_path)
    from pallas.product.llm.orchestration import scheduler

    once = scheduler.register_once("legacy", run_at=100)
    interval = scheduler.register_interval("legacy_interval", interval_sec=60)

    assert once in scheduler.list_due_tasks(now=100)
    assert once in scheduler.poll_due_tasks()
    assert interval not in scheduler.list_due_tasks(now=100)
    assert scheduler.mark_task_done(once.task_id).status == "done"


def test_subagent_run_records_artifact(tmp_path, monkeypatch) -> None:
    from pallas.product.llm import provider_client
    from pallas.product.llm.tools.context import ToolInvokeContext

    async def complete(messages, **kwargs):
        assert messages[-1]["content"] == "search\nsummarize"
        return {"content": "research result"}

    monkeypatch.setattr(provider_client, "complete_chat_message", complete)
    isolate_task_store(monkeypatch, tmp_path)
    task = create_task("research", {"query": "x"}, group_id=1)
    run = create_subagent_run(task.task_id, allowed_tools=["web.search"], budget=2)
    finished = asyncio.run(run_subagent_job(run, steps=["search", "summarize"], context=ToolInvokeContext(1, 1, 2)))
    assert finished.status == "completed"
    assert finished.artifacts[0].content == "research result"
    assert finished.run_id == run.run_id


def test_reminder_is_scoped_and_private_group_is_zero(tmp_path, monkeypatch) -> None:
    isolate_task_store(monkeypatch, tmp_path)
    store = task_store
    task = store.create_reminder(
        bot_id=11,
        group_id=None,
        user_id=22,
        text=" 记得回来看看 ",
        run_at=int(time.time()) + 60,
    )

    assert task.name == "reminder"
    assert task.payload == {"text": "记得回来看看"}
    assert (task.bot_id, task.group_id, task.user_id) == (11, 0, 22)
    assert task.status == "pending"
    assert task.artifacts == []


def test_reminder_accepts_seven_day_boundary_and_trims_text(tmp_path, monkeypatch) -> None:
    isolate_task_store(monkeypatch, tmp_path)
    monkeypatch.setattr(task_store.time, "time", lambda: 1000)

    task = task_store.create_reminder(
        bot_id=11,
        group_id=33,
        user_id=22,
        text="  boundary  ",
        run_at=1000 + 7 * 24 * 60 * 60,
    )

    assert task.payload == {"text": "boundary"}
    assert task.run_at == 1000 + 7 * 24 * 60 * 60


@pytest.mark.parametrize(
    ("text", "run_at"),
    [
        ("  ", lambda now: now + 60),
        ("x" * 201, lambda now: now + 60),
        ("valid", lambda now: now),
        ("valid", lambda now: now + 7 * 24 * 60 * 60 + 1),
    ],
)
def test_reminder_rejects_invalid_parameters(text, run_at, tmp_path, monkeypatch) -> None:
    isolate_task_store(monkeypatch, tmp_path)
    monkeypatch.setattr(task_store.time, "time", lambda: 1000)
    with pytest.raises(ValueError, match="."):
        task_store.create_reminder(
            bot_id=11,
            group_id=33,
            user_id=22,
            text=text,
            run_at=run_at(1000),
        )


def test_reminder_due_result_is_recovered_only_after_execution(tmp_path, monkeypatch) -> None:
    isolate_task_store(monkeypatch, tmp_path)
    now = int(time.time())
    task = create_task(
        "reminder",
        {"text": "回来看一下"},
        bot_id=11,
        group_id=None,
        user_id=22,
        run_at=now - 1,
        expires_at=now + 60,
    )

    before = task_store.get_task(task.task_id, owner=(11, 0, 22))
    assert before is not None
    assert before.status == "pending"
    assert not before.artifacts
    assert task_store.claim_due_wake(now=now - 2) is None
    assert task_store.get_task(task.task_id, owner=(11, 0, 22)).status == "pending"

    claimed = task_store.claim_due_wake(now=now)
    assert claimed is not None
    assert claimed.status == "running"
    task_store.finish_wake(claimed, None)
    finished = task_store.get_task(task.task_id, owner=(11, 0, 22))
    assert finished is not None
    assert finished.status == "done"
    assert [(item.kind, item.content) for item in finished.artifacts] == [("reminder", "回来看一下")]


def test_due_settlement_is_atomic_across_competing_pollers(tmp_path, monkeypatch) -> None:
    isolate_task_store(monkeypatch, tmp_path)
    task = create_task(
        "reminder",
        {"text": "once"},
        bot_id=11,
        group_id=33,
        user_id=22,
        run_at=100,
        expires_at=200,
    )
    with ThreadPoolExecutor(max_workers=8) as pool:
        claimed = list(pool.map(lambda _index: task_store.claim_due_wake(now=101), range(8)))

    winners = [item for item in claimed if item is not None]
    assert len(winners) == 1
    assert task_store.get_task(task.task_id, owner=(11, 33, 22)).status == "running"


def test_due_settlement_is_atomic_across_processes(tmp_path, monkeypatch) -> None:
    isolate_task_store(monkeypatch, tmp_path)
    task = create_task(
        "reminder",
        {"text": "one process wins"},
        bot_id=11,
        group_id=33,
        user_id=22,
        run_at=100,
        expires_at=200,
    )

    winners = [item for item in _run_due_tasks_in_processes(tmp_path, 101, 6) if item]
    assert len(winners) == 1
    finished = task_store.get_task(task.task_id, owner=(11, 33, 22))
    assert finished is not None
    assert finished.status == "done"
    assert len(finished.artifacts) == 1


def test_cancel_and_due_settlement_have_one_atomic_winner(tmp_path, monkeypatch) -> None:
    isolate_task_store(monkeypatch, tmp_path)
    task = create_task(
        "reminder",
        {"text": "cancel me"},
        bot_id=11,
        group_id=33,
        user_id=22,
        run_at=100,
        expires_at=200,
    )
    barrier = threading.Barrier(2)

    def cancel():
        barrier.wait()
        return cancel_task(task.task_id, owner=(11, 33, 22))

    def settle():
        barrier.wait()
        return task_store.claim_due_wake(now=101)

    with ThreadPoolExecutor(max_workers=2) as pool:
        cancelled = pool.submit(cancel)
        settled = pool.submit(settle)
        cancel_result = cancelled.result()
        settle_result = settled.result()

    if settle_result is not None:
        task_store.finish_wake(settle_result, None)
    final = task_store.get_task(task.task_id, owner=(11, 33, 22))
    assert final is not None
    assert final.status in {"cancelled", "done"}
    assert (final.status == "cancelled") == (cancel_result is not None)
    assert (final.status == "done") == (settle_result is not None)
    assert cancel_task(task.task_id, owner=(11, 33, 22)) is None


def test_expired_unowned_and_non_reminder_tasks_are_not_executed(tmp_path, monkeypatch) -> None:
    isolate_task_store(monkeypatch, tmp_path)
    expired = create_task(
        "reminder",
        {"text": "expired"},
        bot_id=11,
        group_id=33,
        user_id=22,
        run_at=100,
        expires_at=100,
    )
    invalid = create_task(
        "reminder",
        {"text": "not trimmed", "extra": True},
        bot_id=11,
        group_id=33,
        user_id=22,
        run_at=100,
        expires_at=200,
    )
    unowned = create_task("reminder", {"text": "legacy"}, run_at=100, expires_at=200)
    other_kind = create_task(
        "research",
        {"query": "must not run"},
        bot_id=11,
        group_id=33,
        user_id=22,
        run_at=100,
        expires_at=200,
    )
    from pallas.product.llm.orchestration import scheduler

    assert scheduler.run_due_tasks(now=101) == 4
    assert task_store.get_task(expired.task_id).status == "failed"
    assert task_store.get_task(expired.task_id).error == "task_expired"
    assert task_store.get_task(invalid.task_id).status == "failed"
    assert task_store.get_task(invalid.task_id).error == "task_invalid"
    assert task_store.get_task(unowned.task_id).status == "failed"
    assert task_store.get_task(unowned.task_id).error == "task_invalid"
    assert task_store.get_task(unowned.task_id, owner=(11, 0, 22)) is None
    assert task_store.get_task(other_kind.task_id).status == "failed"
    assert task_store.get_task(other_kind.task_id).error == "task_unsupported"


@pytest.mark.parametrize(
    ("bot_id", "group_id", "user_id"),
    [
        (0, 33, 22),
        (-1, 33, 22),
        (True, 33, 22),
        (11, -1, 22),
        (11, True, 22),
        (11, 33, 0),
        (11, 33, -1),
        (11, 33, False),
    ],
)
def test_reminder_creation_rejects_pseudo_owner(bot_id, group_id, user_id, tmp_path, monkeypatch) -> None:
    isolate_task_store(monkeypatch, tmp_path)
    with pytest.raises(ValueError, match="positive|non-negative"):
        task_store.create_task(
            "reminder",
            {"text": "not executable"},
            bot_id=bot_id,
            group_id=group_id,
            user_id=user_id,
            run_at=100,
            expires_at=200,
        )
    assert list_tasks() == []


@pytest.mark.parametrize(("field", "value"), [("bot_id", 0), ("bot_id", -1), ("user_id", 0), ("user_id", -1)])
def test_persisted_nonpositive_owner_is_not_scheduled(field, value, tmp_path, monkeypatch) -> None:
    isolate_task_store(monkeypatch, tmp_path)
    valid = create_task(
        "reminder",
        {"text": "valid owner"},
        bot_id=11,
        group_id=33,
        user_id=22,
        run_at=100,
        expires_at=200,
    )
    invalid = valid.model_dump(mode="json")
    invalid.update({"task_id": "task-invalid-owner", field: value})
    task_store._path().write_text(
        json.dumps([valid.model_dump(mode="json"), invalid], ensure_ascii=False),
        encoding="utf-8",
    )
    claimed = task_store.claim_due_wake(now=101)
    assert claimed is not None
    assert claimed.task_id == valid.task_id
    task_store.finish_wake(claimed, None)
    rows = {task.task_id: task for task in list_tasks()}
    assert rows[valid.task_id].status == "done"
    assert rows["task-invalid-owner"].status == "failed"
    assert rows["task-invalid-owner"].error == "task_invalid"


def test_settled_reminder_survives_process_restart_without_reexecution(tmp_path, monkeypatch) -> None:
    isolate_task_store(monkeypatch, tmp_path)
    task = create_task(
        "reminder",
        {"text": "once"},
        bot_id=11,
        group_id=33,
        user_id=22,
        run_at=100,
        expires_at=200,
    )

    assert _run_due_tasks_in_new_process(tmp_path, 101) == task.task_id
    assert task_store.get_task(task.task_id, owner=(11, 33, 22)).status == "done"

    assert _run_due_tasks_in_new_process(tmp_path, 101) == ""
    finished = task_store.get_task(task.task_id, owner=(11, 33, 22))
    assert finished is not None
    assert finished.status == "done"
    assert len(finished.artifacts) == 1


def test_task_tools_scope_status_and_cancel_to_trusted_context(tmp_path, monkeypatch) -> None:
    isolate_task_store(monkeypatch, tmp_path)
    task = task_store.create_reminder(
        bot_id=11,
        group_id=None,
        user_id=22,
        text="owned",
        run_at=int(time.time()) + 60,
    )
    from pallas.product.llm.tools.context import ToolInvokeContext
    from pallas.product.llm.tools.tasks import handle_task_cancel, handle_task_status

    foreign = ToolInvokeContext(bot_id=11, group_id=99, user_id=22)
    owner = ToolInvokeContext(bot_id=11, group_id=None, user_id=22)

    for other_owner in (
        foreign,
        ToolInvokeContext(bot_id=12, group_id=None, user_id=22),
        ToolInvokeContext(bot_id=11, group_id=None, user_id=23),
        ToolInvokeContext(bot_id=11, group_id=True, user_id=22),
        ToolInvokeContext(bot_id=11, group_id="private", user_id=22),
        SimpleNamespace(bot_id=11, user_id=22),
    ):
        assert asyncio.run(handle_task_status({"task_id": task.task_id}, other_owner))["ok"] is False
        assert asyncio.run(handle_task_cancel({"task_id": task.task_id}, other_owner))["ok"] is False
    assert task_store.get_task(task.task_id).status == "pending"
    assert asyncio.run(handle_task_status({"task_id": task.task_id}, owner))["result"]["status"] == "pending"
    assert asyncio.run(handle_task_cancel({"task_id": task.task_id}, owner))["result"]["status"] == "cancelled"


def test_task_handlers_run_storage_calls_off_event_loop(tmp_path, monkeypatch) -> None:
    isolate_task_store(monkeypatch, tmp_path)
    from pallas.product.llm.tools import tasks
    from pallas.product.llm.tools.context import ToolInvokeContext

    worker_thread_ids = []

    def record_thread(function):
        def wrapped(*args, **kwargs):
            worker_thread_ids.append(threading.get_ident())
            return function(*args, **kwargs)

        return wrapped

    monkeypatch.setattr(tasks, "create_reminder", record_thread(tasks.create_reminder))
    monkeypatch.setattr(tasks, "get_task", record_thread(tasks.get_task))
    monkeypatch.setattr(tasks, "cancel_task", record_thread(tasks.cancel_task))
    context = ToolInvokeContext(bot_id=11, group_id=None, user_id=22)
    created = asyncio.run(
        tasks.handle_task_create({"text": "threaded", "run_at": int(time.time()) + 60}, context=context)
    )
    task_id = created["result"]["task_id"]

    assert asyncio.run(tasks.handle_task_status({"task_id": task_id}, context=context))["ok"] is True
    assert asyncio.run(tasks.handle_task_cancel({"task_id": task_id}, context=context))["ok"] is True
    assert len(worker_thread_ids) == 3
    assert all(thread_id != threading.get_ident() for thread_id in worker_thread_ids)


def test_task_status_is_reachable_through_registered_tool(tmp_path, monkeypatch) -> None:
    isolate_task_store(monkeypatch, tmp_path)
    from pallas.product.llm.tools import registry
    from pallas.product.llm.tools.bootstrap import ensure_llm_tools_bootstrapped
    from pallas.product.llm.tools.context import ToolInvokeContext
    from pallas.product.llm.tools.tasks import handle_task_create

    monkeypatch.setattr(registry, "tool_spec_is_eligible", lambda _spec: True)
    ensure_llm_tools_bootstrapped(force=True)
    context = ToolInvokeContext(bot_id=11, group_id=None, user_id=22)
    created = asyncio.run(handle_task_create({"text": "read me", "run_at": int(time.time()) + 60}, context=context))
    assert created["ok"] is True
    task_id = created["result"]["task_id"]
    result = asyncio.run(registry.execute_tool_async("task.status", {"task_id": task_id}, context=context))
    denied_create = asyncio.run(
        registry.execute_tool_async(
            "task.create",
            {"text": "not self-authorized", "run_at": int(time.time()) + 60},
            context=context,
        )
    )

    assert result["ok"] is True
    assert result["result"]["status"] == "pending"
    assert result["result"]["artifacts"] == []
    assert result["result"]["result_preview"] == "pending"
    assert registry._tool_result_preview(result) == "pending"
    assert denied_create["error"] == "approval_required"


def test_corrupt_task_file_is_not_replaced(tmp_path, monkeypatch) -> None:
    isolate_task_store(monkeypatch, tmp_path)
    path = task_store._path()
    path.write_text("{broken", encoding="utf-8")

    with pytest.raises(task_store.TaskStoreError):
        list_tasks()
    with pytest.raises(task_store.TaskStoreError):
        create_task("must-not-overwrite")
    assert path.read_text(encoding="utf-8") == "{broken"


def test_invalid_utf8_task_file_is_not_overwritten(tmp_path, monkeypatch) -> None:
    isolate_task_store(monkeypatch, tmp_path)
    path = task_store._path()
    raw = b"\xff\xfe"
    path.write_bytes(raw)

    with pytest.raises(task_store.TaskStoreError):
        list_tasks()
    assert path.read_bytes() == raw


def test_boolean_owner_in_task_file_is_rejected_without_overwrite(tmp_path, monkeypatch) -> None:
    isolate_task_store(monkeypatch, tmp_path)
    path = task_store._path()
    raw = b'[{"task_id":"task-bool-owner","name":"reminder","bot_id":true,"group_id":0,"user_id":22}]'
    path.write_bytes(raw)

    with pytest.raises(task_store.TaskStoreError):
        task_store.settle_due_reminders(now=int(time.time()) + 1)
    assert path.read_bytes() == raw


def test_task_list_tool_only_returns_owned_open_tasks(tmp_path, monkeypatch) -> None:
    isolate_task_store(monkeypatch, tmp_path)
    from pallas.product.llm.tools.context import ToolInvokeContext
    from pallas.product.llm.tools.tasks import handle_task_list

    now = int(time.time())
    own = task_store.create_reminder(
        bot_id=11,
        group_id=33,
        user_id=22,
        text="自己的提醒",
        run_at=now + 60,
    )
    task_store.create_reminder(
        bot_id=11,
        group_id=33,
        user_id=23,
        text="别人的提醒",
        run_at=now + 60,
    )
    context = ToolInvokeContext(bot_id=11, group_id=33, user_id=22)
    result = asyncio.run(handle_task_list({}, context))
    assert result["ok"] is True
    assert [item["task_id"] for item in result["result"]["tasks"]] == [own.task_id]
    assert (
        asyncio.run(handle_task_list({}, ToolInvokeContext(bot_id=11, group_id=34, user_id=22)))["result"]["tasks"]
        == []
    )

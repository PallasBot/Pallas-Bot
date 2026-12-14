from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path


def isolated_project_root(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    (root / "pallas" / "core" / "platform").mkdir(parents=True)
    (root / "scripts").mkdir()
    (root / "pallas" / "core" / "platform" / "hub_process.py").touch()
    (root / "scripts" / "run_sharded_bot.sh").touch()
    (root / "pyproject.toml").write_text('name = "pallas-bot"\n', encoding="utf-8")
    return root


def subprocess_env(root: Path, *, role: str, shard_enabled: str = "false") -> dict[str, str]:
    repo_root = Path(__file__).resolve().parents[3]
    return {
        **os.environ,
        "DB_BACKEND": "sqlite",
        "LLM_MEMORY_RAG_ENABLED": "true",
        "PALLAS_BOT_ROLE": role,
        "PALLAS_SHARD_ENABLED": shard_enabled,
        "PALLAS_WORK_AUX_CONCURRENCY": "1",
        "PYTHONPATH": os.pathsep.join(filter(None, (str(repo_root), os.environ.get("PYTHONPATH", "")))),
        "PYTHONUNBUFFERED": "1",
    }


def wait_for_file(path: Path, process: subprocess.Popen[str], timeout: float = 20) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file():
            return
        if process.poll() is not None:
            stdout, stderr = process.communicate()
            raise AssertionError(f"process exited before {path.name} appeared:\n{stdout}\n{stderr}")
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {path}")


def test_sqlite_public_init_acl_llm_and_work_processes_use_explicit_backend(tmp_path: Path) -> None:
    root = isolated_project_root(tmp_path)
    control = root / "control"
    control.mkdir()
    ready = control / "work-ready"
    stop = control / "work-stop"
    result = control / "handled.json"

    worker_script = """
import asyncio
import json
import sys
from pathlib import Path

import nonebot

nonebot.init()

from pallas.core.foundation.db import init_db
from pallas.core.foundation.db.sqlite_storage import dispose_sqlite_storage
from pallas.console.cli.work_aux import work_aux_should_run
from pallas.core.platform.work_jobs.service import run_work_service

ready, stop, result = map(Path, sys.argv[1:])

async def handle(payload):
    result.write_text(json.dumps(payload), encoding="utf-8")

async def main():
    assert work_aux_should_run()
    await init_db()
    ready.touch()
    service = asyncio.create_task(run_work_service({"sqlite.e2e": handle}, handler_timeout_sec=10))
    try:
        while not stop.exists():
            if service.done():
                await service
            await asyncio.sleep(0.02)
    finally:
        service.cancel()
        await asyncio.gather(service, return_exceptions=True)
        await dispose_sqlite_storage()

asyncio.run(main())
"""
    bot_script = """
import asyncio
import sys
import time
from pathlib import Path

import nonebot

nonebot.init()

from pallas.core.foundation.db import (
    get_db_backend,
    init_db,
    make_acl_repository,
)
from pallas.core.foundation.db.sqlite_storage import dispose_sqlite_storage
from pallas.core.perm.acl import AclSubject, clear_acl_cache, evaluate_acl
from pallas.core.platform.work_jobs.models import WorkJob
from pallas.core.platform.work_jobs.runtime import build_work_job_store
from pallas.product.llm.memory.store import list_memory_entries, save_memory_entry
from pallas.product.llm.session_backend import resolve_session_backend, session_store_backend_ready

result = Path(sys.argv[1])

async def main():
    assert get_db_backend() == "sqlite"
    from pallas.console.cli.work_aux import work_aux_should_run

    assert work_aux_should_run()
    await init_db()
    try:
        acl_action = "test.sqlite.runtime"
        await make_acl_repository().upsert_rule(
            role="所有",
            subject=None,
            action=acl_action,
            target_scope="全局",
            target="*",
            effect="deny",
            priority=1,
            source="isolated-e2e",
        )
        clear_acl_cache()
        decision = await evaluate_acl(action=acl_action, target="*", subject=AclSubject(user_id=101))
        assert decision.allow is False and decision.source == "rule"

        assert session_store_backend_ready()
        sessions = resolve_session_backend()
        assert await sessions.append_message(101, 202, 303, "user", "sqlite e2e", ttl_sec=0, window=10)
        turns = await sessions.list_user_messages(101, 202, 303, limit=10, ttl_sec=0)
        assert [turn.content for turn in turns] == ["sqlite e2e"]
        assert await save_memory_entry(101, 202, "本群周五固定开黑", source="teach")
        memories = await list_memory_entries(101, 202, query="周五固定")
        assert len(memories) == 1 and memories[0]["content"] == "本群周五固定开黑"

        job_store = build_work_job_store()
        job = WorkJob.create(
            kind="sqlite.e2e",
            payload={"value": "consumed"},
            idempotency_key="sqlite-public-runtime-e2e",
        )
        await job_store.enqueue(job)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and not result.is_file():
            await asyncio.sleep(0.05)
        assert result.is_file()
        stats = await job_store.stats()
        stats_deadline = time.monotonic() + 20
        while time.monotonic() < stats_deadline and (stats["pending"] or stats["leased"]):
            await asyncio.sleep(0.05)
            stats = await job_store.stats()
        assert stats["pending"] == 0 and stats["leased"] == 0
        assert result.read_text(encoding="utf-8") == '{"value": "consumed"}'
    finally:
        await dispose_sqlite_storage()

asyncio.run(main())
print("SQLITE_PUBLIC_RUNTIME_OK")
"""

    worker = subprocess.Popen(
        [sys.executable, "-c", worker_script, str(ready), str(stop), str(result)],
        cwd=root,
        env=subprocess_env(root, role="work"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        wait_for_file(ready, worker)
        bot = subprocess.run(
            [sys.executable, "-c", bot_script, str(result)],
            cwd=root,
            env=subprocess_env(root, role="bot"),
            capture_output=True,
            text=True,
            timeout=30,
        )
    finally:
        stop.touch()
        try:
            worker_stdout, worker_stderr = worker.communicate(timeout=20)
        except subprocess.TimeoutExpired as exc:
            worker.kill()
            worker_stdout, worker_stderr = worker.communicate()
            raise AssertionError("SQLite work service did not stop cleanly") from exc

    assert worker.returncode == 0, f"{worker_stdout}\n{worker_stderr}"
    assert bot.returncode == 0, f"{bot.stdout}\n{bot.stderr}"
    assert "SQLITE_PUBLIC_RUNTIME_OK" in bot.stdout


def test_sqlite_public_init_rejects_sharding_before_creating_database(tmp_path: Path) -> None:
    root = isolated_project_root(tmp_path)
    script = """
import asyncio
import nonebot

nonebot.init()

from pallas.core.foundation.db import init_db

asyncio.run(init_db())
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=root,
        env=subprocess_env(root, role="bot", shard_enabled="true"),
        capture_output=True,
        text=True,
        timeout=20,
    )

    assert result.returncode != 0
    assert "single-host only" in result.stderr
    assert not (root / "data" / "pallas.sqlite3").exists()
    assert not (root / "data").exists()

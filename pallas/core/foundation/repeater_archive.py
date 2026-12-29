"""Opt-in local repeater diagnostics; bounded asynchronous writes, no corpus storage."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import time
from collections import OrderedDict
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Any

from pallas.core.foundation.paths import DATA_ROOT

if TYPE_CHECKING:
    from collections.abc import Generator

RETENTION_HOURS = 24
MAX_RECORDS = 150_000
MAX_BYTES = 256 * 1024 * 1024
MAX_PENDING = 2048
_BATCH = 256
_epoch: int | None = None
_configured: bool | None = None
_config_lock = Lock()


@dataclass(slots=True)
class Entry:
    timeline: dict[str, Any]
    source: str | None
    delivered: tuple[str | None, ...]
    more: bool
    updated_at: float


_pending: OrderedDict[tuple[int, int, int], Entry] = OrderedDict()
_writer: asyncio.Task[None] | None = None


def archive_path() -> Path:
    root = Path(os.environ["PALLAS_DATA_DIR"]) if os.environ.get("PALLAS_DATA_DIR") else DATA_ROOT
    return root / "pb_webui" / "repeater_archive_private" / "diagnostics.sqlite3"


@contextmanager
def _transaction(*, create: bool = False, write: bool = False) -> Generator[sqlite3.Connection | None, None, None]:
    path = archive_path()
    if not path.is_file():
        if not create:
            yield None
            return
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.touch(mode=0o600, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=2)) as db, db:
        if write:
            db.execute("PRAGMA secure_delete=ON")
            db.execute("BEGIN IMMEDIATE")
        if create:
            db.execute("CREATE TABLE IF NOT EXISTS setting (id INTEGER PRIMARY KEY, enabled INTEGER, epoch INTEGER)")
            db.execute("INSERT OR IGNORE INTO setting VALUES (1, 0, 0)")
            db.execute("""CREATE TABLE IF NOT EXISTS entries (
                group_id INTEGER NOT NULL, message_id INTEGER NOT NULL, bot_id INTEGER NOT NULL,
                at REAL NOT NULL, expires_at REAL NOT NULL, updated_at REAL NOT NULL,
                timeline TEXT NOT NULL, source TEXT, delivered TEXT NOT NULL, more INTEGER NOT NULL,
                payload_bytes INTEGER NOT NULL, PRIMARY KEY(group_id, message_id, bot_id)
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS archive_expiry ON entries (expires_at)")
            db.execute("CREATE INDEX IF NOT EXISTS archive_at ON entries (at DESC)")
            db.execute("CREATE INDEX IF NOT EXISTS archive_message ON entries (message_id, at DESC)")
            # 容量汇总只扫描窄索引，避免读取每条记录的诊断正文。
            db.execute("CREATE INDEX IF NOT EXISTS archive_payload_bytes ON entries (payload_bytes)")
        yield db


def _setting(db: sqlite3.Connection) -> tuple[int, int]:
    return db.execute("SELECT enabled, epoch FROM setting WHERE id=1").fetchone()


def _purge(db: sqlite3.Connection, now: float) -> None:
    db.execute("DELETE FROM entries WHERE expires_at<=?", (now,))


def _configure_db(enabled: bool) -> int | None:
    with _transaction(create=enabled or archive_path().is_file(), write=True) as db:
        if db is None:
            return None
        old_enabled, epoch = _setting(db)
        if old_enabled != int(enabled):
            epoch += 1
            db.execute("UPDATE setting SET enabled=?, epoch=? WHERE id=1", (int(enabled), epoch))
        if enabled:
            _purge(db, time.time())
            return epoch
        db.execute("DELETE FROM entries")
        return None


def configure_archive(enabled: bool) -> None:
    """Configuration writes are outside the message hot path; disabling invalidates queued generations."""
    global _epoch, _configured
    with _config_lock:
        _configured = enabled
        if not enabled:
            _epoch = None
            _pending.clear()
        try:
            epoch = _configure_db(enabled)
            if _epoch != epoch:
                _pending.clear()
            _epoch = epoch
        except (OSError, sqlite3.Error):
            _epoch = None
            _pending.clear()
            # A failed diagnostic archive must not interrupt Bot startup or processing.
            from nonebot import logger

            logger.warning("Repeater diagnostic archive setting unavailable")


def archive_epoch() -> int | None:
    return _epoch


def archive_max_records() -> int:
    raw = os.environ.get("PALLAS_REPEATER_ARCHIVE_MAX_RECORDS", "").strip()
    if raw:
        try:
            value = int(raw)
            if value > 0:
                return value
        except ValueError:
            pass
    return MAX_RECORDS


def archive_max_bytes() -> int:
    raw = os.environ.get("PALLAS_REPEATER_ARCHIVE_MAX_BYTES", "").strip()
    if raw:
        try:
            value = int(raw)
            if value > 0:
                return value
        except ValueError:
            pass
    return MAX_BYTES


def _trim(db: sqlite3.Connection) -> None:
    max_records = archive_max_records()
    max_bytes = archive_max_bytes()
    count = db.execute("SELECT COUNT(*) FROM entries").fetchone()[0]
    if count > max_records:
        db.execute(
            "DELETE FROM entries WHERE rowid IN (SELECT rowid FROM entries ORDER BY at LIMIT ?)",
            (count - max_records,),
        )
    while db.execute("SELECT COALESCE(SUM(payload_bytes),0) FROM entries").fetchone()[0] > max_bytes:
        db.execute("DELETE FROM entries WHERE rowid IN (SELECT rowid FROM entries ORDER BY at LIMIT 256)")


def _write_batch(epoch: int, batch: list[Entry]) -> None:
    from pallas.core.foundation.task_body_observation import safe_body
    from pallas.product.llm.secret_guard import collect_secret_values

    secrets = collect_secret_values(read_only=True)
    now = time.time()
    rows = []
    for entry in batch:
        row = entry.timeline
        expiry = float(row["at"]) + RETENTION_HOURS * 3600
        if expiry <= now:
            continue
        source = safe_body(entry.source, secrets=secrets)
        delivered = json.dumps([safe_body(text, secrets=secrets) for text in entry.delivered], ensure_ascii=False)
        # Stages contain reason codes; redact in case a producer ever supplies free text.
        steps = [{**step, "reason": safe_body(step.get("reason"), secrets=secrets) or ""} for step in row["steps"]]
        decisions = {
            key: safe_body(value, secrets=secrets) or "" for key, value in row.get("decision_stages", {}).items()
        }
        timeline = json.dumps({**row, "steps": steps, "decision_stages": decisions}, ensure_ascii=False)
        size = len(timeline.encode()) + len((source or "").encode()) + len(delivered.encode())
        rows.append((
            row["group_id"],
            row["message_id"],
            row["bot_id"],
            row["at"],
            expiry,
            entry.updated_at,
            timeline,
            source,
            delivered,
            int(entry.more),
            size,
        ))
    if not rows:
        return
    with _transaction(write=True) as db:
        if db is None or _setting(db) != (1, epoch):
            return
        _purge(db, now)
        db.executemany(
            """INSERT INTO entries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(group_id,message_id,bot_id) DO UPDATE SET
                 at=excluded.at, expires_at=excluded.expires_at, updated_at=excluded.updated_at,
                 timeline=excluded.timeline, source=excluded.source, delivered=excluded.delivered,
                 more=excluded.more, payload_bytes=excluded.payload_bytes
               WHERE excluded.updated_at >= entries.updated_at""",
            rows,
        )
        _trim(db)


async def _drain() -> None:
    while _pending and _epoch is not None:
        await asyncio.sleep(0.5)
        epoch = _epoch
        if epoch is None:
            return
        batch = [_pending.popitem(last=False)[1] for _ in range(min(_BATCH, len(_pending)))]
        try:
            await asyncio.to_thread(_write_batch, epoch, batch)
        except Exception:  # noqa: BLE001 - diagnostic writes are best-effort, never block processing
            from nonebot import logger

            logger.warning("Repeater diagnostic archive batch dropped")


def enqueue(
    epoch: int | None, timeline: dict[str, Any], source: str | None, delivered: tuple[str | None, ...], more: bool
) -> None:
    global _writer
    if epoch is None or epoch != _epoch:
        return
    key = (timeline["group_id"], timeline["message_id"], timeline["bot_id"])
    _pending[key] = Entry(timeline, source, delivered, more, time.time())
    _pending.move_to_end(key)
    if len(_pending) > MAX_PENDING:
        _pending.popitem(last=False)
    if _writer is None or _writer.done():
        try:
            _writer = asyncio.get_running_loop().create_task(_drain())
        except RuntimeError:
            # Startup/import code does not create observations outside a running loop.
            return


async def flush_archive() -> None:
    if _writer is not None and not _writer.done():
        await _writer


def cleanup_archive() -> None:
    with _config_lock:
        if _configured is False:
            _configure_db(False)
            return
        with _transaction(write=True) as db:
            if db is not None:
                _purge(db, time.time())


def _decode(row: tuple[Any, ...], now: float) -> tuple[dict[str, Any], dict[str, Any]]:
    timeline, source, delivered, more, expiry = row
    remaining_ms = max(0, int((expiry - now) * 1000))
    return json.loads(timeline), {
        "source": source,
        "delivered": json.loads(delivered),
        "more": bool(more),
        "remaining_ms": remaining_ms,
    }


def read_record(group_id: int, message_id: int, bot_id: int) -> tuple[dict[str, Any], dict[str, Any]] | None:
    epoch = _epoch
    if epoch is None:
        return None
    try:
        with _transaction() as db:
            if db is None or _setting(db) != (1, epoch):
                return None
            now = time.time()
            row = db.execute(
                """SELECT timeline,source,delivered,more,expires_at FROM entries
                   WHERE group_id=? AND message_id=? AND bot_id=? AND expires_at>?""",
                (group_id, message_id, bot_id, now),
            ).fetchone()
            return _decode(row, now) if row and _epoch == epoch else None
    except (OSError, sqlite3.Error):
        return None


def group_timelines(group_id: int) -> list[dict[str, Any]]:
    """只读取判定轨迹，不取消息和回复正文。"""
    epoch = _epoch
    if epoch is None:
        return []
    with _transaction() as db:
        if db is None or _setting(db) != (1, epoch):
            return []
        rows = db.execute(
            "SELECT timeline FROM entries WHERE group_id=? AND expires_at>? ORDER BY at DESC LIMIT 5000",
            (group_id, time.time()),
        ).fetchall()
    return [json.loads(row[0]) for row in rows] if epoch == _epoch else []


def search_records(
    *,
    keyword: str = "",
    message_id: int | None = None,
    bot_id: int | None = None,
    group_id: int | None = None,
    offset: int = 0,
    limit: int = 50,
) -> dict[str, Any]:
    from pallas.core.foundation.task_body_observation import body_preview_text

    empty = {
        "archive_enabled": False,
        "recent": [],
        "has_more": False,
        "max_records": archive_max_records(),
        "max_bytes": archive_max_bytes(),
    }
    epoch = _epoch
    if epoch is None:
        return empty
    try:
        with _transaction() as db:
            if db is None or _setting(db) != (1, epoch):
                return empty
            now = time.time()
            conditions = ["expires_at>?"]
            args: list[Any] = [now]
            for column, value in (("message_id", message_id), ("bot_id", bot_id), ("group_id", group_id)):
                if value is not None:
                    conditions.append(f"{column}=?")
                    args.append(value)
            if keyword:
                # Literal substring (including % and _), ASCII case insensitive, works for Chinese.
                conditions.append("instr(lower(source),lower(?))>0")
                args.append(keyword)
            rows = db.execute(
                "SELECT timeline,source,delivered,more,expires_at FROM entries WHERE "
                + " AND ".join(conditions)
                + " ORDER BY at DESC, bot_id, group_id, message_id LIMIT ? OFFSET ?",
                (*args, limit + 1, offset),
            ).fetchall()
            recent = []
            for row in rows[:limit]:
                timeline, body = _decode(row, now)
                text = body["source"]
                snippet = ""
                if text:
                    match = text.lower().find(keyword.lower()) if keyword else 0
                    start = max(0, match - 30)
                    snippet = ("…" if start else "") + text[start : start + 120]
                    if len(text) > start + 120:
                        snippet += "…"
                reply = None
                if timeline["outcome"] == "sent":
                    reply = body_preview_text("\n".join(value for value in body["delivered"] if value))
                if snippet or reply:
                    timeline["trigger_preview"] = {"text": snippet, "remaining_ms": body["remaining_ms"]}
                    if reply:
                        timeline["trigger_preview"]["reply_text"] = reply
                recent.append(timeline)
            if _epoch != epoch:
                return empty
            return {**empty, "archive_enabled": True, "recent": recent, "has_more": len(rows) > limit}
    except (OSError, sqlite3.Error):
        return empty

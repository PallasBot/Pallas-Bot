"""Opt-in, bounded task diagnostics separate from telemetry and task ledgers."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from pallas.core.foundation.paths import DATA_ROOT

if TYPE_CHECKING:
    from collections.abc import Generator

RETENTION_HOURS = 48
FAILED_DRAW_HOURS = 168
MAX_RECORDS = 20_000
MEDIA_RESERVE = 2_000
MAX_PREVIEW_BYTES = 128 * 1024 * 1024
MAX_SCOPE_RECORDS = 20_000
_TURN_ID = re.compile(r"[0-9a-f]{32}")
TEXT_LIMIT = 4_096
PREVIEW_LIMIT = 120
MAX_PREVIEW_IDS = 200
_KINDS = frozenset({"media", "turn"})
_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
# Don't retain serialized media segments or embedded media payloads.
_MEDIA_PAYLOAD = re.compile(r"\[CQ:[^\]]*\]|data:[^\s;,]+;base64,[A-Za-z0-9+/=]+|base64://\S+", re.IGNORECASE)


def task_body_path() -> Path:
    root = Path(os.environ["PALLAS_DATA_DIR"]) if os.environ.get("PALLAS_DATA_DIR") else DATA_ROOT
    return root / "pb_webui" / "task_body_private" / "body.sqlite3"


def marker_path(path: Path) -> Path:
    return path.with_suffix(".enabled")


def task_body_enabled() -> bool:
    # Cheap precheck for high-frequency callers; each write rechecks under the DB lock.
    try:
        return marker_path(task_body_path()).is_file()
    except OSError:
        return False


@contextmanager
def transaction(*, create: bool = False, timeout: float = 2) -> Generator[sqlite3.Connection | None, None, None]:
    path = task_body_path()
    if not path.is_file():
        if not create:
            yield None
            return
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.touch(mode=0o600, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=timeout)) as connection:
        connection.execute("PRAGMA secure_delete=ON")
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("CREATE TABLE IF NOT EXISTS setting (id INTEGER PRIMARY KEY, enabled INTEGER NOT NULL)")
            connection.execute("INSERT OR IGNORE INTO setting VALUES (1, 0)")
            connection.execute("""CREATE TABLE IF NOT EXISTS bodies (
                kind TEXT NOT NULL, task_id TEXT NOT NULL, expires_at REAL NOT NULL,
                input_text TEXT, output_text TEXT, PRIMARY KEY (kind, task_id))""")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS draw_previews (task_id TEXT PRIMARY KEY, thumbnails TEXT NOT NULL)"
            )
            connection.execute("""CREATE TRIGGER IF NOT EXISTS clear_draw_previews AFTER DELETE ON bodies
                WHEN old.kind='media' BEGIN DELETE FROM draw_previews WHERE task_id=old.task_id; END""")
            connection.execute("""CREATE TABLE IF NOT EXISTS failed_draws (
                task_id TEXT PRIMARY KEY, preview_expiry REAL NOT NULL)""")
            connection.execute("""CREATE TRIGGER IF NOT EXISTS clear_failed_draw AFTER DELETE ON bodies
                WHEN old.kind='media' BEGIN DELETE FROM failed_draws WHERE task_id=old.task_id; END""")
            connection.execute("CREATE INDEX IF NOT EXISTS body_expiry ON bodies (expires_at)")
            connection.execute("""CREATE TABLE IF NOT EXISTS turn_scopes (
                turn_id TEXT PRIMARY KEY, expires_at REAL NOT NULL,
                bot_id INTEGER NOT NULL, group_id INTEGER, user_id INTEGER NOT NULL)""")
            connection.execute("CREATE INDEX IF NOT EXISTS turn_scope_expiry ON turn_scopes (expires_at)")
            yield connection


def enabled_in_transaction(connection: sqlite3.Connection) -> bool:
    return connection.execute("SELECT enabled FROM setting WHERE id=1").fetchone()[0] == 1


def purge_expired(connection: sqlite3.Connection, now: float) -> None:
    connection.execute("DELETE FROM bodies WHERE expires_at <= ?", (now,))
    connection.execute("DELETE FROM turn_scopes WHERE expires_at <= ?", (now,))


def get_task_body_setting() -> bool:
    with transaction() as connection:
        return connection is not None and enabled_in_transaction(connection)


def set_task_body_enabled(enabled: bool) -> bool:
    path = task_body_path()
    with transaction(create=enabled) as connection:
        if connection is not None:
            connection.execute("UPDATE setting SET enabled=? WHERE id=1", (int(enabled),))
            if enabled:
                purge_expired(connection, time.time())
                marker_path(path).touch(mode=0o600, exist_ok=True)
            else:
                connection.execute("DELETE FROM bodies")
                marker_path(path).unlink(missing_ok=True)
        else:
            marker_path(path).unlink(missing_ok=True)
    return enabled


def safe_body(text: str | None, *, secrets: list[str] | None = None) -> str | None:
    if not isinstance(text, str) or not text.strip():
        return None
    from pallas.product.llm.secret_guard import redact_secrets

    clean = redact_secrets(_MEDIA_PAYLOAD.sub("[媒体]", text), secrets=secrets)[0].strip()
    return clean if len(clean) <= TEXT_LIMIT else clean[: TEXT_LIMIT - 1] + "…"


def record_task_body(
    kind: str,
    task_id: str,
    *,
    input_text: str | None = None,
    output_text: str | None = None,
    append_output: bool = False,
) -> None:
    if kind not in _KINDS or not _ID.fullmatch(task_id) or not task_body_enabled():
        return
    try:
        source, output = safe_body(input_text), safe_body(output_text)
        if source is None and output is None:
            return
        now = time.time()
        with transaction(timeout=0.5 if kind == "media" else 0.05) as connection:
            if connection is None or not enabled_in_transaction(connection):
                return
            purge_expired(connection, now)
            row = connection.execute(
                "SELECT input_text, output_text, expires_at FROM bodies WHERE kind=? AND task_id=?", (kind, task_id)
            ).fetchone()
            if row is not None:
                previous_input, previous_output, expiry = row
                source = previous_input if previous_input is not None else source
                if output is None:
                    output = previous_output
                elif append_output and previous_output:
                    output = previous_output + "\n" + output
                    if len(output) > TEXT_LIMIT:
                        output = output[: TEXT_LIMIT - 1] + "…"
            else:
                # A reply alone must not recreate expired/cleared history or an older task.
                if source is None:
                    return
                expiry = now + RETENTION_HOURS * 3600
            connection.execute(
                "INSERT INTO bodies VALUES (?, ?, ?, ?, ?) ON CONFLICT(kind,task_id) DO UPDATE SET "
                "input_text=excluded.input_text,output_text=excluded.output_text",
                (kind, task_id, expiry, source, output),
            )
            if connection.execute("SELECT COUNT(*) FROM bodies").fetchone()[0] > MAX_RECORDS:
                # Keep recent media requests even when ordinary turns fill the shared store.
                count = connection.execute("SELECT COUNT(*) FROM bodies WHERE kind='media'").fetchone()[0]
                protect_media = count <= min(MEDIA_RESERVE, MAX_RECORDS)
                connection.execute(
                    "DELETE FROM bodies WHERE rowid = (SELECT rowid FROM bodies "
                    "WHERE kind='turn' OR ?=0 ORDER BY expires_at, rowid LIMIT 1)",
                    (int(protect_media),),
                )
    except Exception:  # noqa: BLE001 - observations must not break message or media execution
        return


def read_task_body(kind: str, task_id: str) -> dict[str, str | float] | None:
    if kind not in _KINDS or not _ID.fullmatch(task_id) or not task_body_enabled():
        return None
    try:
        with transaction() as connection:
            if connection is None or not enabled_in_transaction(connection):
                return None
            purge_expired(connection, time.time())
            row = connection.execute(
                "SELECT input_text, output_text, expires_at FROM bodies WHERE kind=? AND task_id=?", (kind, task_id)
            ).fetchone()
            if row is None:
                return None
            return {
                key: value
                for key, value in zip(("input_text", "output_text", "expires_at"), row, strict=True)
                if value is not None
            }
    except (OSError, sqlite3.Error):
        return None


def body_preview_text(text: str | None) -> str | None:
    if not text:
        return None
    return text if len(text) <= PREVIEW_LIMIT else text[: PREVIEW_LIMIT - 1] + "…"


def read_task_body_previews(
    kind: str, task_ids: list[str], *, reply_ids: set[str] | None = None
) -> dict[str, dict[str, str | float]]:
    """Load visible page previews in one opted-in, expiry-checked transaction."""
    ids = list(dict.fromkeys(task_id for task_id in task_ids if _ID.fullmatch(task_id)))[:MAX_PREVIEW_IDS]
    if kind not in _KINDS or not ids or not task_body_enabled():
        return {}
    try:
        with transaction() as connection:
            if connection is None or not enabled_in_transaction(connection):
                return {}
            now = time.time()
            purge_expired(connection, now)
            placeholders = ",".join("?" for _ in ids)
            rows = connection.execute(
                f"SELECT task_id, substr(input_text, 1, ?), substr(output_text, 1, ?), expires_at FROM bodies "
                f"WHERE kind=? AND task_id IN ({placeholders}) AND expires_at>?",
                (PREVIEW_LIMIT + 1, PREVIEW_LIMIT + 1, kind, *ids, now),
            )
            previews = {}
            for task_id, source, output, expiry in rows:
                text = body_preview_text(source) or ""
                reply = body_preview_text(output) if reply_ids and task_id in reply_ids else None
                if text or reply:
                    previews[task_id] = {"text": text, "expires_at": expiry}
                    if reply:
                        previews[task_id]["reply_text"] = reply
            return previews
    except (OSError, sqlite3.Error):
        return {}


def positive_scope_id(value: object) -> int | None:
    """Valid actual account IDs only; preserve exact integer representation in the console."""
    return value if type(value) is int and 0 < value < 2**53 else None


def record_turn_scope(turn_id: str, scope: object) -> None:
    """Capture scope at new ingress only, independent from the message-body switch."""
    if not _TURN_ID.fullmatch(turn_id) or not isinstance(scope, dict):
        return
    bot_id, group_id, user_id = (positive_scope_id(scope.get(key)) for key in ("bot", "group", "user"))
    if bot_id is None or user_id is None or (scope.get("group") is not None and group_id is None):
        return
    try:
        now = time.time()
        with transaction(create=True, timeout=0.05) as connection:
            if connection is None:
                return
            purge_expired(connection, now)
            connection.execute(
                "INSERT OR IGNORE INTO turn_scopes VALUES (?, ?, ?, ?, ?)",
                (turn_id, now + RETENTION_HOURS * 3600, bot_id, group_id, user_id),
            )
            count = connection.execute("SELECT COUNT(*) FROM turn_scopes").fetchone()[0]
            if count > MAX_SCOPE_RECORDS:
                connection.execute(
                    "DELETE FROM turn_scopes WHERE turn_id IN "
                    "(SELECT turn_id FROM turn_scopes ORDER BY expires_at LIMIT ?)",
                    (count - MAX_SCOPE_RECORDS,),
                )
    except (OSError, sqlite3.Error):
        return


def read_turn_scopes(turn_ids: list[str]) -> dict[str, dict[str, int | None]]:
    """Read the requested page only; caller must validate against the telemetry scope hashes."""
    ids = list(dict.fromkeys(task_id for task_id in turn_ids if _TURN_ID.fullmatch(task_id)))[:MAX_PREVIEW_IDS]
    if not ids:
        return {}
    try:
        with transaction() as connection:
            if connection is None:
                return {}
            now = time.time()
            purge_expired(connection, now)
            placeholders = ",".join("?" for _ in ids)
            rows = connection.execute(
                f"SELECT turn_id,bot_id,group_id,user_id FROM turn_scopes WHERE turn_id IN ({placeholders})",
                ids,
            )
            return {
                turn_id: {"bot_id": bot_id, "group_id": group_id, "user_id": user_id}
                for turn_id, bot_id, group_id, user_id in rows
            }
    except (OSError, sqlite3.Error):
        return {}


def retain_failed_draw(task_id: str) -> None:
    """Extend only an existing, unexpired body once, retaining the original thumbnail deadline."""
    if not task_body_enabled():
        return
    with transaction(timeout=0.5) as connection:
        if connection is None or not enabled_in_transaction(connection):
            return
        inserted = connection.execute(
            "INSERT OR IGNORE INTO failed_draws SELECT task_id, expires_at FROM bodies "
            "WHERE kind='media' AND task_id=? AND expires_at>?",
            (task_id, time.time()),
        )
        if inserted.rowcount:
            connection.execute(
                "UPDATE bodies SET expires_at=expires_at+? WHERE kind='media' AND task_id=?",
                ((FAILED_DRAW_HOURS - RETENTION_HOURS) * 3600, task_id),
            )


def cleanup_task_bodies() -> None:
    """Called at startup and periodically, including periods without new tasks."""
    with transaction() as connection:
        if connection is not None:
            purge_expired(connection, time.time())
            connection.execute(
                "DELETE FROM draw_previews WHERE task_id IN (SELECT task_id FROM failed_draws WHERE preview_expiry<=?)",
                (time.time(),),
            )
            trim_draw_previews(connection)
            if not enabled_in_transaction(connection):
                connection.execute("DELETE FROM bodies")
                marker_path(task_body_path()).unlink(missing_ok=True)


def save_draw_previews(task_id: str, previews: list[dict[str, str]]) -> None:
    payload = json.dumps(previews).encode()
    if len(payload) > MAX_PREVIEW_BYTES:
        return
    with transaction(timeout=0.5) as connection:
        if connection is None or not enabled_in_transaction(connection):
            return
        connection.execute(
            "INSERT OR IGNORE INTO draw_previews SELECT task_id, ? FROM bodies "
            "WHERE kind='media' AND task_id=? AND expires_at>?",
            (payload, task_id, time.time()),
        )
        trim_draw_previews(connection)


def trim_draw_previews(connection: sqlite3.Connection) -> None:
    # New payloads are BLOBs so SQLite can count bytes without decoding every thumbnail.
    connection.execute(
        """
            DELETE FROM draw_previews WHERE rowid IN (
                SELECT id FROM (
                    SELECT rowid AS id, SUM(length(thumbnails)) OVER (ORDER BY rowid DESC) AS used
                    FROM draw_previews
                ) WHERE used > ?
            )
        """,
        (MAX_PREVIEW_BYTES,),
    )


def read_draw_previews(task_id: str) -> list[dict[str, str]]:
    with transaction() as connection:
        if connection is None or not enabled_in_transaction(connection):
            return []
        row = connection.execute(
            "SELECT thumbnails FROM draw_previews JOIN bodies USING(task_id) LEFT JOIN failed_draws USING(task_id) "
            "WHERE kind='media' AND task_id=? AND COALESCE(preview_expiry, expires_at)>?",
            (task_id, time.time()),
        ).fetchone()
        return json.loads(row[0]) if row else []

"""已发出 LLM 回复的注入快照记录，供负反馈治理与引语风格效果回查。"""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections import deque
from pathlib import Path
from threading import RLock
from typing import Any

from nonebot import logger
from pydantic import BaseModel, ConfigDict, Field

from pallas.core.foundation.logging import log_rate_limited
from pallas.core.foundation.paths import plugin_data_dir
from pallas.product.llm.injection_feedback import InjectionSnapshot, NegativeOutcomeApplyResult

_MAX_REPLY_LEN = 120
_RECENT_INDEX_SIZE = 4096

_index_lock = RLock()
_index_path = ""
_index_revision: tuple[int, int] | None = None
_index: dict[tuple[int, int, int], LlmReplySnapshot] = {}


class LlmReplySnapshot(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")

    entry_id: str
    created_at: int
    bot_id: int
    group_id: int
    user_id: int
    request_id: str
    reply_text: str
    bot_message_id: int = 0
    semantic_source_example_id: str = ""
    semantic_scene: str = ""
    injection_snapshot: InjectionSnapshot = Field(default_factory=InjectionSnapshot)


def snapshot_base_dir(*, create: bool = True) -> Path:
    env_dir = str(os.environ.get("PALLAS_DATA_DIR") or "").strip()
    if env_dir:
        root = Path(env_dir)
        if create:
            root.mkdir(parents=True, exist_ok=True)
        path = root / "llm_reply_snapshot"
        if create:
            path.mkdir(parents=True, exist_ok=True)
        return path
    path = plugin_data_dir("pb_webui", create=create) / "llm_reply_snapshot"
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


def snapshots_path() -> Path:
    return snapshot_base_dir() / "snapshots.jsonl"


def clear_reply_snapshot_cache() -> None:
    global _index, _index_path, _index_revision
    with _index_lock:
        _index = {}
        _index_path = ""
        _index_revision = None


def _path_key(path: Path) -> str:
    try:
        return str(path.resolve())
    except OSError:
        return str(path)


def _file_revision(path: Path) -> tuple[int, int]:
    try:
        stat = path.stat()
    except OSError:
        return (0, 0)
    return (int(stat.st_mtime_ns), int(stat.st_size))


def build_reply_snapshot(**kwargs: Any) -> LlmReplySnapshot:
    return LlmReplySnapshot(
        entry_id=str(kwargs.get("entry_id") or kwargs["request_id"]).strip(),
        created_at=int(kwargs.get("created_at") or time.time()),
        bot_id=int(kwargs["bot_id"]),
        group_id=int(kwargs["group_id"]),
        user_id=int(kwargs.get("user_id") or 0),
        request_id=str(kwargs["request_id"]).strip(),
        reply_text=str(kwargs.get("reply_text") or "").strip()[:_MAX_REPLY_LEN].rstrip(),
        bot_message_id=int(kwargs.get("bot_message_id") or 0),
        semantic_source_example_id=str(kwargs.get("semantic_source_example_id") or "").strip(),
        semantic_scene=str(kwargs.get("semantic_scene") or "").strip(),
        injection_snapshot=InjectionSnapshot.model_validate(kwargs.get("injection_snapshot") or {}),
    )


def append_reply_snapshot(entry: LlmReplySnapshot) -> None:
    from pallas.core.foundation.fs_lock import interprocess_file_lock

    path = snapshots_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(entry.model_dump(mode="json"), ensure_ascii=False) + "\n"
    with interprocess_file_lock(path.with_suffix(path.suffix + ".lock")):
        before_revision = _file_revision(path)
        needs_leading_newline = False
        if path.exists() and path.stat().st_size > 0:
            with path.open("rb") as existing:
                existing.seek(-1, os.SEEK_END)
                needs_leading_newline = existing.read(1) != b"\n"
        with path.open("a", encoding="utf-8") as handle:
            if needs_leading_newline:
                handle.write("\n")
            handle.write(line)
    _note_snapshot_append(
        path,
        entry,
        before_revision=before_revision,
        after_revision=_file_revision(path),
    )


def _note_snapshot_append(
    path: Path,
    entry: LlmReplySnapshot,
    *,
    before_revision: tuple[int, int],
    after_revision: tuple[int, int],
) -> None:
    global _index, _index_path, _index_revision
    path_key = _path_key(path)
    with _index_lock:
        if _index_path == path_key and _index_revision == before_revision:
            if entry.bot_message_id > 0:
                _index[(entry.bot_id, entry.group_id, entry.bot_message_id)] = entry
            _index_revision = after_revision
            return
        _index = {}
        _index_path = ""
        _index_revision = None


def iter_reply_snapshots(path: Path):
    # 历史脏写或非 UTF-8 污染时跳过坏行，避免整条链路中断
    with path.open(encoding="utf-8", errors="replace") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line:
                continue
            try:
                yield LlmReplySnapshot.model_validate(json.loads(line))
            except (TypeError, ValueError):
                continue


def find_reply_snapshot_by_bot_message_id(
    *,
    bot_id: int,
    group_id: int,
    bot_message_id: int,
) -> LlmReplySnapshot | None:
    global _index, _index_path, _index_revision
    path = snapshot_base_dir(create=False) / "snapshots.jsonl"
    path_key = _path_key(path)
    revision = _file_revision(path)
    with _index_lock:
        if _index_path != path_key or _index_revision != revision:
            try:
                rows = deque(iter_reply_snapshots(path), maxlen=_RECENT_INDEX_SIZE) if path.exists() else ()
            except OSError:
                log_rate_limited(
                    logger,
                    "warning",
                    "llm.reply_snapshot.lookup_read_failed",
                    "LLM reply snapshot lookup read failed for bot [{}] in group [{}]",
                    bot_id,
                    group_id,
                )
                return None
            _index = {
                (item.bot_id, item.group_id, item.bot_message_id): item for item in rows if item.bot_message_id > 0
            }
            _index_path = path_key
            _index_revision = revision
        cached = _index.get((int(bot_id), int(group_id), int(bot_message_id)))
    if cached is not None:
        return cached
    return find_reply_snapshot_fallback(
        path,
        bot_id=int(bot_id),
        group_id=int(group_id),
        bot_message_id=int(bot_message_id),
    )


def find_reply_snapshot_fallback(
    path: Path,
    *,
    bot_id: int,
    group_id: int,
    bot_message_id: int,
) -> LlmReplySnapshot | None:
    if not path.exists():
        return None
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            for raw_line in handle:
                try:
                    payload = json.loads(raw_line)
                except (TypeError, ValueError):
                    continue
                if not isinstance(payload, dict):
                    continue
                try:
                    if (
                        int(payload.get("bot_id") or 0) != bot_id
                        or int(payload.get("group_id") or 0) != group_id
                        or int(payload.get("bot_message_id") or 0) != bot_message_id
                    ):
                        continue
                    return LlmReplySnapshot.model_validate(payload)
                except (TypeError, ValueError):
                    continue
    except OSError:
        log_rate_limited(
            logger,
            "warning",
            "llm.reply_snapshot.lookup_read_failed",
            "LLM reply snapshot lookup read failed for bot [{}] in group [{}]",
            bot_id,
            group_id,
        )
    return None


async def apply_llm_negative_feedback_for_bot_message(
    *,
    bot_id: str,
    group_id: str,
    bot_message_id: str,
    actor_id: str,
    reason: str,
) -> NegativeOutcomeApplyResult | None:
    """Apply the single group-scoped negative outcome for a delivered LLM reply."""
    try:
        entry = await asyncio.to_thread(
            find_reply_snapshot_by_bot_message_id,
            bot_id=int(bot_id),
            group_id=int(group_id),
            bot_message_id=int(bot_message_id),
        )
        if entry is None:
            return None
        from pallas.product.llm.injection_feedback import apply_negative_outcome

        result = await asyncio.to_thread(
            apply_negative_outcome,
            outcome_id=f"{entry.entry_id}:not-allowed",
            bot_id=entry.bot_id,
            group_id=entry.group_id,
            reply_text=entry.reply_text,
            injection_snapshot=entry.injection_snapshot,
            actor_id=str(actor_id),
            reason=str(reason),
        )
    except Exception:
        log_rate_limited(
            logger,
            "warning",
            "llm.reply_snapshot.negative_apply_failed",
            "LLM negative feedback apply failed for bot [{}] in group [{}]",
            bot_id,
            group_id,
        )
        return None
    await apply_negative_feedback_source_decisions(entry, result)
    return result


async def apply_negative_feedback_source_decisions(
    entry: LlmReplySnapshot,
    result: NegativeOutcomeApplyResult,
) -> None:
    """Apply source-owned mutations after a newly persisted governance outcome."""
    from pallas.product.llm.injection_feedback import (
        begin_negative_outcome_effect,
        claim_negative_outcome_effect,
        mark_negative_outcome_effect_completed,
        release_negative_outcome_effect_claim,
    )

    aliases = [
        decision.source_id
        for decision in result.decisions
        if decision.kind == "self_alias" and decision.remove_alias and decision.source_id
    ]
    if aliases:
        claimed = await asyncio.to_thread(
            claim_negative_outcome_effect,
            outcome_id=result.outcome_id,
            bot_id=result.bot_id,
            group_id=result.group_id,
            kind="self_alias",
        )
        if claimed:
            begun = await asyncio.to_thread(
                begin_negative_outcome_effect,
                outcome_id=result.outcome_id,
                bot_id=result.bot_id,
                group_id=result.group_id,
                kind="self_alias",
                lease_id=claimed,
            )
            if begun:
                try:
                    from pallas.product.persona.self_identity import remove_learned_self_aliases

                    await remove_learned_self_aliases(entry.bot_id, aliases)
                except Exception:
                    await asyncio.to_thread(
                        release_negative_outcome_effect_claim,
                        outcome_id=result.outcome_id,
                        bot_id=result.bot_id,
                        group_id=result.group_id,
                        kind="self_alias",
                        lease_id=claimed,
                    )
                    log_rate_limited(
                        logger,
                        "warning",
                        "llm.reply_snapshot.alias_apply_failed",
                        "LLM negative feedback alias update failed for bot [{}] in group [{}]",
                        entry.bot_id,
                        entry.group_id,
                    )
                else:
                    await asyncio.to_thread(
                        mark_negative_outcome_effect_completed,
                        outcome_id=result.outcome_id,
                        bot_id=result.bot_id,
                        group_id=result.group_id,
                        kind="self_alias",
                        lease_id=claimed,
                    )


def record_quoted_semantic_style_feedback(
    *,
    bot_id: int,
    group_id: int,
    replied_bot_message_id: int,
    following_created_at: int,
    following_user_id: int,
    following_text: str,
) -> object | None:
    entry = find_reply_snapshot_by_bot_message_id(
        bot_id=bot_id,
        group_id=group_id,
        bot_message_id=replied_bot_message_id,
    )
    if entry is None or not entry.semantic_source_example_id or not entry.semantic_scene:
        return None
    from pallas.product.llm.repeater_semantic_style import (
        find_semantic_style_example,
        record_bot_style_outcome,
    )

    example = find_semantic_style_example(
        example_id=entry.semantic_source_example_id,
        bot_id=entry.bot_id,
        group_id=entry.group_id,
        scene=entry.semantic_scene,
    )
    if example is None:
        return None
    return record_bot_style_outcome(
        example,
        bot_reply_created_at=entry.created_at,
        following_created_at=following_created_at,
        following_is_bot=int(following_user_id) == int(bot_id),
        following_text=following_text,
    )


def compact_reply_snapshots(*, retention_days: int = 7) -> dict[str, int]:
    from pallas.core.foundation.fs_lock import atomic_write_text, interprocess_file_lock

    path = snapshot_base_dir(create=False) / "snapshots.jsonl"
    if not path.exists():
        return {"removed": 0, "retained": 0, "total": 0}
    cutoff = int(time.time()) - max(1, int(retention_days)) * 86400
    with interprocess_file_lock(path.with_suffix(path.suffix + ".lock")):
        rows = list(iter_reply_snapshots(path))
        kept = [item for item in rows if int(item.created_at) >= cutoff]
        removed = len(rows) - len(kept)
        if removed:
            body = "".join(json.dumps(item.model_dump(mode="json"), ensure_ascii=False) + "\n" for item in kept)
            atomic_write_text(path, body)
    if removed:
        clear_reply_snapshot_cache()
    return {"removed": removed, "retained": len(kept), "total": len(rows)}

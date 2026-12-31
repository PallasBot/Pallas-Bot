"""Persistence helpers for llm_chat behavior patterns and run records."""

from __future__ import annotations

import json
from collections import Counter, deque
from pathlib import Path
from typing import Any, BinaryIO

from pallas.core.foundation.paths import plugin_data_dir

from .behavior import (
    BehaviorOutcome,
    BehaviorPattern,
    BehaviorRun,
    default_behavior_pattern_seeds,
    map_behavior_outcome_score,
)


def _base_dir() -> Path:
    env_dir = str(__import__("os").environ.get("PALLAS_DATA_DIR") or "").strip()
    if env_dir:
        root = Path(env_dir)
        root.mkdir(parents=True, exist_ok=True)
        path = root / "llm_behavior"
        path.mkdir(parents=True, exist_ok=True)
        return path
    path = plugin_data_dir("pb_webui", create=True) / "llm_behavior"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _patterns_path() -> Path:
    return _base_dir() / "patterns.json"


def _runs_path() -> Path:
    return _base_dir() / "runs.jsonl"


def save_behavior_patterns(patterns: list[BehaviorPattern]) -> None:
    from pallas.core.foundation.fs_lock import atomic_write_text, interprocess_file_lock

    path = _patterns_path()
    body = json.dumps([item.model_dump(mode="json") for item in patterns], ensure_ascii=False, indent=2)
    with interprocess_file_lock(path.with_suffix(path.suffix + ".lock")):
        atomic_write_text(path, body)


def ensure_default_behavior_patterns() -> list[BehaviorPattern]:
    """patterns.json 不存在时写入全局默认种子；已有文件（含空列表）不覆盖。"""
    path = _patterns_path()
    if path.exists():
        return list_behavior_patterns()
    seeds = default_behavior_pattern_seeds()
    save_behavior_patterns(seeds)
    return seeds


def list_behavior_patterns() -> list[BehaviorPattern]:
    path = _patterns_path()
    if not path.exists():
        return []
    payload = json.loads(path.read_text(encoding="utf-8") or "[]")
    return [BehaviorPattern.model_validate(item) for item in payload if isinstance(item, dict)]


def upsert_behavior_pattern(pattern: BehaviorPattern) -> BehaviorPattern:
    rows = list_behavior_patterns()
    replaced = False
    for idx, item in enumerate(rows):
        if item.pattern_id != pattern.pattern_id:
            continue
        rows[idx] = pattern
        replaced = True
        break
    if not replaced:
        rows.append(pattern)
    save_behavior_patterns(rows)
    return pattern


def delete_behavior_pattern(pattern_id: str) -> bool:
    target_id = str(pattern_id or "").strip()
    if not target_id:
        return False
    rows = list_behavior_patterns()
    kept = [item for item in rows if item.pattern_id != target_id]
    if len(kept) == len(rows):
        return False
    save_behavior_patterns(kept)
    return True


def append_behavior_run(run: BehaviorRun) -> None:
    from pallas.core.foundation.fs_lock import interprocess_file_lock

    path = _runs_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(run.model_dump(mode="json"), ensure_ascii=False) + "\n"
    with interprocess_file_lock(path.with_suffix(path.suffix + ".lock")):
        with path.open("a", encoding="utf-8") as f:
            f.write(line)


def recent_run_lines(stream: BinaryIO, limit: int) -> list[bytes]:
    # 结算和标注读取整个保留窗口，顺序读取可避免反向拼接。
    if limit >= 10_000:
        return list(deque((line for line in stream if line.strip()), maxlen=limit))

    offset = stream.seek(0, 2)
    lines: list[bytes] = []
    fragments: list[bytes] = []
    while offset:
        size = min(offset, 64 * 1024)
        offset -= size
        stream.seek(offset)
        parts = stream.read(size).split(b"\n")
        # 非首块的第一段可能从 UTF-8 字符中间开始，拼完整行后再校验。
        for line in reversed(parts[1:] if offset else parts):
            if fragments:
                line += b"".join(reversed(fragments))
                fragments.clear()
            if line.strip():
                lines.append(line)
                if len(lines) == limit:
                    return lines[::-1]
        if offset:
            fragments.append(parts[0])
    return lines[::-1]


def _read_behavior_runs(*, limit: int = 50) -> list[BehaviorRun]:
    path = _runs_path()
    if not path.exists():
        return []
    with path.open("rb") as stream:
        lines = recent_run_lines(stream, max(1, int(limit)))
    return [BehaviorRun.model_validate_json(line) for line in lines]


def list_behavior_runs(*, limit: int = 50) -> list[BehaviorRun]:
    from pallas.core.foundation.fs_lock import interprocess_file_lock

    path = _runs_path()
    with interprocess_file_lock(path.with_suffix(path.suffix + ".lock")):
        return _read_behavior_runs(limit=limit)


def run_file_version() -> tuple | None:
    path = _runs_path()
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return path, stat.st_ino, stat.st_size, stat.st_mtime_ns


def settlement_snapshot() -> tuple[tuple | None, list[BehaviorRun]]:
    version = run_file_version()
    return version, list_behavior_runs(limit=10_000)


def list_behavior_runs_for_session(
    *,
    bot_id: int,
    group_id: int | None,
    user_id: int,
    limit: int = 50,
) -> list[BehaviorRun]:
    rows = [
        item
        for item in list_behavior_runs(limit=max(limit * 4, limit))
        if int(item.user_id or 0) == int(user_id)
        and int(item.group_id or 0) == int(group_id or 0)
        and int(item.bot_id or 0) == int(bot_id)
    ]
    return rows[-max(1, int(limit)) :]


def update_behavior_run_annotation(
    request_id: str,
    *,
    labels: list[str],
    final_outcome: BehaviorOutcome | str | None = None,
    disabled: bool | None = None,
) -> BehaviorRun | None:
    rows = list_behavior_runs(limit=10_000)
    updated: BehaviorRun | None = None
    for idx, item in enumerate(rows):
        if item.request_id != request_id:
            continue
        if labels:
            item.manual_labels = [str(label).strip() for label in labels if str(label).strip()]
        if final_outcome:
            item.final_outcome = (
                final_outcome if isinstance(final_outcome, BehaviorOutcome) else BehaviorOutcome(str(final_outcome))
            )
        if disabled is not None:
            item.disabled = bool(disabled)
        rows[idx] = item
        updated = item
        break
    if updated is None:
        return None
    from pallas.core.foundation.fs_lock import atomic_write_text, interprocess_file_lock

    path = _runs_path()
    body = "".join(json.dumps(item.model_dump(mode="json"), ensure_ascii=False) + "\n" for item in rows)
    with interprocess_file_lock(path.with_suffix(path.suffix + ".lock")):
        atomic_write_text(path, body)
    return updated


def settle_behavior_run_outcome(
    request_id: str,
    *,
    final_outcome: BehaviorOutcome | str,
    auto_feedback_payload: dict[str, Any] | None = None,
) -> BehaviorRun | None:
    outcome = BehaviorOutcome(final_outcome)
    return settle_behavior_batch({request_id: (outcome, auto_feedback_payload or {})}).get(request_id)


def apply_pattern_scores(updates: dict[str, BehaviorRun]) -> set[str]:
    patterns = list_behavior_patterns()
    changed = set()
    for item in updates.values():
        if not item.score_delta or not item.selected_pattern_ids:
            continue
        for pattern in patterns:
            if pattern.pattern_id not in item.selected_pattern_ids or item.request_id in pattern.applied_outcome_ids:
                continue
            pattern.success_score += item.score_delta
            pattern.applied_outcome_ids.append(item.request_id)
            changed.add(item.request_id)
    if changed:
        save_behavior_patterns(patterns)
    return changed


def settle_behavior_batch(
    pending: dict[str, tuple[BehaviorOutcome, dict[str, Any]]],
    snapshot: tuple[tuple | None, list[BehaviorRun]] | None = None,
) -> dict[str, BehaviorRun]:
    from pallas.core.foundation.fs_lock import atomic_write_text, interprocess_file_lock

    if not pending:
        return {}
    path = _runs_path()
    updates = {}
    changed = set()
    with interprocess_file_lock(path.with_suffix(path.suffix + ".lock")):
        if snapshot and snapshot[0] is not None and snapshot[0] == run_file_version():
            rows = snapshot[1]
        else:
            rows = _read_behavior_runs(limit=10_000)
        counts = Counter(item.request_id for item in rows)
        for item in rows:
            key = item.request_id
            if key not in pending or counts[key] != 1 or item.effects_applied or item.disabled or item.manual_labels:
                continue
            if item.final_outcome is None:
                outcome, feedback = pending[key]
                item.final_outcome = outcome
                item.auto_feedback_payload.update(feedback)
                insufficient = feedback.get("shadow_feedback") or feedback.get("source") == "ambient"
                item.score_delta = 0 if insufficient else map_behavior_outcome_score(outcome)
            updates[key] = item
        if not updates:
            return {}

        def persist() -> None:
            atomic_write_text(path, "".join(row.model_dump_json() + "\n" for row in rows))

        if any(item.selected_pattern_ids and item.score_delta for item in updates.values()):
            persist()
            changed = apply_pattern_scores(updates)
        for item in updates.values():
            item.effects_applied = True
        persist()
    for key, item in updates.items():
        record_behavior_feedback(item, key in changed)
    return updates


def record_behavior_feedback(updated: BehaviorRun, changed: bool) -> None:
    feedback = updated.auto_feedback_payload
    insufficient = feedback.get("shadow_feedback") or feedback.get("source") == "ambient"
    if updated.turn_id and updated.final_outcome:
        from pallas.product.llm.turn_telemetry import record_turn_event

        record_turn_event(
            turn_id=updated.turn_id,
            stage="feedback",
            decision="success",
            reason=updated.final_outcome.value,
            signals=(
                "insufficient_evidence" if insufficient else "observed",
                "pattern_scored" if changed else "no_pattern_score",
            ),
            scope={"bot": updated.bot_id, "group": updated.group_id, "user": updated.user_id},
        )


def behavior_run_public_dict(run: BehaviorRun) -> dict[str, Any]:
    return run.model_dump(mode="json")

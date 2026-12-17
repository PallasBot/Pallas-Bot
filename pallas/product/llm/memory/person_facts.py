"""按用户维护的稳定事实，默认限定在当前群。"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from pathlib import Path  # noqa: TC003
from typing import Literal

from nonebot import logger
from pydantic import BaseModel, Field

from pallas.core.foundation.fs_lock import atomic_write_text, interprocess_file_lock
from pallas.core.foundation.logging import log_rate_limited
from pallas.product.persona.prompt_guard import sanitize_prompt_literal

PersonFactScope = Literal["group", "global"]
PersonFactStatus = Literal["active", "frozen", "forgotten"]


class PersonFact(BaseModel):
    fact_id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    bot_id: int
    group_id: int
    user_id: int
    content: str
    source: str
    confidence: float = 0.5
    scope: PersonFactScope = "group"
    status: PersonFactStatus = "active"
    created_at: int = Field(default_factory=lambda: int(time.time()))
    updated_at: int = Field(default_factory=lambda: int(time.time()))
    version: int = 1


class PersonFactCorrectionGuard(BaseModel):
    bot_id: int
    group_id: int
    user_id: int
    scope: PersonFactScope
    content_digest: str


class PersonFactsStoreError(ValueError):
    """Stored person facts are not safe to mutate."""


class PersonFactCorrectionConflictError(ValueError):
    """A person fact changed or became inactive since it was selected."""


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise PersonFactsStoreError("person facts store contains duplicate keys")
        result[key] = value
    return result


def _store_path() -> Path:
    from pallas.product.llm.memory.ops import _data_dir

    return _data_dir() / "person_facts.json"


def _read_store_data_unlocked(path: Path) -> tuple[list[object] | None, object]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        if os.path.lexists(path):
            raise PersonFactsStoreError("person facts store target is missing") from None
        return None, []
    except Exception:
        raise PersonFactsStoreError("person facts store could not be read") from None
    try:
        raw = json.loads(text, object_pairs_hook=_unique_json_object)
    except Exception:
        raise PersonFactsStoreError("person facts store contains invalid JSON") from None
    if isinstance(raw, list):
        return raw, []
    if isinstance(raw, dict) and isinstance(raw.get("items"), list):
        return raw["items"], raw.get("correction_guards", [])
    raise PersonFactsStoreError("person facts store has an invalid structure")


def _read_fact_items_unlocked(path: Path) -> list[object] | None:
    items, _ = _read_store_data_unlocked(path)
    return items


def _read_person_fact_store_unlocked(path: Path) -> tuple[list[PersonFact], list[PersonFactCorrectionGuard]]:
    items, raw_guards = _read_store_data_unlocked(path)
    facts: list[PersonFact] = []
    if items is not None:
        for item in items:
            try:
                facts.append(PersonFact.model_validate(item))
            except Exception:
                raise PersonFactsStoreError("person facts store contains invalid records") from None
    if not isinstance(raw_guards, list):
        raise PersonFactsStoreError("person facts store contains invalid correction guards")
    try:
        guards = [PersonFactCorrectionGuard.model_validate(item) for item in raw_guards]
    except Exception:
        raise PersonFactsStoreError("person facts store contains invalid correction guards") from None
    return facts, guards


def _read_facts_unlocked(path: Path) -> list[PersonFact]:
    facts, _ = _read_person_fact_store_unlocked(path)
    return facts


def _warn_tolerant_read() -> None:
    log_rate_limited(
        logger,
        "warning",
        "llm.person_facts.read",
        "人物事实存储异常，读取时已忽略无法解析的数据",
    )


_facts_cache_lock = threading.Lock()
_facts_cache_signature: tuple[str, int, int, int] | None = None
_facts_cache: tuple[PersonFact, ...] = ()


def _facts_file_signature(path: Path) -> tuple[str, int, int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return (str(path), int(stat.st_mtime_ns), int(stat.st_size), int(stat.st_ino))


def clear_person_facts_cache_for_tests() -> None:
    global _facts_cache_signature, _facts_cache
    with _facts_cache_lock:
        _facts_cache_signature = None
        _facts_cache = ()


def _read_facts() -> list[PersonFact]:
    # Writers replace atomically, so readers cache one complete snapshot by file metadata.
    global _facts_cache_signature, _facts_cache
    try:
        path = _store_path()
        signature = _facts_file_signature(path)
    except OSError:
        _warn_tolerant_read()
        return []
    if signature is None:
        with _facts_cache_lock:
            _facts_cache_signature = None
            _facts_cache = ()
        if os.path.lexists(path):
            _warn_tolerant_read()
        return []
    with _facts_cache_lock:
        if _facts_cache_signature == signature:
            return list(_facts_cache)
    try:
        items = _read_fact_items_unlocked(path)
    except (PersonFactsStoreError, OSError):
        _warn_tolerant_read()
        return []
    facts: list[PersonFact] = []
    invalid_records = False
    for item in items or []:
        try:
            facts.append(PersonFact.model_validate(item))
        except Exception:
            invalid_records = True
    if invalid_records:
        _warn_tolerant_read()
    with _facts_cache_lock:
        _facts_cache_signature = signature
        _facts_cache = tuple(facts)
    return list(facts)


def _write_facts_unlocked(
    facts: list[PersonFact],
    path: Path,
    *,
    correction_guards: list[PersonFactCorrectionGuard],
) -> None:
    atomic_write_text(
        path,
        json.dumps(
            {
                "items": [fact.model_dump(mode="json") for fact in facts],
                "correction_guards": [guard.model_dump(mode="json") for guard in correction_guards],
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
    )


def _content_key(content: str) -> str:
    return content.strip().rstrip("。").strip().casefold()


def _content_digest(content: str) -> str:
    return hashlib.sha256(_content_key(content).encode("utf-8")).hexdigest()


def _save_person_fact(
    *,
    bot_id: int,
    group_id: int,
    user_id: int,
    content: str,
    source: str = "conversation",
    confidence: float = 0.5,
    scope: PersonFactScope = "group",
    reject_corrected_content: bool = False,
) -> PersonFact | None:
    safe_scope: PersonFactScope = scope if scope in ("group", "global") else "group"
    if safe_scope == "global":
        from pallas.product.llm.memory.consent import can_use_global_person_facts

        if not can_use_global_person_facts(user_id, platform="qq"):
            safe_scope = "group"
    safe_content = sanitize_prompt_literal(content, max_len=240)
    if not safe_content:
        return None
    now = int(time.time())
    fact = PersonFact(
        bot_id=bot_id,
        group_id=0 if safe_scope == "global" else group_id,
        user_id=user_id,
        content=safe_content,
        source=source.strip() or "conversation",
        confidence=max(0.0, min(1.0, confidence)),
        scope=safe_scope,
        created_at=now,
        updated_at=now,
    )
    path = _store_path()
    # ponytail: a single lock covers the shared JSON file; partition only if writer contention warrants it.
    with interprocess_file_lock(path.with_suffix(".lock")):
        facts, correction_guards = _read_person_fact_store_unlocked(path)
        if reject_corrected_content and fact.source == "conversation":
            from pallas.product.llm.memory.observation import key

            if any(
                _correction_scope_matches(fact, other) and key(other.content) == key(fact.content) for other in facts
            ):
                return None
        if reject_corrected_content and _has_correction_guard(
            correction_guards,
            bot_id=fact.bot_id,
            group_id=fact.group_id,
            user_id=fact.user_id,
            scope=fact.scope,
            content=fact.content,
        ):
            return None
        facts.append(fact)
        _write_facts_unlocked(facts, path, correction_guards=correction_guards)
    if fact.source == "manual":
        from pallas.product.llm.memory.timeline import record_memory_event

        record_memory_event(
            bot_id=fact.bot_id,
            group_id=fact.group_id,
            category="person",
            action="created",
            title=fact.content[:160],
            summary=fact.content,
            metadata={"fact_id": fact.fact_id, "user_id": fact.user_id, "source": fact.source},
        )
    return fact


def save_person_fact(
    *,
    bot_id: int,
    group_id: int,
    user_id: int,
    content: str,
    source: str = "conversation",
    confidence: float = 0.5,
    scope: PersonFactScope = "group",
) -> PersonFact:
    fact = _save_person_fact(
        bot_id=bot_id,
        group_id=group_id,
        user_id=user_id,
        content=content,
        source=source,
        confidence=confidence,
        scope=scope,
    )
    if fact is None:
        raise ValueError("content required")
    return fact


def save_person_fact_unless_corrected(
    *,
    bot_id: int,
    group_id: int,
    user_id: int,
    content: str,
    source: str = "conversation",
    confidence: float = 0.5,
    scope: PersonFactScope = "group",
) -> PersonFact | None:
    """Save an auto-extracted fact unless that exact scope/content was corrected."""
    return _save_person_fact(
        bot_id=bot_id,
        group_id=group_id,
        user_id=user_id,
        content=content,
        source=source,
        confidence=confidence,
        scope=scope,
        reject_corrected_content=True,
    )


def _has_correction_guard(
    guards: list[PersonFactCorrectionGuard],
    *,
    bot_id: int,
    group_id: int,
    user_id: int,
    scope: PersonFactScope,
    content: str,
) -> bool:
    digest = _content_digest(content)
    return any(
        guard.bot_id == bot_id
        and guard.group_id == group_id
        and guard.user_id == user_id
        and guard.scope == scope
        and guard.content_digest == digest
        for guard in guards
    )


def replace_person_fact_by_source(
    *,
    bot_id: int,
    group_id: int,
    user_id: int,
    source: str,
    content: str,
    confidence: float = 0.5,
) -> PersonFact | None:
    """按 source 键控替换同一 (bot, group, user) 的画像事实。

    同 source 且 casefold 同文的 active 事实已存在时 no-op；否则把该来源的
    旧 active 事实置 forgotten 再追加新条，供确定性管线（如表情包习惯）反复
    刷新同一条画像而不堆积。content 为空时不做任何改动。
    """
    normalized = sanitize_prompt_literal(content, max_len=240)
    if not normalized:
        return None
    created = replace_person_facts_by_source_batch(
        bot_id=bot_id,
        group_id=group_id,
        replacements=[(user_id, source, normalized, confidence)],
    )
    return created[0] if created else None


def replace_person_facts_by_source_batch(
    *,
    bot_id: int,
    group_id: int,
    replacements: list[tuple[int, str, str, float]],
    forget_sources_by_user: dict[int, list[str]] | None = None,
) -> list[PersonFact]:
    """在单次读写事务中替换多名用户的键控事实并清理多余来源。"""
    return replace_person_facts_by_scope_batch(
        replacements=[
            (bot_id, group_id, user_id, source, content, confidence)
            for user_id, source, content, confidence in replacements
        ],
        forget_sources_by_scope={
            (bot_id, group_id, user_id): sources for user_id, sources in (forget_sources_by_user or {}).items()
        },
    )


def replace_person_facts_by_scope_batch(
    *,
    replacements: list[tuple[int, int, int, str, str, float]],
    forget_sources_by_scope: dict[tuple[int, int, int | None], list[str]] | None = None,
) -> list[PersonFact]:
    """Across scopes, apply keyed replacements and cleanup with one locked read/write."""
    if not replacements and not forget_sources_by_scope:
        return []
    path = _store_path()
    with interprocess_file_lock(path.with_suffix(".lock")):
        facts, correction_guards = _read_person_fact_store_unlocked(path)
        active_by_source: dict[tuple[int, int, int, str], list[int]] = {}
        active_by_group_source: dict[tuple[int, int, str], list[int]] = {}
        for index, fact in enumerate(facts):
            if fact.status == "active":
                active_by_source.setdefault((fact.bot_id, fact.group_id, fact.user_id, fact.source), []).append(index)
                active_by_group_source.setdefault((fact.bot_id, fact.group_id, fact.source), []).append(index)

        now = int(time.time())
        created: list[PersonFact] = []
        changed = False
        for bot_id, group_id, user_id, source, content, confidence in replacements:
            normalized = sanitize_prompt_literal(content, max_len=240)
            if not normalized:
                continue
            bot_id, group_id, user_id = int(bot_id), int(group_id), int(user_id)
            if _has_correction_guard(
                correction_guards,
                bot_id=bot_id,
                group_id=group_id,
                user_id=user_id,
                scope="group",
                content=normalized,
            ):
                continue
            key = (bot_id, group_id, user_id, source)
            indexes = active_by_source.get(key, [])
            if any(facts[index].content.casefold() == normalized.casefold() for index in indexes):
                continue
            for index in indexes:
                facts[index] = facts[index].model_copy(update={"status": "forgotten", "updated_at": now})
            fact = PersonFact(
                bot_id=bot_id,
                group_id=group_id,
                user_id=user_id,
                content=normalized,
                source=source.strip() or "conversation",
                confidence=max(0.0, min(1.0, confidence)),
                scope="group",
                created_at=now,
                updated_at=now,
            )
            facts.append(fact)
            active_by_source[key] = [len(facts) - 1]
            active_by_group_source.setdefault((bot_id, group_id, source), []).append(len(facts) - 1)
            created.append(fact)
            changed = True

        for (bot_id, group_id, user_id), sources in (forget_sources_by_scope or {}).items():
            for source in {str(item) for item in sources if str(item)}:
                indexes = (
                    active_by_group_source.get((int(bot_id), int(group_id), source), [])
                    if user_id is None
                    else active_by_source.get((int(bot_id), int(group_id), int(user_id), source), [])
                )
                for index in indexes:
                    fact = facts[index]
                    if fact.status == "active":
                        facts[index] = fact.model_copy(update={"status": "forgotten", "updated_at": now})
                        changed = True

        if changed:
            _write_facts_unlocked(facts, path, correction_guards=correction_guards)
        return created


def forget_person_facts_by_source(*, bot_id: int, group_id: int, user_id: int, sources: list[str]) -> int:
    """把指定 source 集合的 active 事实置 forgotten，返回失活条数。

    供 top-K 类确定性管线在产出缩水时清理多余的键控事实。
    """
    wanted = {str(source) for source in sources if str(source)}
    if not wanted:
        return 0
    path = _store_path()
    with interprocess_file_lock(path.with_suffix(".lock")):
        facts, correction_guards = _read_person_fact_store_unlocked(path)
        now = int(time.time())
        hit = 0
        for index, fact in enumerate(facts):
            if (
                fact.bot_id == int(bot_id)
                and fact.group_id == int(group_id)
                and fact.user_id == int(user_id)
                and fact.source in wanted
                and fact.status == "active"
            ):
                facts[index] = fact.model_copy(update={"status": "forgotten", "updated_at": now})
                hit += 1
        if hit:
            _write_facts_unlocked(facts, path, correction_guards=correction_guards)
    return hit


def forget_group_person_facts_by_source(*, bot_id: int, group_id: int, sources: list[str]) -> int:
    """把群内指定 source 集合的 active 事实全部置 forgotten。"""
    wanted = {str(source) for source in sources if str(source)}
    if not wanted:
        return 0
    path = _store_path()
    with interprocess_file_lock(path.with_suffix(".lock")):
        facts, correction_guards = _read_person_fact_store_unlocked(path)
        now = int(time.time())
        hit = 0
        for index, fact in enumerate(facts):
            if (
                fact.bot_id == int(bot_id)
                and fact.group_id == int(group_id)
                and fact.source in wanted
                and fact.status == "active"
            ):
                facts[index] = fact.model_copy(update={"status": "forgotten", "updated_at": now})
                hit += 1
        if hit:
            _write_facts_unlocked(facts, path, correction_guards=correction_guards)
    return hit


def list_person_facts(
    *,
    bot_id: int | None = None,
    group_id: int | None = None,
    user_id: int | None = None,
    status: PersonFactStatus | None = "active",
    limit: int = 100,
) -> list[PersonFact]:
    facts = _read_facts()
    return [
        fact
        for fact in facts
        if (bot_id is None or fact.bot_id == bot_id)
        and (group_id is None or fact.group_id == group_id)
        and (user_id is None or fact.user_id == user_id)
        and (status is None or fact.status == status)
    ][: max(1, min(limit, 500))]


def _find_correction_target(
    facts: list[PersonFact],
    fact_id: str,
    *,
    expected_version: int | None,
    expected_bot_id: int | None,
    expected_group_id: int | None,
    expected_user_id: int | None,
    expected_scope: PersonFactScope | None,
) -> tuple[int, PersonFact] | None:
    matches = [(index, fact) for index, fact in enumerate(facts) if fact.fact_id == fact_id]
    if not matches:
        return None
    if len(matches) != 1:
        raise PersonFactCorrectionConflictError("fact id is ambiguous")
    index, fact = matches[0]
    if (
        (expected_bot_id is not None and fact.bot_id != expected_bot_id)
        or (expected_group_id is not None and fact.group_id != expected_group_id)
        or (expected_user_id is not None and fact.user_id != expected_user_id)
        or (expected_scope is not None and fact.scope != expected_scope)
    ):
        return None
    if expected_version is not None and fact.version != expected_version:
        raise PersonFactCorrectionConflictError("fact version changed")
    if fact.status != "active":
        raise PersonFactCorrectionConflictError("only active facts can be corrected")
    return index, fact


def _correction_scope_matches(left: PersonFact, right: PersonFact) -> bool:
    return (
        left.bot_id == right.bot_id
        and left.group_id == right.group_id
        and left.user_id == right.user_id
        and left.scope == right.scope
    )


def _correction_version_row(fact: PersonFact, *, action: str) -> dict[str, int | str]:
    return {
        "fact_id": fact.fact_id,
        "bot_id": fact.bot_id,
        "group_id": fact.group_id,
        "user_id": fact.user_id,
        "scope": fact.scope,
        "from_version": fact.version,
        "to_version": fact.version + 1,
        "action": action,
    }


def get_person_fact(fact_id: str) -> PersonFact | None:
    target_id = str(fact_id or "").strip()
    if not target_id:
        return None
    for fact in _read_facts():
        if fact.fact_id == target_id:
            return fact
    return None


def preview_person_fact_correction(
    fact_id: str,
    content: str,
    *,
    expected_version: int | None = None,
    expected_bot_id: int | None = None,
    expected_group_id: int | None = None,
    expected_user_id: int | None = None,
    expected_scope: PersonFactScope | None = None,
) -> dict[str, object] | None:
    normalized = sanitize_prompt_literal(content, max_len=240)
    if not normalized:
        raise ValueError("content required")
    facts = _read_facts_unlocked(_store_path())
    target = _find_correction_target(
        facts,
        fact_id,
        expected_version=expected_version,
        expected_bot_id=expected_bot_id,
        expected_group_id=expected_group_id,
        expected_user_id=expected_user_id,
        expected_scope=expected_scope,
    )
    if target is None:
        return None
    _, fact = target
    changed = _content_key(fact.content) != _content_key(normalized)
    affected: list[dict[str, int | str]] = []
    if changed:
        old_key = _content_key(fact.content)
        affected = [
            _correction_version_row(
                candidate,
                action="correct" if candidate.fact_id == fact_id else "forget_duplicate",
            )
            for candidate in facts
            if candidate.status == "active"
            and _correction_scope_matches(candidate, fact)
            and _content_key(candidate.content) == old_key
        ]
    return {
        "fact_id": fact.fact_id,
        "preview_only": True,
        "would_change": changed,
        "current_version": fact.version,
        "affected_scope_versions": affected,
        "unknown_ranges": (
            [{"path": "untracked_derived_records", "scope": "unknown", "version_range": "unknown"}] if changed else []
        ),
    }


def correct_person_fact(
    fact_id: str,
    content: str,
    *,
    confidence: float | None = None,
    expected_version: int | None = None,
    expected_bot_id: int | None = None,
    expected_group_id: int | None = None,
    expected_user_id: int | None = None,
    expected_scope: PersonFactScope | None = None,
) -> PersonFact | None:
    normalized = sanitize_prompt_literal(content, max_len=240)
    if not normalized:
        raise ValueError("content required")
    path = _store_path()
    with interprocess_file_lock(path.with_suffix(".lock")):
        facts, correction_guards = _read_person_fact_store_unlocked(path)
        target = _find_correction_target(
            facts,
            fact_id,
            expected_version=expected_version,
            expected_bot_id=expected_bot_id,
            expected_group_id=expected_group_id,
            expected_user_id=expected_user_id,
            expected_scope=expected_scope,
        )
        if target is None:
            return None
        index, fact = target
        next_confidence = fact.confidence if confidence is None else max(0.0, min(1.0, confidence))
        content_changed = _content_key(fact.content) != _content_key(normalized)
        if not content_changed and next_confidence == fact.confidence:
            return fact

        now = int(time.time())
        if content_changed:
            from pallas.product.llm.memory.observation import redact

            redact((fact.bot_id, fact.group_id), fact.user_id, fact.content)
            guard = PersonFactCorrectionGuard(
                bot_id=fact.bot_id,
                group_id=fact.group_id,
                user_id=fact.user_id,
                scope=fact.scope,
                content_digest=_content_digest(fact.content),
            )
            if guard not in correction_guards:
                correction_guards.append(guard)
            old_key = _content_key(fact.content)
            for duplicate_index, candidate in enumerate(facts):
                if (
                    candidate.status == "active"
                    and _correction_scope_matches(candidate, fact)
                    and _content_key(candidate.content) == old_key
                ):
                    if duplicate_index == index:
                        facts[duplicate_index] = candidate.model_copy(
                            update={
                                "content": normalized,
                                "confidence": next_confidence,
                                "updated_at": now,
                                "version": candidate.version + 1,
                            }
                        )
                    else:
                        facts[duplicate_index] = candidate.model_copy(
                            update={
                                "status": "forgotten",
                                "updated_at": now,
                                "version": candidate.version + 1,
                            }
                        )
        else:
            facts[index] = fact.model_copy(
                update={
                    "confidence": next_confidence,
                    "updated_at": now,
                    "version": fact.version + 1,
                }
            )
        _write_facts_unlocked(facts, path, correction_guards=correction_guards)
        from pallas.product.llm.memory.timeline import record_memory_event

        record_memory_event(
            bot_id=fact.bot_id,
            group_id=fact.group_id,
            category="person",
            action="corrected",
            title=str(normalized)[:160],
            summary=str(normalized),
            metadata={
                "fact_id": fact.fact_id,
                "user_id": fact.user_id,
                "old_content": fact.content,
                "source": fact.source,
            },
        )
        return facts[index]


def update_person_fact_status(fact_id: str, status: PersonFactStatus) -> PersonFact | None:
    path = _store_path()
    with interprocess_file_lock(path.with_suffix(".lock")):
        facts, correction_guards = _read_person_fact_store_unlocked(path)
        for index, fact in enumerate(facts):
            if fact.fact_id == fact_id:
                if fact.status == status:
                    return fact
                updated = fact.model_copy(
                    update={"status": status, "updated_at": int(time.time()), "version": fact.version + 1}
                )
                facts[index] = updated
                if status == "forgotten":
                    from pallas.product.llm.memory.observation import redact

                    redact((fact.bot_id, fact.group_id), fact.user_id, fact.content)
                _write_facts_unlocked(facts, path, correction_guards=correction_guards)
                from pallas.product.llm.memory.timeline import record_memory_event

                record_memory_event(
                    bot_id=fact.bot_id,
                    group_id=fact.group_id,
                    category="person",
                    action={"forgotten": "forgotten", "frozen": "frozen", "active": "restored"}.get(status, status),
                    title=fact.content[:160],
                    summary=fact.content,
                    metadata={"fact_id": fact.fact_id, "user_id": fact.user_id, "status": status},
                )
                return updated
    return None


def freeze_person_fact(fact_id: str) -> PersonFact | None:
    return update_person_fact_status(fact_id, "frozen")


def forget_person_fact(fact_id: str) -> PersonFact | None:
    return update_person_fact_status(fact_id, "forgotten")


def _person_fact_matches_prompt_scope(
    fact: PersonFact,
    *,
    bot_id: int,
    group_id: int,
    user_id: int,
    allow_global: bool,
) -> bool:
    return (
        fact.bot_id == bot_id
        and fact.user_id == user_id
        and fact.status == "active"
        and ((fact.scope == "group" and fact.group_id == group_id) or (fact.scope == "global" and allow_global))
    )


def _person_fact_prompt_slot(content: str) -> str | None:
    from pallas.product.llm.memory.relationship_profile import relationship_fact_slot

    return relationship_fact_slot(_content_key(content))


def _person_fact_prompt_name(content: str, prefix: str) -> str:
    return content.removeprefix(prefix).strip().strip(" ，,。.!！?？").casefold()


def _person_fact_query_exclusions(
    exclude_facts: tuple[str, ...],
) -> tuple[set[str], set[str], set[str], set[str]]:
    excluded_texts = {_content_key(content) for content in exclude_facts}
    excluded_slots = {slot for content in exclude_facts if (slot := _person_fact_prompt_slot(content))}
    excluded_call_names = {
        _person_fact_prompt_name(content, "希望被叫作")
        for content in exclude_facts
        if _person_fact_prompt_slot(content) == "call_as"
    }
    excluded_avoid_names = {
        slot.removeprefix("avoid_call:")
        for content in exclude_facts
        if (slot := _person_fact_prompt_slot(content)) and slot.startswith("avoid_call:")
    }
    return excluded_texts, excluded_slots, excluded_call_names, excluded_avoid_names


def _person_fact_query_candidate_is_excluded(
    fact: PersonFact,
    content: str,
    slot: str | None,
    exclusions: tuple[set[str], set[str], set[str], set[str]],
    forbidden_names: set[str],
) -> bool:
    excluded_texts, excluded_slots, excluded_call_names, excluded_avoid_names = exclusions
    if not content or _content_key(content) in excluded_texts or (slot is not None and slot in excluded_slots):
        return True
    if slot is not None and fact.source.strip().casefold() == "conversation":
        return True
    if slot == "avoid_call":
        return True
    if slot == "call_as":
        name = _person_fact_prompt_name(content, "希望被叫作")
        return name in excluded_avoid_names or name in forbidden_names
    return bool(slot and slot.startswith("avoid_call:") and slot.removeprefix("avoid_call:") in excluded_call_names)


def _person_fact_query_candidates(
    facts: list[PersonFact],
    *,
    query_text: str,
    exclude_facts: tuple[str, ...],
) -> list[tuple[int, PersonFact, str, str | None]]:
    from pallas.product.llm.memory.retrieve import memory_relevance_score

    exclusions = _person_fact_query_exclusions(exclude_facts)
    forbidden_names = {
        slot.removeprefix("avoid_call:")
        for fact in facts
        if fact.source.strip().casefold() == "explicit"
        and (slot := _person_fact_prompt_slot(fact.content))
        and slot.startswith("avoid_call:")
    }
    candidates: list[tuple[int, PersonFact, str, str | None]] = []
    slot_contents: dict[str, set[str]] = {}
    for fact in facts:
        content = fact.content.strip()
        slot = _person_fact_prompt_slot(content)
        if _person_fact_query_candidate_is_excluded(fact, content, slot, exclusions, forbidden_names):
            continue
        score = memory_relevance_score(query_text.strip(), keywords=content, content=content)
        if score <= 0:
            continue
        candidates.append((score, fact, content, slot))
        if slot:
            slot_contents.setdefault(slot, set()).add(_content_key(content))

    ambiguous_slots = {slot for slot, values in slot_contents.items() if len(values) > 1}
    return [candidate for candidate in candidates if candidate[3] not in ambiguous_slots]


def _select_person_fact_candidates(
    candidates: list[tuple[int, PersonFact, str, str | None]],
    *,
    limit: int,
) -> list[str]:
    if limit <= 0:
        return []
    candidates.sort(key=lambda item: (-item[0], -item[1].confidence, -item[1].updated_at, item[1].fact_id))
    selected: list[str] = []
    seen: set[str] = set()
    total_chars = 0
    for _, _, content, _ in candidates:
        content_key = _content_key(content)
        if content_key in seen or len(content) > 120 or total_chars + len(content) > 120:
            continue
        seen.add(content_key)
        selected.append(content)
        total_chars += len(content)
        if len(selected) >= min(limit, 2):
            break
    return selected


def retrieve_person_facts_for_prompt(
    *,
    bot_id: int,
    group_id: int,
    user_id: int,
    limit: int = 8,
    query_text: str | None = None,
    exclude_facts: tuple[str, ...] = (),
) -> list[str]:
    facts = _read_facts()
    from pallas.product.llm.memory.consent import can_use_global_person_facts

    allow_global = can_use_global_person_facts(user_id, platform="qq")
    scoped_facts = [
        fact
        for fact in facts
        if _person_fact_matches_prompt_scope(
            fact,
            bot_id=bot_id,
            group_id=group_id,
            user_id=user_id,
            allow_global=allow_global,
        )
    ]
    if query_text is None:
        return [fact.content for fact in scoped_facts][: max(1, min(limit, 20))]
    candidates = _person_fact_query_candidates(scoped_facts, query_text=query_text, exclude_facts=exclude_facts)
    return _select_person_fact_candidates(candidates, limit=limit)

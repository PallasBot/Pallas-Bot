from __future__ import annotations

import json
import time

import pytest

from pallas.product.llm.reply_snapshot import (
    append_reply_snapshot,
    build_reply_snapshot,
    compact_reply_snapshots,
    find_reply_snapshot_by_bot_message_id,
)


def test_reply_snapshot_keeps_injection_snapshot_and_find_by_message_id(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    entry = build_reply_snapshot(
        request_id="request-1",
        bot_id=10001,
        group_id=20001,
        user_id=30001,
        reply_text="鸡巴",
        bot_message_id=40001,
        injection_snapshot={"semantic_examples": [{"example_id": "sem-1", "trigger": "你好", "reply": "鸡巴"}]},
    )
    append_reply_snapshot(entry)

    found = find_reply_snapshot_by_bot_message_id(bot_id=10001, group_id=20001, bot_message_id=40001)
    assert found is not None
    assert found.injection_snapshot.semantic_examples[0]["example_id"] == "sem-1"


def test_reply_snapshot_lookup_missing_file_does_not_create_storage(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    found = find_reply_snapshot_by_bot_message_id(bot_id=10001, group_id=20001, bot_message_id=40001)
    assert found is None
    assert not (tmp_path / "llm_reply_snapshot").exists()


def test_reply_snapshot_retention_removes_expired_entries(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    append_reply_snapshot(
        build_reply_snapshot(
            request_id="old",
            created_at=int(time.time()) - 30 * 86400,
            bot_id=10001,
            group_id=20001,
            user_id=30001,
            reply_text="旧回复",
            bot_message_id=40001,
        )
    )
    append_reply_snapshot(
        build_reply_snapshot(
            request_id="new",
            bot_id=10001,
            group_id=20001,
            user_id=30001,
            reply_text="新回复",
            bot_message_id=40002,
        )
    )

    report = compact_reply_snapshots(retention_days=7)

    assert report == {"removed": 1, "retained": 1, "total": 2}
    path = tmp_path / "llm_reply_snapshot" / "snapshots.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert [row["request_id"] for row in rows] == ["new"]


@pytest.mark.asyncio
async def test_negative_feedback_missing_snapshot_does_not_write_ledger(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    from pallas.product.llm.injection_feedback import outcomes_path
    from pallas.product.llm.reply_snapshot import apply_llm_negative_feedback_for_bot_message

    result = await apply_llm_negative_feedback_for_bot_message(
        bot_id="10001",
        group_id="20001",
        bot_message_id="30001",
        actor_id="40001",
        reason="not_allowed_reply",
    )

    assert result is None
    assert not outcomes_path().exists()


@pytest.mark.asyncio
async def test_negative_feedback_applies_once_with_scoped_audit_and_source_effects(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    from pallas.product.llm.injection_feedback import outcomes_path
    from pallas.product.llm.reply_snapshot import apply_llm_negative_feedback_for_bot_message

    entry = build_reply_snapshot(
        entry_id="entry-negative",
        request_id="request-negative",
        bot_id=10001,
        group_id=20001,
        user_id=30001,
        reply_text="别叫我坏名了",
        bot_message_id=40001,
        injection_snapshot={"self_aliases": [{"alias": "坏名"}]},
    )
    append_reply_snapshot(entry)
    alias_calls: list[tuple[int, list[str]]] = []

    async def remove_aliases(bot_id: int, aliases: list[str]) -> None:
        alias_calls.append((bot_id, aliases))

    monkeypatch.setattr("pallas.product.persona.self_identity.remove_learned_self_aliases", remove_aliases)

    first = await apply_llm_negative_feedback_for_bot_message(
        bot_id="10001",
        group_id="20001",
        bot_message_id="40001",
        actor_id="50001",
        reason="not_allowed_reply",
    )
    duplicate = await apply_llm_negative_feedback_for_bot_message(
        bot_id="10001",
        group_id="20001",
        bot_message_id="40001",
        actor_id="50002",
        reason="admin_recall",
    )

    assert first is not None
    assert first.applied is True
    assert duplicate is not None
    assert duplicate.applied is False
    assert first.outcome_id == duplicate.outcome_id == "entry-negative:not-allowed"
    assert alias_calls == [(10001, ["坏名"])]
    stored = json.loads(outcomes_path().read_text(encoding="utf-8"))
    assert stored["bot_id"] == 10001
    assert stored["group_id"] == 20001
    assert stored["actor_id"] == "50001"
    assert stored["reason"] == "not_allowed_reply"


@pytest.mark.asyncio
async def test_negative_feedback_runs_blocking_ledger_steps_in_threads(monkeypatch) -> None:
    from pallas.product.llm import injection_feedback, reply_snapshot

    entry = build_reply_snapshot(
        entry_id="entry-thread",
        request_id="request-thread",
        bot_id=10001,
        group_id=20001,
        user_id=30001,
        reply_text="不可以",
        bot_message_id=40001,
    )
    result = injection_feedback.NegativeOutcomeApplyResult(
        applied=True,
        outcome_id="entry-thread:not-allowed",
        bot_id=10001,
        group_id=20001,
        decisions=[
            injection_feedback.SourceDecision(
                kind="self_alias",
                source_id="坏名",
                score=-3,
                remove_alias=True,
            )
        ],
    )
    thread_calls: list[str] = []

    async def run_in_thread(function, /, *args, **kwargs):
        thread_calls.append(function.__name__)
        return function(*args, **kwargs)

    def find_entry(**_kwargs):
        return entry

    def apply_outcome(**_kwargs):
        return result

    async def apply_alias(*_args) -> None:
        return None

    def claim_effect(**_kwargs) -> bool:
        return True

    def mark_effect_completed(**_kwargs) -> bool:
        return True

    def begin_effect(**_kwargs) -> bool:
        return True

    monkeypatch.setattr(reply_snapshot, "find_reply_snapshot_by_bot_message_id", find_entry)
    monkeypatch.setattr(injection_feedback, "apply_negative_outcome", apply_outcome)
    monkeypatch.setattr(injection_feedback, "claim_negative_outcome_effect", claim_effect)
    monkeypatch.setattr(injection_feedback, "begin_negative_outcome_effect", begin_effect)
    monkeypatch.setattr(injection_feedback, "mark_negative_outcome_effect_completed", mark_effect_completed)
    monkeypatch.setattr("pallas.product.persona.self_identity.remove_learned_self_aliases", apply_alias)
    monkeypatch.setattr(reply_snapshot.asyncio, "to_thread", run_in_thread)

    applied = await reply_snapshot.apply_llm_negative_feedback_for_bot_message(
        bot_id="10001",
        group_id="20001",
        bot_message_id="40001",
        actor_id="50001",
        reason="not_allowed_reply",
    )

    assert applied == result
    assert thread_calls == [
        "find_entry",
        "apply_outcome",
        "claim_effect",
        "begin_effect",
        "mark_effect_completed",
    ]

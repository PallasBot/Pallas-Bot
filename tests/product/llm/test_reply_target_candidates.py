from __future__ import annotations

import pytest

from pallas.product.llm.reply_target_candidates import (
    clear_reply_target_candidates,
    list_reply_target_candidates,
    note_quote_emitted,
    record_reply_target_candidate,
    should_emit_quote,
)


class _FixedRng:
    def __init__(self, value: float) -> None:
        self._value = value

    def random(self) -> float:
        return self._value


def test_recent_reply_target_candidates_keep_current_message_and_recent_group_context() -> None:
    clear_reply_target_candidates()
    record_reply_target_candidate(group_id=10, message_id=101, sender_id=1, text="前面那个报错了")
    record_reply_target_candidate(group_id=10, message_id=102, sender_id=2, text="我在看日志")
    record_reply_target_candidate(group_id=10, message_id=103, sender_id=3, text="这个怎么修？")

    candidates = list_reply_target_candidates(group_id=10, current_message_id=103)

    assert [item.message_id for item in candidates] == [101, 102, 103]
    assert candidates[-1].is_current is True


def test_current_candidate_excludes_candidates_registered_after_it() -> None:
    clear_reply_target_candidates()
    record_reply_target_candidate(group_id=10, message_id=90, sender_id=1, text="此前登记")
    record_reply_target_candidate(group_id=10, message_id=40, sender_id=2, text="当前 A")
    # 后登记的 B 使用更小 ID，候选顺序只表示本进程的登记顺序。
    record_reply_target_candidate(group_id=10, message_id=20, sender_id=3, text="之后登记 B")

    candidates = list_reply_target_candidates(group_id=10, current_message_id=40)

    assert [item.message_id for item in candidates] == [90, 40]
    assert [item.is_current for item in candidates] == [False, True]


def test_missing_current_candidate_returns_empty() -> None:
    clear_reply_target_candidates()
    record_reply_target_candidate(group_id=10, message_id=101, sender_id=1, text="之后登记")

    assert list_reply_target_candidates(group_id=10, current_message_id=100) == []


def test_evicted_current_candidate_returns_empty_instead_of_newer_candidates() -> None:
    clear_reply_target_candidates()
    record_reply_target_candidate(group_id=10, message_id=100, sender_id=1, text="已淘汰的当前消息")
    for message_id in range(101, 107):
        record_reply_target_candidate(group_id=10, message_id=message_id, sender_id=1, text=f"后续 {message_id}")

    assert list_reply_target_candidates(group_id=10, current_message_id=100) == []


def test_missing_id_keeps_enumeration_compatibility_but_zero_is_empty() -> None:
    clear_reply_target_candidates()
    record_reply_target_candidate(group_id=10, message_id=101, sender_id=1, text="候选 A")
    record_reply_target_candidate(group_id=10, message_id=102, sender_id=2, text="候选 B")

    assert [item.message_id for item in list_reply_target_candidates(group_id=10)] == [101, 102]
    assert list_reply_target_candidates(group_id=10, current_message_id=0) == []


def test_current_candidate_must_be_in_requested_group() -> None:
    clear_reply_target_candidates()
    record_reply_target_candidate(group_id=10, message_id=101, sender_id=1, text="本群此前消息")
    record_reply_target_candidate(group_id=20, message_id=202, sender_id=2, text="另一群当前消息")

    assert list_reply_target_candidates(group_id=10, current_message_id=202) == []


def test_deferred_current_message_excludes_later_registrations() -> None:
    clear_reply_target_candidates()
    record_reply_target_candidate(group_id=10, message_id=300, sender_id=1, text="之前")
    record_reply_target_candidate(group_id=10, message_id=400, sender_id=2, text="延迟处理 A")
    record_reply_target_candidate(group_id=10, message_id=500, sender_id=3, text="A 之后到达 B")

    candidates = list_reply_target_candidates(group_id=10, current_message_id=400)

    assert [item.message_id for item in candidates] == [300, 400]


def test_recent_reply_target_candidates_exclude_stale_and_invalid_messages() -> None:
    clear_reply_target_candidates()
    record_reply_target_candidate(group_id=10, message_id=101, sender_id=1, text="   ")
    record_reply_target_candidate(group_id=10, message_id=0, sender_id=1, text="没有消息 id")

    assert list_reply_target_candidates(group_id=10) == []


def test_negative_reply_target_candidate_is_valid_and_current_order_is_registration_order() -> None:
    clear_reply_target_candidates()
    record_reply_target_candidate(group_id=10, message_id=-101, sender_id=1, text="较早登记")
    record_reply_target_candidate(group_id=10, message_id=-50, sender_id=2, text="当前消息")
    record_reply_target_candidate(group_id=10, message_id=-200, sender_id=3, text="较晚登记")

    candidates = list_reply_target_candidates(group_id=10, current_message_id=-50)

    assert [item.message_id for item in candidates] == [-101, -50]
    assert [item.is_current for item in candidates] == [False, True]


def test_reply_target_candidate_preserves_positive_numeric_string_coercion() -> None:
    clear_reply_target_candidates()
    record_reply_target_candidate(group_id=10, message_id="101", sender_id=1, text="候选")

    assert [item.message_id for item in list_reply_target_candidates(group_id=10, current_message_id="101")] == [101]


@pytest.mark.parametrize("message_id", [0, True, False, "not-an-id"])
def test_zero_boolean_and_invalid_message_ids_are_not_reply_candidates(message_id: object) -> None:
    clear_reply_target_candidates()

    record_reply_target_candidate(group_id=10, message_id=message_id, sender_id=1, text="无效候选")

    assert list_reply_target_candidates(group_id=10) == []
    assert list_reply_target_candidates(group_id=10, current_message_id=message_id) == []


def test_negative_reply_candidate_membership_is_group_scoped() -> None:
    clear_reply_target_candidates()
    record_reply_target_candidate(group_id=10, message_id=-101, sender_id=1, text="本群")
    record_reply_target_candidate(group_id=20, message_id=-202, sender_id=2, text="另一群")

    assert [item.message_id for item in list_reply_target_candidates(group_id=10)] == [-101]
    assert list_reply_target_candidates(group_id=10, current_message_id=-202) == []


def test_recent_reply_target_candidates_are_bounded_and_deduplicated() -> None:
    clear_reply_target_candidates()
    for index in range(1, 9):
        record_reply_target_candidate(group_id=10, message_id=100 + index, sender_id=1, text=f"消息 {index}")
    record_reply_target_candidate(group_id=10, message_id=105, sender_id=1, text="重复的消息 5")

    candidates = list_reply_target_candidates(group_id=10)

    assert [item.message_id for item in candidates] == [103, 104, 105, 106, 107, 108]
    assert candidates[0].text == "消息 3"
    assert candidates[2].text == "消息 5"


def test_recent_reply_target_candidates_truncate_long_text() -> None:
    clear_reply_target_candidates()
    record_reply_target_candidate(group_id=10, message_id=101, sender_id=1, text="长" * 300)

    candidates = list_reply_target_candidates(group_id=10)

    assert len(candidates[0].text) == 160
    assert candidates[0].text == "长" * 160


def test_quote_emit_respects_probability_and_cooldown() -> None:
    group_id = 779001
    assert should_emit_quote(group_id, rng=_FixedRng(0.9)) is False
    assert should_emit_quote(group_id, rng=_FixedRng(0.1)) is True


def test_quote_emit_respects_cooldown_within_group() -> None:
    group_id = 779002
    assert should_emit_quote(group_id, rng=_FixedRng(0.1)) is True
    note_quote_emitted(group_id, now=1_000.0)
    assert should_emit_quote(group_id, rng=_FixedRng(0.1), now=1_000.0 + 119) is False
    assert should_emit_quote(group_id, rng=_FixedRng(0.1), now=1_000.0 + 120) is True


def test_quote_emit_requires_valid_group() -> None:
    assert should_emit_quote(None, rng=_FixedRng(0.1)) is False
    assert should_emit_quote(0, rng=_FixedRng(0.1)) is False

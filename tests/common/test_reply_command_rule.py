from __future__ import annotations

from types import SimpleNamespace

import pytest

from pallas.core.shared.reply_command_rule import (
    event_has_reply_target,
    extract_reply_id_from_raw_message,
)


@pytest.mark.parametrize(
    ("raw_message", "expected"),
    [
        ("[reply:id=123] text", 123),
        ("[reply:id=-123] text", -123),
        ("[CQ:reply,id=-123,type=normal] text", -123),
        ("[reply:id=0] text", 0),
        ("[reply:id=--123] text", None),
        ("[CQ:reply,id=--123,type=normal] text", None),
        ("[CQ:reply,id=invalid] text", None),
        ("[CQ:reply,id=-123,", None),
        ("[CQ:reply,id=123x] text", None),
    ],
)
def test_extract_reply_id_from_raw_message_preserves_signed_ids_and_rejects_invalid(
    raw_message: str,
    expected: int | None,
) -> None:
    assert extract_reply_id_from_raw_message(raw_message) == expected


def test_zero_reply_id_keeps_existing_reply_target_routing_semantics() -> None:
    event = SimpleNamespace(reply=None, raw_message="[CQ:reply,id=0]")

    assert event_has_reply_target(event) is True


def test_unclosed_cq_reply_is_not_a_reply_target() -> None:
    event = SimpleNamespace(reply=None, raw_message="[CQ:reply,id=-123,")

    assert event_has_reply_target(event) is False

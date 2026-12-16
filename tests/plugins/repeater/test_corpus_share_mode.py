from __future__ import annotations

from collections import defaultdict, deque
from operator import itemgetter
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest

from pallas.product.sharing_groups import clear_sharing_groups_cache, create_sharing_group


class _Config:
    async def drunkenness(self) -> int:
        return 0


def _persona() -> SimpleNamespace:
    return SimpleNamespace(
        reply_bias=1.0,
        speak_bias=1.0,
        chaos_bias=0.0,
        warmth=0.0,
        assertiveness=0.0,
        bluntness=0.0,
        harsh_msg_ratio=0.0,
        polite_msg_ratio=0.0,
        tone="neutral",
        length_pref="any",
    )


def _pick_first(population, *args, **kwargs):
    if population and isinstance(population[0], int):
        return [population[-1]]
    return [population[0]]


async def _run_context_find(
    monkeypatch,
    *,
    answers,
    to_me: bool = False,
    mode: str = "sharing_groups",
):
    from packages.repeater import responder
    from packages.repeater.responder import Responder
    from pallas.core.foundation.db import Context

    monkeypatch.setattr(
        responder,
        "plugin_config",
        responder.plugin_config.model_copy(update={"corpus_share_mode": mode}),
    )
    group_id = 100
    bot_id = 300
    chat_data = SimpleNamespace(
        group_id=group_id,
        raw_message="ctx_input",
        plain_text="ctx_input",
        keywords="ctx_kw",
        bot_id=bot_id,
        keywords_len=1,
        to_me=to_me,
        is_image=False,
        is_plain_text=True,
    )
    context = Context.model_construct(keywords="ctx_kw", time=1, trigger_count=1, answers=answers, ban=[], clear_time=0)
    reply_dict = defaultdict(lambda: defaultdict(list))
    message_dict = defaultdict(list)
    message_dict[group_id] = []
    recent_topics = defaultdict(lambda: deque(maxlen=16))
    recent_topics[group_id] = deque(maxlen=16)

    with (
        patch(
            "packages.repeater.responder.context_repo.find_by_keywords_for_reply",
            new_callable=AsyncMock,
            return_value=context,
            create=True,
        ),
        patch(
            "packages.repeater.responder.BanManager.find_ban_keywords",
            new_callable=AsyncMock,
            return_value=set(),
        ),
        patch(
            "pallas.product.persona.resolve_persona_for_message",
            new_callable=AsyncMock,
            return_value=_persona(),
        ),
        patch(
            "pallas.product.persona.loader.load_affect_triggers",
            new_callable=AsyncMock,
            return_value=[],
        ),
        patch(
            "packages.repeater.responder.load_feedback_snapshot",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch("packages.repeater.activity_gate.group_has_hosted_activity", return_value=False),
        patch("packages.repeater.responder.random.choices", side_effect=_pick_first),
        patch("packages.repeater.responder.random.choice", side_effect=itemgetter(0)),
        patch("packages.repeater.responder.random.random", return_value=1.0),
    ):
        return await Responder.find_reply_bundle(
            cast("Any", chat_data),
            cast("Any", _Config()),
            reply_dict,
            message_dict,
            recent_topics,
        )


@pytest.mark.asyncio
async def test_corpus_share_mode_sharing_groups_filters_cross_group_answers(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("PALLAS_SHARING_GROUPS_PATH", str(tmp_path / "sharing_groups.json"))
    clear_sharing_groups_cache()
    try:
        create_sharing_group(
            name="互通",
            member_group_ids=[100, 200, 201],
            capabilities={"corpus": True},
        )
        answers = [
            # 组内 2 个群达到 default cross_group_threshold=2，应可合并为候选
            _answer("shared", group_id=200, message="shared_one"),
            _answer("shared", group_id=201, message="shared_two"),
            # 组外 2 个群即使同样达到阈值也不应在相通模式下参与
            _answer("outer", group_id=300, message="outer_one"),
            _answer("outer", group_id=301, message="outer_two"),
        ]
        result = await _run_context_find(monkeypatch, answers=answers)
        assert result is not None
        assert result.answer_keywords == "shared"
        assert set(result.answer_list) <= {"shared_one", "shared_two"}
        assert set(result.message_pool) == {"shared_one", "shared_two"}
    finally:
        clear_sharing_groups_cache()


@pytest.mark.asyncio
async def test_corpus_share_mode_to_me_still_filters_outside_shared_groups(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("PALLAS_SHARING_GROUPS_PATH", str(tmp_path / "sharing_groups.json"))
    clear_sharing_groups_cache()
    try:
        create_sharing_group(name="互通", member_group_ids=[100, 200], capabilities={"corpus": True})
        answers = [
            _answer("shared", group_id=200, message="shared_msg", count=3),
            _answer("outer", group_id=300, message="outer_msg", count=3),
        ]
        result = await _run_context_find(monkeypatch, answers=answers, to_me=True)
        assert result is not None
        assert result.answer_keywords == "shared"
        assert result.answer_list == ["shared_msg"]
        assert result.message_pool == ["shared_msg"]
    finally:
        clear_sharing_groups_cache()


def _answer(keywords: str, *, group_id: int, message: str, count: int = 3):
    from pallas.core.foundation.db import Answer

    return Answer(keywords=keywords, group_id=group_id, count=count, time=1, messages=[message])


def test_repeater_corpus_share_mode_defaults_to_global() -> None:
    from packages.repeater.config import Config

    assert Config().corpus_share_mode == "global"
    assert Config(corpus_share_mode="sharing_groups").corpus_share_mode == "sharing_groups"


@pytest.mark.asyncio
async def test_corpus_share_mode_global_keeps_cross_group_answers(monkeypatch) -> None:
    answers = [
        _answer("shared", group_id=200, message="shared_one"),
        _answer("shared", group_id=201, message="shared_two"),
        _answer("outer", group_id=300, message="outer_one"),
        _answer("outer", group_id=301, message="outer_two"),
    ]
    result = await _run_context_find(monkeypatch, answers=answers, mode="global")
    assert result is not None
    assert set(result.message_pool) == {"shared_one", "shared_two", "outer_one", "outer_two"}

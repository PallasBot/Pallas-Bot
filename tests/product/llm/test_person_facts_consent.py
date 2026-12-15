from pallas.product.llm.memory.consent import (
    can_use_global_person_facts,
    get_consent,
    set_consent,
)
from pallas.product.llm.memory.person_facts import (
    PersonFact,
    freeze_person_fact,
    list_person_facts,
    retrieve_person_facts_for_prompt,
    save_person_fact,
)


def _prompt_fact(
    content: str,
    *,
    fact_id: str,
    confidence: float = 0.5,
    updated_at: int = 1,
    source: str = "conversation",
) -> PersonFact:
    return PersonFact(
        fact_id=fact_id,
        bot_id=1,
        group_id=2,
        user_id=3,
        content=content,
        source=source,
        confidence=confidence,
        updated_at=updated_at,
    )


def _use_prompt_facts(monkeypatch, facts: list[PersonFact]) -> None:
    from pallas.product.llm.memory import consent, person_facts

    monkeypatch.setattr(person_facts, "_read_facts", lambda: facts)
    monkeypatch.setattr(consent, "can_use_global_person_facts", lambda user_id, platform="qq": False)


def test_person_facts_are_group_scoped_until_consent(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(
        "pallas.product.llm.memory.person_facts._store_path",
        lambda: tmp_path / "person_facts.json",
    )
    monkeypatch.setattr(
        "pallas.product.llm.memory.consent._store_path",
        lambda: tmp_path / "person_consent.json",
    )

    fact = save_person_fact(
        bot_id=1,
        group_id=2,
        user_id=3,
        content="喜欢猫",
        source="conversation",
        confidence=0.9,
    )
    assert fact.scope == "group"
    assert len(list_person_facts(bot_id=1, group_id=2, user_id=3)) == 1
    assert not can_use_global_person_facts(3, platform="qq")
    assert get_consent(3, platform="qq").granted is False

    set_consent(3, platform="qq", granted=True, scopes=["stable_preferences"])
    assert can_use_global_person_facts(3, platform="qq")
    frozen = freeze_person_fact(fact.fact_id)
    assert frozen is not None
    assert retrieve_person_facts_for_prompt(bot_id=1, group_id=2, user_id=3) == []


def test_person_fact_query_preserves_group_and_global_consent_filters(monkeypatch, tmp_path) -> None:
    from pallas.product.llm.memory import consent, person_facts

    monkeypatch.setattr(person_facts, "_store_path", lambda: tmp_path / "person_facts.json")
    monkeypatch.setattr(consent, "_store_path", lambda: tmp_path / "person_consent.json")
    save_person_fact(bot_id=1, group_id=2, user_id=3, content="考试时间周五")
    save_person_fact(bot_id=1, group_id=4, user_id=3, content="考试时间周日")
    save_person_fact(bot_id=9, group_id=2, user_id=3, content="考试时间周一")

    assert retrieve_person_facts_for_prompt(
        bot_id=1,
        group_id=2,
        user_id=3,
        query_text="考试时间",
    ) == ["考试时间周五"]

    set_consent(3, platform="qq", granted=True, scopes=["stable_preferences"])
    save_person_fact(
        bot_id=1,
        group_id=0,
        user_id=3,
        content="考试时间周六",
        scope="global",
    )
    assert set(
        retrieve_person_facts_for_prompt(
            bot_id=1,
            group_id=2,
            user_id=3,
            query_text="考试时间",
        )
    ) == {"考试时间周五", "考试时间周六"}

    set_consent(3, platform="qq", granted=False)
    assert retrieve_person_facts_for_prompt(
        bot_id=1,
        group_id=2,
        user_id=3,
        query_text="考试时间",
    ) == ["考试时间周五"]


def test_person_fact_prompt_query_ranks_before_limit_and_has_stable_ties(monkeypatch) -> None:
    from pallas.product.llm.memory import person_facts

    facts = [_prompt_fact(f"无关事实{index}", fact_id=f"noise-{index}") for index in range(8)]
    facts.extend([
        _prompt_fact("考试", fact_id="lower-score", confidence=1),
        _prompt_fact("考试时间周日", fact_id="id-c"),
        _prompt_fact("考试时间周五", fact_id="id-a"),
        _prompt_fact("考试时间周六", fact_id="id-b"),
    ])
    _use_prompt_facts(monkeypatch, facts)

    assert person_facts.retrieve_person_facts_for_prompt(bot_id=1, group_id=2, user_id=3) == [
        fact.content for fact in facts[:8]
    ]
    assert person_facts.retrieve_person_facts_for_prompt(
        bot_id=1,
        group_id=2,
        user_id=3,
        query_text="考试时间",
    ) == ["考试时间周五", "考试时间周六"]


def test_person_fact_prompt_query_breaks_relevance_ties_by_confidence_then_freshness(monkeypatch) -> None:
    from pallas.product.llm.memory import person_facts

    facts = [
        _prompt_fact("考试时间周五", fact_id="lower-confidence", confidence=0.8, updated_at=100),
        _prompt_fact("考试时间周六", fact_id="older", confidence=0.9, updated_at=10),
        _prompt_fact("考试时间周日", fact_id="newer", confidence=0.9, updated_at=20),
    ]
    _use_prompt_facts(monkeypatch, facts)

    assert person_facts.retrieve_person_facts_for_prompt(
        bot_id=1,
        group_id=2,
        user_id=3,
        query_text="考试时间",
    ) == ["考试时间周日", "考试时间周六"]


def test_person_fact_prompt_query_skips_oversized_items_without_truncating(monkeypatch) -> None:
    from pallas.product.llm.memory import person_facts

    facts = [
        _prompt_fact("考试" + "甲" * 119, fact_id="too-long", confidence=1),
        _prompt_fact("考试" + "乙" * 98, fact_id="first", confidence=0.9),
        _prompt_fact("考试" + "丙" * 28, fact_id="does-not-fit", confidence=0.8),
        _prompt_fact("考试" + "丁" * 18, fact_id="fits", confidence=0.7),
    ]
    _use_prompt_facts(monkeypatch, facts)

    result = person_facts.retrieve_person_facts_for_prompt(
        bot_id=1,
        group_id=2,
        user_id=3,
        query_text="考试",
    )

    assert result == [facts[1].content, facts[3].content]
    assert sum(map(len, result)) == 120


def test_person_fact_prompt_query_excludes_duplicate_slots_and_forbidden_names(monkeypatch) -> None:
    from pallas.product.llm.memory import person_facts, retrieve

    facts = [
        _prompt_fact("喜欢猫", fact_id="duplicate"),
        _prompt_fact("喜欢猫。", fact_id="duplicate-punctuation"),
        _prompt_fact("喜欢狗", fact_id="excluded-text"),
        _prompt_fact("希望被叫作阿禾", fact_id="same-slot", source="explicit"),
        _prompt_fact("希望被叫作坏蛋", fact_id="forbidden-preference", source="explicit"),
        _prompt_fact("不喜欢被叫作队长", fact_id="forbidden-name", source="explicit"),
        _prompt_fact("喜欢猫咪", fact_id="kept"),
    ]
    _use_prompt_facts(monkeypatch, facts)
    monkeypatch.setattr(
        retrieve,
        "memory_relevance_score",
        lambda query, *, keywords, content: 1,
    )

    assert person_facts.retrieve_person_facts_for_prompt(
        bot_id=1,
        group_id=2,
        user_id=3,
        query_text="偏好",
        exclude_facts=(
            "喜欢狗",
            "希望被叫作小禾",
            "不喜欢被叫作坏蛋",
            "希望被叫作队长",
        ),
    ) == ["喜欢猫", "喜欢猫咪"]


def test_person_fact_prompt_query_does_not_infer_calling_instruction_from_conversation(monkeypatch) -> None:
    from pallas.product.llm.memory import person_facts, retrieve

    facts = [
        _prompt_fact("希望被叫作阿禾", fact_id="conversation-call-as"),
        _prompt_fact("喜欢猫咪", fact_id="ordinary-fact"),
    ]
    _use_prompt_facts(monkeypatch, facts)
    monkeypatch.setattr(
        retrieve,
        "memory_relevance_score",
        lambda query, *, keywords, content: 1,
    )

    assert person_facts.retrieve_person_facts_for_prompt(
        bot_id=1,
        group_id=2,
        user_id=3,
        query_text="偏好",
    ) == ["喜欢猫咪"]


def test_person_fact_prompt_query_skips_ambiguous_explicit_slot(monkeypatch) -> None:
    from pallas.product.llm.memory import person_facts, retrieve

    facts = [
        _prompt_fact("希望被叫作阿禾", fact_id="call-as-a", source="explicit"),
        _prompt_fact("希望被叫作小禾", fact_id="call-as-b", source="explicit"),
        _prompt_fact("喜欢猫咪", fact_id="ordinary"),
    ]
    _use_prompt_facts(monkeypatch, facts)
    monkeypatch.setattr(
        retrieve,
        "memory_relevance_score",
        lambda query, *, keywords, content: 1,
    )

    assert person_facts.retrieve_person_facts_for_prompt(
        bot_id=1,
        group_id=2,
        user_id=3,
        query_text="偏好",
    ) == ["喜欢猫咪"]


def test_person_fact_prompt_forbidden_name_wins_before_ranking_and_limit(monkeypatch) -> None:
    from pallas.product.llm.memory import person_facts, retrieve

    facts = [
        _prompt_fact("希望被叫作阿禾", fact_id="preferred", confidence=1, updated_at=100, source="explicit"),
        _prompt_fact("不喜欢被叫作阿禾", fact_id="forbidden", confidence=0.1, updated_at=1, source="explicit"),
    ]
    _use_prompt_facts(monkeypatch, facts)
    monkeypatch.setattr(
        retrieve,
        "memory_relevance_score",
        lambda query, *, keywords, content: 100 if content.startswith("希望") else 1,
    )

    assert person_facts.retrieve_person_facts_for_prompt(
        bot_id=1,
        group_id=2,
        user_id=3,
        query_text="阿禾",
        exclude_facts=(),
        limit=1,
    ) == ["不喜欢被叫作阿禾"]

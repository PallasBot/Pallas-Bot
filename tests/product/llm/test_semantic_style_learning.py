from __future__ import annotations

import pytest

from pallas.product.llm import repeater_semantic_style as mod


@pytest.fixture(autouse=True)
def _semantic_style_tmp_store(monkeypatch, tmp_path):
    monkeypatch.setenv("PALLAS_DATA_DIR", str(tmp_path))
    mod.clear_semantic_style_cache_for_tests()
    yield
    mod.clear_semantic_style_cache_for_tests()


def _example(
    example_id: str,
    *,
    bot_id: int = 100,
    group_id: int = 42,
    trigger_text: str = "今天好热",
    reply_text: str = "确实",
    created_at: int = 100,
) -> mod.SemanticStyleExample:
    return mod.SemanticStyleExample(
        example_id=example_id,
        created_at=created_at,
        bot_id=bot_id,
        group_id=group_id,
        scene="group_chat",
        trigger_text=trigger_text,
        reply_text=reply_text,
        label=mod.SemanticStyleLabel(
            interaction_actions=["agree"],
            semantic_relations=["agree"],
            intensity="soft",
            forms=["short"],
            is_reply_pair=True,
            transferable=True,
        ),
        source_kind="human_pair",
        trigger_user_id=11,
        reply_user_id=12,
        pair_relation="quoted",
        behavior_strategy=mod.BehaviorStrategy(
            scene="日常闲聊",
            action="顺着接一句",
            outcome="保持互动",
            trigger="今天好热",
            learning_type="observed",
            count=1,
        ),
    )


def test_learning_groups_list_and_search_across_groups() -> None:
    mod.persist_semantic_style_examples([
        _example("42:101:100", group_id=42, trigger_text="今天好热", reply_text="确实"),
        _example("43:202:100", group_id=43, trigger_text="夜宵吃啥", reply_text="烧烤走起", created_at=200),
    ])

    groups = mod.list_semantic_style_learning_groups()
    assert [(item["bot_id"], item["group_id"], item["scene"]) for item in groups] == [
        (100, 43, "group_chat"),
        (100, 42, "group_chat"),
    ]
    first = groups[0]
    assert first["sample_count"] == 1
    assert first["direct_pair_count"] == 1
    assert first["behavior_strategies"][0]["action"] == "顺着接一句"
    assert len(first["behavior_patterns"]) == 1
    assert first["behavior_patterns"][0]["injectable"] is False

    matched_by_sample = mod.list_semantic_style_learning_groups(query="烧烤")
    assert [item["group_id"] for item in matched_by_sample] == [43]
    matched_by_group = mod.list_semantic_style_learning_groups(query="42")
    assert [item["group_id"] for item in matched_by_group] == [42]
    assert mod.list_semantic_style_learning_groups(query="不存在的短语") == []


def test_update_and_delete_semantic_style_example_rebuild_profiles() -> None:
    mod.persist_semantic_style_examples([
        _example("42:101:100", trigger_text="旧前句", reply_text="旧接话"),
        _example("42:102:100", trigger_text="保留前句", reply_text="保留接话", created_at=200),
    ])

    updated = mod.update_semantic_style_example(
        "42:101:100",
        bot_id=100,
        group_id=42,
        scene="group_chat",
        trigger_text="新前句",
        reply_text="新接话",
    )
    assert updated is not None
    assert updated.trigger_text == "新前句"
    assert updated.reply_text == "新接话"
    examples = mod.list_semantic_style_examples(bot_id=100, group_id=42, scene="group_chat")
    assert {item.example_id: item.trigger_text for item in examples} == {
        "42:101:100": "新前句",
        "42:102:100": "保留前句",
    }
    profile = mod.cached_semantic_style_profile(100, 42, "group_chat")
    assert profile is not None
    assert any(pair.trigger_text == "新前句" and pair.reply_text == "新接话" for pair in profile.direct_pairs)

    assert (
        mod.update_semantic_style_example(
            "missing",
            bot_id=100,
            group_id=42,
            scene="group_chat",
            trigger_text="x",
            reply_text="y",
        )
        is None
    )
    with pytest.raises(ValueError, match="接话不能为空"):
        mod.update_semantic_style_example(
            "42:101:100",
            bot_id=100,
            group_id=42,
            scene="group_chat",
            trigger_text="跟前句",
            reply_text="   ",
        )

    assert mod.delete_semantic_style_example("42:101:100", bot_id=100, group_id=42, scene="group_chat") is True
    assert [
        item.example_id for item in mod.list_semantic_style_examples(bot_id=100, group_id=42, scene="group_chat")
    ] == ["42:102:100"]
    profile = mod.cached_semantic_style_profile(100, 42, "group_chat")
    assert profile is not None
    assert not any(pair.trigger_text == "新前句" for pair in profile.direct_pairs)
    assert mod.delete_semantic_style_example("42:101:100", bot_id=100, group_id=42, scene="group_chat") is False

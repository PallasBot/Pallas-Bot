from pallas.product.llm.sticker_labels import StickerSemanticLabel
from pallas.product.llm.sticker_selector import (
    StickerCandidate,
    rank_sticker_candidates,
    should_refine_with_vision,
)


def label(content_hash: str, **kwargs: object) -> StickerSemanticLabel:
    confidence = float(kwargs.pop("confidence", 0.95))
    return StickerSemanticLabel(
        content_hash=content_hash,
        is_sticker=True,
        confidence=confidence,
        **kwargs,
    )


def test_rank_sticker_candidates_prefers_intent_match_and_is_stable() -> None:
    happy = "a" * 64
    wave = "b" * 64
    ranked = rank_sticker_candidates(
        "emotion:开心 action:挥手",
        [StickerCandidate("[CQ:image,file=wave]", wave), StickerCandidate("[CQ:image,file=happy]", happy)],
        {
            happy: label(happy, emotions=("开心",)),
            wave: label(wave, actions=("挥手",)),
        },
        recent_hashes=(),
    )

    assert [item.content_hash for item in ranked] == [happy, wave]
    assert ranked[0].score > ranked[1].score
    assert "emotion:开心" in ranked[0].reasons


def test_rank_sticker_candidates_avoids_recent_and_non_stickers() -> None:
    preferred = "a" * 64
    recent = "b" * 64
    rejected = "c" * 64
    ranked = rank_sticker_candidates(
        "emotion:开心",
        [
            StickerCandidate("[CQ:image,file=recent]", recent),
            StickerCandidate("[CQ:image,file=rejected]", rejected),
            StickerCandidate("[CQ:image,file=preferred]", preferred),
        ],
        {
            preferred: label(preferred, emotions=("开心",)),
            recent: label(recent, emotions=("开心",)),
            rejected: StickerSemanticLabel(content_hash=rejected, is_sticker=False, confidence=0.99),
        },
        recent_hashes=(recent,),
    )

    assert [item.content_hash for item in ranked] == [preferred]


def test_non_sticker_candidates_are_hard_excluded_before_vision_refinement() -> None:
    rejected = "c" * 64
    ranked = rank_sticker_candidates(
        "emotion:开心",
        [StickerCandidate("[CQ:image,file=rejected]", rejected)],
        {rejected: StickerSemanticLabel(content_hash=rejected, is_sticker=False, confidence=0.99)},
        recent_hashes=(),
    )

    assert ranked == ()
    assert not should_refine_with_vision(ranked, {})


def test_refine_with_vision_for_close_low_confidence_or_missing_labels() -> None:
    first = "a" * 64
    second = "b" * 64
    close = rank_sticker_candidates(
        "emotion:开心",
        [StickerCandidate("a", first), StickerCandidate("b", second)],
        {first: label(first, emotions=("开心",)), second: label(second, emotions=("开心",))},
        recent_hashes=(),
    )
    low_confidence = rank_sticker_candidates(
        "emotion:开心",
        [StickerCandidate("a", first)],
        {first: label(first, emotions=("开心",), confidence=0.2)},
        recent_hashes=(),
    )
    missing = rank_sticker_candidates(
        "emotion:开心",
        [StickerCandidate("a", first)],
        {},
        recent_hashes=(),
    )

    assert should_refine_with_vision(close, {first: label(first), second: label(second)})
    assert should_refine_with_vision(low_confidence, {first: label(first, confidence=0.2)})
    assert should_refine_with_vision(missing, {})


def test_refine_with_vision_skips_clear_high_confidence_leader() -> None:
    first = "a" * 64
    second = "b" * 64
    labels = {
        first: label(first, emotions=("开心",), actions=("挥手",)),
        second: label(second, emotions=("难过",)),
    }
    ranked = rank_sticker_candidates(
        "emotion:开心 action:挥手",
        [StickerCandidate("a", first), StickerCandidate("b", second)],
        labels,
        recent_hashes=(),
    )

    assert not should_refine_with_vision(ranked, labels)


def test_rank_sticker_candidates_adds_semantic_similarity_when_embeddings_match() -> None:
    first = "a" * 64
    second = "b" * 64
    ranked = rank_sticker_candidates(
        "自然语言接梗",
        [StickerCandidate("a", first), StickerCandidate("b", second)],
        {
            first: label(first, emotions=("开心",), embedding=[0.1, 0.9], embedding_model="m1"),
            second: label(second, emotions=("开心",), embedding=[0.95, 0.05], embedding_model="m1"),
        },
        recent_hashes=(),
        query_embedding=[1.0, 0.0],
        embedding_model="m1",
    )

    assert [item.content_hash for item in ranked] == [second, first]
    assert any(reason.startswith("semantic:") for reason in ranked[0].reasons)
    assert ranked[0].score > ranked[1].score


def test_rank_sticker_candidates_skips_semantic_for_other_embedding_model() -> None:
    first = "a" * 64
    second = "b" * 64
    ranked = rank_sticker_candidates(
        "emotion:开心",
        [StickerCandidate("a", first), StickerCandidate("b", second)],
        {
            first: label(first, emotions=("开心",), embedding=[1.0, 0.0], embedding_model="old"),
            second: label(second, emotions=("开心",), embedding_model="old"),
        },
        recent_hashes=(),
        query_embedding=[1.0, 0.0],
        embedding_model="new",
    )

    assert all(not any(reason.startswith("semantic:") for reason in item.reasons) for item in ranked)


def test_select_sticker_candidate_rejects_unrelated_labeled_candidates() -> None:
    from pallas.product.llm.sticker_selector import select_sticker_candidate

    happy = "a" * 64
    ranked = rank_sticker_candidates(
        "emotion:开心",
        [StickerCandidate("a", happy)],
        {happy: label(happy, emotions=("难过",))},
        recent_hashes=(),
    )
    assert select_sticker_candidate("emotion:开心", ranked) is None


def test_select_sticker_candidate_keeps_missing_label_lazy_path() -> None:
    from pallas.product.llm.sticker_selector import select_sticker_candidate

    first = "a" * 64
    ranked = rank_sticker_candidates(
        "emotion:开心",
        [StickerCandidate("a", first)],
        {},
        recent_hashes=(),
    )
    selected = select_sticker_candidate("emotion:开心", ranked)
    assert selected is not None
    assert selected.content_hash == first


def test_select_sticker_candidate_handles_negative_matched_score() -> None:
    from pallas.product.llm.sticker_selector import select_sticker_candidate

    first = "a" * 64
    ranked = rank_sticker_candidates(
        "emotion:开心 usage:触发词",
        [StickerCandidate("a", first)],
        {first: label(first, emotions=("开心",), avoid=("触发词",))},
        recent_hashes=(),
    )
    assert ranked[0].score < 0
    selected = select_sticker_candidate("emotion:开心 usage:触发词", ranked)
    assert selected is not None
    assert selected.content_hash == first


def test_select_sticker_candidate_uses_weighted_top_when_close() -> None:
    import random

    from pallas.product.llm.sticker_selector import select_sticker_candidate

    first = "a" * 64
    second = "b" * 64
    ranked = rank_sticker_candidates(
        "emotion:开心",
        [StickerCandidate("a", first), StickerCandidate("b", second)],
        {first: label(first, emotions=("开心",)), second: label(second, emotions=("开心",))},
        recent_hashes=(),
    )
    chosen = {
        select_sticker_candidate("emotion:开心", ranked, rng=random.Random(seed)).content_hash for seed in range(10)
    }
    assert chosen == {first, second}

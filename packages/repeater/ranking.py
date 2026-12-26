import random
from dataclasses import dataclass
from itertools import islice

from pallas.core.foundation.db import Answer
from pallas.product.persona.model import ResolvedPersona

from .repeat_teach import recent_human_messages


@dataclass(frozen=True)
class RankingContext:
    persona: ResolvedPersona
    mode: str
    group_activity: float
    recent_sent: list[str]
    recent_message: list[str]


class ReplyRanking:
    @classmethod
    def rank_answers(cls, answers: list[Answer], context: RankingContext, rng=random) -> tuple[Answer, str, str]:
        from pallas.product.persona.group_expression_profile import GroupReplyShapeHint

        profile = getattr(context.persona, "group_expression_profile", None)
        shape = getattr(profile, "reply_shape", GroupReplyShapeHint())
        triggers = list(getattr(context.persona, "affect_triggers", []) or [])
        weights = [
            cls._answer_weight_for_mode(
                answer,
                context.persona,
                recent_sent=context.recent_sent,
                recent_message=context.recent_message,
                affect_triggers=triggers,
                mode=context.mode,
                reply_shape=shape,
            )
            for answer in answers
        ]
        chosen = rng.choices(answers, weights=weights)[0]
        text, path = cls._pick_answer_text(
            chosen,
            mode=context.mode,
            recent_message=context.recent_message,
            recent_sent=context.recent_sent,
            group_activity=context.group_activity,
            persona=context.persona,
            rng=rng,
        )
        return chosen, text, path

    @classmethod
    def _group_activity_score(cls, group_msgs: list) -> float:
        if not group_msgs:
            return 0.0
        recent = list(islice(recent_human_messages(group_msgs, cls._repeat_ignore_user_ids()), 12))
        if not recent:
            return 0.0
        unique_users = {int(uid) for msg in recent if (uid := getattr(msg, "user_id", None)) is not None}
        activity = min(len(recent), 12) / 12.0
        diversity = min(len(unique_users), 5) / 5.0
        return round(activity * 0.7 + diversity * 0.3, 3)

    @classmethod
    def _choose_reply_mode(cls, persona, *, group_activity: float, to_me: bool) -> str:
        if to_me:
            return "normal"
        chaos = float(getattr(persona, "chaos_bias", 0.0) or 0.0)
        reply_bias = float(getattr(persona, "reply_bias", 1.0) or 1.0)
        warmth = float(getattr(persona, "warmth", 0.0) or 0.0)
        assertiveness = float(getattr(persona, "assertiveness", 0.0) or 0.0)
        if chaos >= 0.72 and group_activity >= cls.GHOST_ACTIVITY_THRESHOLD:
            return "ghost"
        if (
            chaos <= 0.18
            and group_activity >= cls.GOD_ACTIVITY_THRESHOLD
            and (reply_bias >= 1.0 or warmth >= 0.08 or assertiveness >= 0.08)
        ):
            return "god"
        return "normal"

    @classmethod
    def _roll_active_mode(cls, mode: str, rng=random) -> str:
        """符合人格条件后再掷一次骰子决定是否真的入戏，让神鬼时有时无。"""
        if mode == "god":
            return "god" if rng.random() < cls.GOD_MODE_PROBABILITY else "normal"
        if mode == "ghost":
            return "ghost" if rng.random() < cls.GHOST_MODE_PROBABILITY else "normal"
        return mode

    @classmethod
    def _sample_mode_multiplier(cls, text: str, *, mode: str, recent_message: list[str], persona) -> float:
        plain = (text or "").strip()
        if not plain:
            return 0.05
        length = len(plain)
        chaos = float(getattr(persona, "chaos_bias", 0.0) or 0.0)
        bluntness = float(getattr(persona, "bluntness", 0.0) or 0.0)
        warmth = float(getattr(persona, "warmth", 0.0) or 0.0)
        assertiveness = float(getattr(persona, "assertiveness", 0.0) or 0.0)
        recent_hits = recent_message.count(plain)
        if mode == "god":
            # 神＝挑「贴切、像样」的语料，不再因为某句正在群里刷就加权跟读。
            multiplier = 1.0
            if length <= 18:
                multiplier *= 1.08
            if warmth > 0:
                multiplier *= 1.0 + min(warmth, 0.4) * 0.18
            if assertiveness > 0:
                multiplier *= 1.0 + min(assertiveness, 0.4) * 0.12
            return max(0.05, multiplier)
        if mode == "ghost":
            multiplier = 1.0 + chaos * 0.35
            if length <= 8:
                multiplier *= 1.35 + chaos * 0.35
            elif length >= 20:
                multiplier *= max(0.7, 1.0 - chaos * 0.3)
            if recent_hits == 0:
                multiplier *= 1.08
            if bluntness > 0:
                multiplier *= 1.0 + min(bluntness, 0.5) * 0.2
            return max(0.05, multiplier)
        return 1.0

    @classmethod
    def _ghost_candidate_rank(cls, text: str) -> tuple[int, int, int]:
        plain = (text or "").strip()
        if not plain:
            return (-1, -99, -99)
        short_bonus = 2 if len(plain) <= 8 else (1 if len(plain) <= 14 else 0)
        odd_markers = ("寄", "草", "笑死", "有点", "这什么", "怎么个事", "什么鬼")
        odd_bonus = sum(1 for token in odd_markers if token in plain)
        punct_bonus = sum(1 for token in ("?", "？", "!", "！", "~", "…") if token in plain)
        return (short_bonus + odd_bonus + punct_bonus, -len(plain), odd_bonus)

    @classmethod
    def _collect_mode_candidate_pool(
        cls,
        answer: Answer,
        *,
        mode: str,
        recent_message: list[str],
    ) -> list[str]:
        base_pool: list[str] = []
        for sample in answer.messages:
            text = sample.removeprefix("牛牛").strip()
            if text and text not in base_pool:
                base_pool.append(text)
        if mode == "god":
            # 神不跟读群里此刻在刷的原话；优先挑短而干净、未在刷屏的语料。
            live = {str(text or "").strip() for text in recent_message if str(text or "").strip()}
            fresh = [text for text in base_pool if text not in live]
            return fresh or base_pool
        if mode == "ghost":
            return sorted(base_pool, key=cls._ghost_candidate_rank, reverse=True)
        return base_pool

    @classmethod
    def _answer_weight_for_mode(
        cls,
        answer: Answer,
        persona,
        *,
        recent_sent: list[str],
        recent_message: list[str],
        affect_triggers,
        mode: str,
        reply_shape=None,
    ) -> float:
        from pallas.product.persona.scorer import (
            answer_popularity_multiplier,
            freshness_multiplier,
            message_weight_multiplier,
        )

        base = min(answer.count, 10) + answer._topical * cls.TOPICS_IMPORTANCE
        if mode != "ghost":
            base *= answer_popularity_multiplier(answer.count, persona)
        elif answer.count >= 4:
            base *= max(0.75, 1.0 - min(answer.count, 10) * 0.04)
        mults = []
        for sample in answer.messages:
            text = sample.removeprefix("牛牛")
            sample_weight = (
                message_weight_multiplier(
                    text,
                    persona,
                    affect_triggers=affect_triggers,
                    reply_shape=reply_shape,
                )
                * freshness_multiplier(text, recent_sent, persona=persona)
                * cls._sample_mode_multiplier(
                    text,
                    mode=mode,
                    recent_message=recent_message,
                    persona=persona,
                )
            )
            mults.append(sample_weight)
        factor = max(mults) if mults else 1.0
        samples = [sample.removeprefix("牛牛").strip() for sample in answer.messages if sample.strip()]
        if samples and all(sample.startswith("[CQ:image,") for sample in samples):
            factor *= max(1.0, float(cls.IMAGE_CANDIDATE_WEIGHT))
        if mode == "god":
            factor *= 1.18
        elif mode == "ghost":
            factor *= 1.12
        return max(0.05, base * factor)

    @classmethod
    def _pick_answer_text(
        cls,
        answer: Answer,
        *,
        mode: str,
        recent_message: list[str],
        recent_sent: list[str],
        group_activity: float,
        persona,
        rng=random,
    ) -> tuple[str, str]:
        pool = cls._collect_mode_candidate_pool(answer, mode=mode, recent_message=recent_message)
        if not pool:
            pool = [sample.removeprefix("牛牛").strip() for sample in answer.messages if sample.strip()]
        if not pool:
            return "", "default"
        # 硬约束：最近 DUPLICATE_REPLY 条说过的一律排除，宁可不接也不复读自己。
        fresh = [text for text in pool if text not in recent_sent]
        if not fresh:
            return "", "default"
        if mode == "god":
            return fresh[0], "god_pool"
        if mode == "ghost":
            chaos = float(getattr(persona, "chaos_bias", 0.0) or 0.0)
            if group_activity >= cls.GHOST_PICK_ACTIVITY_THRESHOLD and chaos >= 0.72:
                return fresh[0], "ghost_pool"
        return rng.choice(fresh), "default"

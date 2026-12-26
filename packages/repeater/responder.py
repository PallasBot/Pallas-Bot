import asyncio
import hashlib
import random
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from itertools import islice
from typing import TYPE_CHECKING

from nonebot import get_bots, logger
from nonebot.adapters.onebot.v11 import Message

from pallas.core.foundation.config import BotConfig
from pallas.core.foundation.db import Answer, Context
from pallas.core.foundation.db.context_repo_access import context_repo
from pallas.core.foundation.db.pool_budget import is_pg_pool_timeout_error, pg_pool_under_pressure
from pallas.core.platform.ingress.hotpath_metrics import BUNDLE_REJECTIONS, record_bundle_stages, record_reply_decision
from pallas.core.platform.ingress.repeater_timeline import mark
from pallas.core.platform.shard.repeater_ingress_metrics import record_repeater_reply_selection
from pallas.product.persona.group_expression_profile import GroupReplyShapeHint
from pallas.product.persona.model import ResolvedPersona
from pallas.product.persona.scorer import freshness_multiplier, message_weight_multiplier

from .ban_manager import BanManager
from .config import get_repeater_config
from .message_payload import parse_replayable_message, replay_blocked
from .opportunity_trace import append_repeater_opportunity_trace
from .repeat_teach import is_forced_repeat_teaching, recent_human_messages
from .topic_utils import filtered_recent_topics

if TYPE_CHECKING:
    from .model import ChatData


plugin_config = get_repeater_config()


async def expand_if_truncated(chat: "ChatData", context: Context, started: float, min_count: int) -> Context | None:
    from pallas.product.corpus.find_cache import reply_db_fail_active
    from pallas.product.corpus.reply_perf_config import reply_answers_cap, reply_query_caps

    from .bundle_lookup import repeater_bundle_timeout_sec

    keywords = chat.keywords
    _, cap = reply_query_caps(keywords)
    if len(context.answers) != cap or cap >= reply_answers_cap():
        return None
    expand = getattr(context_repo, "expand_reply_snapshot", None)
    if not callable(expand):
        return None
    # PG 按次数降序取样，末条低于门槛时同一快照的后续行也不合格。
    if context.answers[-1].count < min_count:
        record_reply_decision("bundle_expand_skip_count")
        return None
    limit = repeater_bundle_timeout_sec()
    remaining = limit - (time.perf_counter() - started) if limit else 1.0
    if remaining < 0.2 or pg_pool_under_pressure(threshold=0.25) or reply_db_fail_active(keywords):
        chat.reply_query_unavailable = True
        return None
    try:
        async with asyncio.timeout(min(0.15, remaining / 2)):
            return await expand(keywords)
    except Exception as exc:
        if not isinstance(exc, TimeoutError) and not is_pg_pool_timeout_error(exc):
            raise
        chat.reply_query_unavailable = True
        record_reply_decision("bundle_expand_timeout")
        return None


def corpus_scope(group_id: int) -> tuple[int, ...] | None:
    if plugin_config.corpus_share_mode == "group_only":
        # 空元组禁止所有外群来源，缓存与单成员互通组分开。
        return ()
    if plugin_config.corpus_share_mode != "sharing_groups":
        return None
    from pallas.product.sharing_groups import resolve_shared_group_ids

    return tuple(sorted(resolve_shared_group_ids(group_id, "corpus")))


def scope_token(scope: tuple[int, ...] | None) -> str:
    if scope is None:
        return "global"
    return hashlib.blake2b(repr(scope).encode(), digest_size=16).hexdigest()


def eligible_samples(
    answer: Answer, chat_data: "ChatData", recent_message: list[str], recent_sent: list[str]
) -> list[str]:
    foreign = answer.group_id != chat_data.group_id
    allowed = []
    for sample in answer.messages:
        text = sample.removeprefix("牛牛").strip()
        if not text or text in recent_sent or "\n" in sample or "[CQ:xml" in sample:
            continue
        if foreign and "[CQ:at," in sample:
            continue
        if chat_data.is_image and "[CQ:" not in sample:
            continue
        if sample.startswith("牛牛") and (not chat_data.to_me or len(sample) <= 6):
            continue
        if answer.count < 3 and text in recent_message:
            continue
        if "[CQ:" in text and parse_replayable_message(text) is None:
            continue
        if not replay_blocked(sample, chat_data.bot_id, chat_data.group_id):
            allowed.append(sample)
    return allowed


@dataclass(frozen=True)
class ReplyBundle:
    """一次 context 检索结果；fanout 时各牛从 message_pool 轻量随机，不再重复查库。"""

    answer_list: list[str]
    answer_keywords: str
    message_pool: list[str]
    reply_mode: str = "normal"
    reply_source: str = "same_group"
    recent_hit: bool = False
    repeat_hit: bool = False
    pick_path: str = "default"
    corpus_token: str = "global"


@dataclass
class PreparedReplies:
    messages: list[Message]
    confirm: Callable[[Message], Awaitable[None]]
    pre_keywords: str
    reply_keywords: str
    corpus_token: str | None = "global"
    source_message_id: int | None = None
    continuous_repeat: bool = False
    reply_source: str = "same_group"

    async def __aiter__(self):
        for message in self.messages:
            yield message


class Responder:
    """回复决策模块，负责根据上下文检索候选回答并选择最终回复"""

    NON_PLAIN_CORPUS_SKIP_LEN = 256
    SHORT_PLAIN_SKIP_LEN = 2
    EMPTY_KEYWORDS_PLAIN_SKIP_LEN = 4
    ANSWER_THRESHOLD = plugin_config.answer_threshold
    ANSWER_THRESHOLD_WEIGHTS = plugin_config.answer_threshold_weights
    TOPICS_SIZE = plugin_config.topics_size
    TOPICS_IMPORTANCE = plugin_config.topics_importance
    IMAGE_CANDIDATE_WEIGHT = plugin_config.image_candidate_weight
    CROSS_GROUP_THRESHOLD = plugin_config.cross_group_threshold
    REPEAT_THRESHOLD = plugin_config.repeat_threshold
    DUPLICATE_REPLY = plugin_config.duplicate_reply

    SPLIT_PROBABILITY = plugin_config.split_probability

    SAVE_RESERVED_SIZE = plugin_config.save_reserved_size
    GOD_ACTIVITY_THRESHOLD = 0.6
    GHOST_ACTIVITY_THRESHOLD = 0.45
    GHOST_PICK_ACTIVITY_THRESHOLD = 0.72
    # 神鬼是偶发风味：大多数回复仍走 normal，符合人格条件时也只按概率「入戏」，
    # 避免在活跃群里几乎必进特殊模式而显得整天在复读/无厘头。
    GOD_MODE_PROBABILITY = 0.3
    GHOST_MODE_PROBABILITY = 0.3

    ANSWER_THRESHOLD_CHOICE_LIST = list(
        range(ANSWER_THRESHOLD - len(ANSWER_THRESHOLD_WEIGHTS) + 1, ANSWER_THRESHOLD + 1)
    )
    BLACKLIST_FLAG = 114514
    REPLY_FLAG = "[PallasBot: Reply]"

    @staticmethod
    def _repeat_ignore_user_ids() -> set[int]:
        ids = {int(b.self_id) for b in get_bots().values()}
        ids.update(plugin_config.repeat_ignore_user_ids)
        return ids

    @staticmethod
    def _group_activity_score(group_msgs: list) -> float:
        if not group_msgs:
            return 0.0
        recent = list(islice(recent_human_messages(group_msgs, Responder._repeat_ignore_user_ids()), 12))
        if not recent:
            return 0.0
        unique_users = {int(uid) for msg in recent if (uid := getattr(msg, "user_id", None)) is not None}
        activity = min(len(recent), 12) / 12.0
        diversity = min(len(unique_users), 5) / 5.0
        return round(activity * 0.7 + diversity * 0.3, 3)

    @staticmethod
    def _choose_reply_mode(persona, *, group_activity: float, to_me: bool) -> str:
        if to_me:
            return "normal"
        chaos = float(getattr(persona, "chaos_bias", 0.0) or 0.0)
        reply_bias = float(getattr(persona, "reply_bias", 1.0) or 1.0)
        warmth = float(getattr(persona, "warmth", 0.0) or 0.0)
        assertiveness = float(getattr(persona, "assertiveness", 0.0) or 0.0)
        if chaos >= 0.72 and group_activity >= Responder.GHOST_ACTIVITY_THRESHOLD:
            return "ghost"
        if (
            chaos <= 0.18
            and group_activity >= Responder.GOD_ACTIVITY_THRESHOLD
            and (reply_bias >= 1.0 or warmth >= 0.08 or assertiveness >= 0.08)
        ):
            return "god"
        return "normal"

    @staticmethod
    def _roll_active_mode(mode: str) -> str:
        """符合人格条件后再掷一次骰子决定是否真的入戏，让神鬼时有时无。"""
        if mode == "god":
            return "god" if random.random() < Responder.GOD_MODE_PROBABILITY else "normal"
        if mode == "ghost":
            return "ghost" if random.random() < Responder.GHOST_MODE_PROBABILITY else "normal"
        return mode

    @staticmethod
    def _sample_mode_multiplier(text: str, *, mode: str, recent_message: list[str], persona) -> float:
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

    @staticmethod
    def _ghost_candidate_rank(text: str) -> tuple[int, int, int]:
        plain = (text or "").strip()
        if not plain:
            return (-1, -99, -99)
        short_bonus = 2 if len(plain) <= 8 else (1 if len(plain) <= 14 else 0)
        odd_markers = ("寄", "草", "笑死", "有点", "这什么", "怎么个事", "什么鬼")
        odd_bonus = sum(1 for token in odd_markers if token in plain)
        punct_bonus = sum(1 for token in ("?", "？", "!", "！", "~", "…") if token in plain)
        return (short_bonus + odd_bonus + punct_bonus, -len(plain), odd_bonus)

    @staticmethod
    def _collect_mode_candidate_pool(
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
            return sorted(base_pool, key=Responder._ghost_candidate_rank, reverse=True)
        return base_pool

    @staticmethod
    def _answer_weight_for_mode(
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

        base = min(answer.count, 10) + answer._topical * Responder.TOPICS_IMPORTANCE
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
                * Responder._sample_mode_multiplier(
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
            factor *= max(1.0, float(Responder.IMAGE_CANDIDATE_WEIGHT))
        if mode == "god":
            factor *= 1.18
        elif mode == "ghost":
            factor *= 1.12
        return max(0.05, base * factor)

    @staticmethod
    def _pick_answer_text(
        answer: Answer,
        *,
        mode: str,
        recent_message: list[str],
        recent_sent: list[str],
        group_activity: float,
        persona,
    ) -> tuple[str, str]:
        pool = Responder._collect_mode_candidate_pool(answer, mode=mode, recent_message=recent_message)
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
            if group_activity >= Responder.GHOST_PICK_ACTIVITY_THRESHOLD and chaos >= 0.72:
                return fresh[0], "ghost_pool"
        return random.choice(fresh), "default"

    @staticmethod
    def evaluate_llm_candidate_text(
        text: str,
        *,
        base_score: float,
        min_score: float,
        recent_sent: list[str] | None = None,
        persona: ResolvedPersona | None = None,
        affect_triggers: list[dict] | None = None,
        reply_mode: str = "normal",
    ) -> tuple[bool, float]:
        plain = str(text or "").strip()
        if not plain:
            return False, 0.0
        score = max(0.0, float(base_score))
        if persona is not None:
            expression_profile = getattr(persona, "group_expression_profile", None)
            reply_shape = getattr(expression_profile, "reply_shape", GroupReplyShapeHint())
            score *= message_weight_multiplier(plain, persona, affect_triggers=affect_triggers, reply_shape=reply_shape)
            score *= freshness_multiplier(plain, recent_sent or [], persona=persona)
        mode = str(reply_mode or "normal").strip().lower()
        try:
            from pallas.product.llm.kernel.models import normalize_conversation_mode
            from pallas.product.persona.affect_kernel import (
                affect_contract_to_constraints,
                build_persona_affect_contract,
            )

            contract = build_persona_affect_contract(persona, mode=normalize_conversation_mode(mode))
            constraints = affect_contract_to_constraints(contract)
            if constraints.max_length and len(plain) > constraints.max_length:
                score *= 0.85
            if constraints.min_length and len(plain) < constraints.min_length:
                score *= 0.9
        except Exception:
            pass
        if mode == "ghost":
            if len(plain) <= 8:
                score *= 1.12
            if "？" in plain or "!" in plain or "！" in plain or "?" in plain:
                score *= 1.08
        elif mode == "god":
            if len(plain) > 18:
                score *= 0.92
            if recent_sent and plain in recent_sent:
                score *= 0.85
        if recent_sent and plain in recent_sent:
            score *= 0.3
        return score >= float(min_score), score

    @staticmethod
    def should_skip_context_lookup(chat_data: "ChatData", keywords: str) -> bool:
        if getattr(chat_data, "is_plain_text", False):
            if getattr(chat_data, "to_me", False):
                return False
            plain = str(getattr(chat_data, "plain_text", "") or "").strip()
            keywords_len = int(getattr(chat_data, "keywords_len", 0) or 0)
            if keywords_len == 0:
                return 0 < len(plain) <= Responder.EMPTY_KEYWORDS_PLAIN_SKIP_LEN
            if keywords_len == 1:
                return 0 < len(plain) <= Responder.SHORT_PLAIN_SKIP_LEN
            return False
        plain = str(getattr(chat_data, "plain_text", "") or "").strip()
        # 纯 CQ / 媒体消息没有可复用的语义，直接跳过语料 miss。
        if not plain:
            return True
        if getattr(chat_data, "keywords_len", 0) != 0:
            return False
        return len(keywords) >= Responder.NON_PLAIN_CORPUS_SKIP_LEN

    @staticmethod
    async def answer(
        chat_data: "ChatData",
        config: BotConfig,
        reply_dict,
        reply_lock,
        recent_topics,
        topics_lock,
    ) -> PreparedReplies | None:
        """
        回复这句话，可能会分多次回复，也可能不回复
        """
        # 不回复太短的对话，大部分是“？”、“草”
        if chat_data.is_plain_text and len(chat_data.plain_text) < 2:
            return None

        from .message_store import MessageStore

        bundle = await Responder.find_reply_bundle(
            chat_data, config, reply_dict, MessageStore._message_dict, recent_topics
        )
        if not bundle:
            return None

        return await Responder.answer_from_bundle(
            bundle,
            chat_data,
            config,
            reply_dict,
            reply_lock,
            recent_topics,
            topics_lock,
        )

    @staticmethod
    def recent_reply_history(records: list[dict]) -> list[dict]:
        """按回复轮次倒查，分段共享一轮，分隔标记不作为回复。"""
        remaining = Responder.DUPLICATE_REPLY
        if remaining <= 0:
            return []
        recent = []
        has_content = False
        for row in reversed(records):
            if row.get("reply") == Responder.REPLY_FLAG:
                if not has_content:
                    continue
                has_content = False
                remaining -= 1
                if remaining <= 0:
                    break
            elif row.get("reply"):
                has_content = True
                recent.append(row)
        return recent[::-1]

    @staticmethod
    async def answer_from_bundle(
        bundle: ReplyBundle,
        chat_data: "ChatData",
        config: BotConfig,
        reply_dict,
        reply_lock,
        recent_topics,
        topics_lock,
        *,
        plan: tuple[list[str], str] | None = None,
    ) -> PreparedReplies | None:
        answer_list, answer_keywords = plan if plan is not None else (bundle.answer_list, bundle.answer_keywords)
        if not answer_list:
            return None

        replayable_answers = []
        for item in answer_list:
            message = parse_replayable_message(item)
            if message is not None and not replay_blocked(message, chat_data.bot_id, chat_data.group_id):
                replayable_answers.append((item, message))
        if not replayable_answers:
            record_reply_decision("reply_skip_unplayable")
            return None

        group_id = chat_data.group_id
        bot_id = chat_data.bot_id
        group_bot_replies = reply_dict[group_id][bot_id]

        raw_message = chat_data.raw_message
        keywords = chat_data.keywords

        async with reply_lock:
            if bundle.pick_path != "continuous_repeat":
                recent = {row["reply"].strip() for row in Responder.recent_reply_history(group_bot_replies)}
                if any(item.strip() in recent for item, _ in replayable_answers):
                    record_reply_decision("reply_skip_recent")
                    return None

        first = True

        async def confirm(message: Message) -> None:
            nonlocal first
            text = str(message)
            async with reply_lock:
                history = reply_dict[group_id][bot_id]
                base = {"time": int(time.time()), "pre_raw_message": raw_message, "pre_keywords": keywords}
                if first:
                    history.append({**base, "reply": Responder.REPLY_FLAG, "reply_keywords": Responder.REPLY_FLAG})
                    first = False
                history.append({**base, "reply": text, "reply_keywords": answer_keywords})
                del history[: -Responder.SAVE_RESERVED_SIZE]
            async with topics_lock:
                if "[CQ:" not in text:
                    recent_topics[group_id] += filtered_recent_topics(answer_keywords.split(" "))
                recent_topics[group_id] += filtered_recent_topics(chat_data._keywords_list)

        token = None if bundle.pick_path == "continuous_repeat" else bundle.corpus_token
        return PreparedReplies(
            [msg for _, msg in replayable_answers],
            confirm,
            keywords,
            answer_keywords,
            token,
            source_message_id=getattr(chat_data, "message_id", None),
            continuous_repeat=bundle.pick_path == "continuous_repeat",
            reply_source=bundle.reply_source,
        )

    @staticmethod
    async def find_reply_bundle(
        chat_data: "ChatData",
        config: BotConfig,
        reply_dict,
        message_dict,
        recent_topics,
    ) -> ReplyBundle | None:
        found = await Responder._context_find_with_pool(chat_data, config, reply_dict, message_dict, recent_topics)
        if not found:
            return None
        return found

    @staticmethod
    async def _context_find(
        chat_data: "ChatData",
        config: BotConfig,
        reply_dict,
        message_dict,
        recent_topics,
    ) -> tuple[list[str], str] | None:
        found = await Responder._context_find_with_pool(chat_data, config, reply_dict, message_dict, recent_topics)
        if not found:
            return None
        return found.answer_list, found.answer_keywords

    @staticmethod
    async def reply_post_proc(
        raw_message: str, new_msg: str, bot_id: int, group_id: int, reply_dict, reply_lock
    ) -> bool:
        """
        对 bot 回复的消息进行后处理，将缓存替换为处理后的消息
        """

        if raw_message == new_msg:
            return True

        async with reply_lock:
            reply_data = reply_dict[group_id][bot_id][::-1]
            for item in reply_data:
                if item["reply"] == raw_message:
                    item["reply"] = new_msg
                    return True
        return False

    @staticmethod
    def repeat_bundle(chat_data: "ChatData", reply_dict, message_dict) -> tuple[bool, ReplyBundle | None]:
        """判定是否形成复读，返回 (是否命中复读分支, 应发送的 bundle)。"""
        cfg = plugin_config.for_group(chat_data.group_id)
        if not cfg.repeater_repeat_enabled:
            return False, None
        group_id = chat_data.group_id
        raw_message = chat_data.raw_message
        if not is_forced_repeat_teaching(
            chat_data, message_dict.get(group_id, []), repeat_threshold=cfg.repeat_threshold
        ):
            return False, None
        group_bot_replies = reply_dict[group_id][chat_data.bot_id]
        if group_bot_replies and group_bot_replies[-1]["reply"] == raw_message:
            # 复读过一次就不再回复这句话了
            return True, None
        keywords = chat_data.keywords
        return True, ReplyBundle(
            answer_list=[raw_message],
            answer_keywords=keywords,
            message_pool=[raw_message],
            reply_mode="normal",
            reply_source="same_group",
            recent_hit=True,
            repeat_hit=True,
            pick_path="continuous_repeat",
        )

    @staticmethod
    async def _context_find_with_pool(
        chat_data: "ChatData",
        config: BotConfig,
        reply_dict,
        message_dict,
        recent_topics,
    ) -> ReplyBundle | None:
        group_id = chat_data.group_id
        raw_message = chat_data.raw_message
        bot_id = chat_data.bot_id
        group_msgs = message_dict.get(group_id, [])

        repeat_hit, repeat_bundle = Responder.repeat_bundle(chat_data, reply_dict, message_dict)
        if repeat_hit:
            return repeat_bundle
        cfg = plugin_config.for_group(group_id)
        if not cfg.repeater_answer_enabled:
            return None

        plain_text = str(getattr(chat_data, "plain_text", "") or "").strip()
        if not getattr(chat_data, "is_plain_text", False) and not plain_text:
            mark(chat_data, "lookup", "no_text")
            record_reply_decision("reply_skip_context")
            return None

        keywords = chat_data.keywords
        if not keywords:
            mark(chat_data, "lookup", "no_keywords")
            record_reply_decision("reply_skip_context")
            return None
        if Responder.should_skip_context_lookup(chat_data, keywords):
            mark(chat_data, "lookup", "context")
            record_reply_decision("reply_skip_context")
            logger.debug(
                "repeater.skip_context_lookup group_id={} bot_id={} raw_len={} kw_len={}",
                group_id,
                bot_id,
                len(raw_message),
                len(keywords),
            )
            return None

        if pg_pool_under_pressure(threshold=0.55):
            chat_data.reply_query_unavailable = True
            mark(chat_data, "lookup", "pg")
            record_reply_decision("reply_skip_pg")
            logger.debug(
                "repeater.skip_reply_context pg_pool_pressure group_id={} bot_id={} kw_len={}",
                group_id,
                bot_id,
                len(keywords),
            )
            return None

        scope = corpus_scope(group_id)
        find_reply = getattr(context_repo, "find_local_for_reply", None) if scope == () else None
        if not callable(find_reply):
            find_reply = getattr(context_repo, "find_by_keywords_for_reply", None)
        t_db = time.perf_counter()
        try:
            if callable(find_reply):
                context = await find_reply(keywords)
            else:
                context = await context_repo.find_by_keywords(keywords)
        except Exception as exc:
            if is_pg_pool_timeout_error(exc):
                chat_data.reply_query_unavailable = True
                record_reply_decision("reply_skip_db_timeout")
                mark(chat_data, "lookup", "db_timeout")
                logger.debug(
                    "repeater.skip_reply_context db_timeout group_id={} bot_id={} kw_len={}",
                    group_id,
                    bot_id,
                    len(keywords),
                )
                return None
            raise
        db_find_ms = (time.perf_counter() - t_db) * 1000.0
        mark(chat_data, "db_find", "found" if context else "none")

        if not context:
            record_bundle_stages(outcome="db_miss", db_find_ms=db_find_ms)
            return None

        from pallas.product.persona import resolve_persona_for_message
        from pallas.product.persona.scorer import scaled_answer_threshold

        from .activity_gate import group_has_hosted_activity

        t_persona = time.perf_counter()
        persona = await resolve_persona_for_message(
            bot_id,
            group_id,
            str(getattr(chat_data, "plain_text", "") or chat_data.raw_message or ""),
        )
        expression_profile = getattr(persona, "group_expression_profile", None)
        reply_shape = getattr(expression_profile, "reply_shape", GroupReplyShapeHint())
        persona_ms = (time.perf_counter() - t_persona) * 1000.0
        affect_triggers = list(getattr(persona, "affect_triggers", []) or [])
        affect_ms = 0.0
        in_hosted_activity = group_has_hosted_activity(group_id) and not chat_data.to_me
        group_activity = Responder._group_activity_score(group_msgs)
        reply_mode = Responder._roll_active_mode(
            Responder._choose_reply_mode(
                persona,
                group_activity=group_activity,
                to_me=chat_data.to_me,
            )
        )

        is_drunk = await config.drunkenness() > 0

        if is_drunk:
            answer_count_threshold = 1
        else:
            weights = cfg.answer_threshold_weights
            choices = range(cfg.answer_threshold - len(weights) + 1, cfg.answer_threshold + 1)
            answer_count_threshold = random.choices(choices, weights=weights)[0]
            from .model import ChatData

            if chat_data.keywords_len == ChatData._keywords_size:
                answer_count_threshold -= 1

        answer_count_threshold = scaled_answer_threshold(
            answer_count_threshold,
            persona,
            in_hosted_activity=in_hosted_activity,
        )

        if chat_data.to_me:
            cross_group_threshold = 1
        else:
            cross_group_threshold = Responder.CROSS_GROUP_THRESHOLD

        if scope != corpus_scope(group_id):
            return None
        allowed_group_ids = set(scope) if scope is not None else None

        t_ban = time.perf_counter()
        ban_keywords = await BanManager.find_ban_keywords(context=context, group_id=group_id)
        ban_ms = (time.perf_counter() - t_ban) * 1000.0
        mark(chat_data, "policy")

        candidate_answers: dict[str, Answer] = {}
        other_group_cache = {}
        source_groups: dict[str, set[int]] = defaultdict(set)
        history = Responder.recent_reply_history(reply_dict[group_id][bot_id])
        recent_replies = {r.get("reply_keywords") for r in history}
        window = Responder.DUPLICATE_REPLY
        recent_message = [m.raw_message for m in group_msgs[-window:]] if window > 0 else []
        recent_sent = [str(r["reply"]).strip() for r in history]
        feedback_ms = 0.0

        t_select = time.perf_counter()

        def candidate_append(dst: dict[str, Answer], answer: Answer):
            answer_key = answer.keywords
            if "[CQ:" not in answer_key:
                topics = recent_topics[group_id]
                for key in answer_key.split(" "):
                    if key in topics:
                        answer._topical += topics.count(key)

            if answer_key not in dst:
                dst[answer_key] = answer
            else:
                pre_answer = dst[answer_key]
                pre_answer.count += answer.count
                pre_answer.messages += answer.messages

        rejected = set()
        max_count = 0

        def consider(answer: Answer) -> None:
            nonlocal max_count
            count = answer.count
            if allowed_group_ids is None or answer.group_id == group_id or answer.group_id in allowed_group_ids:
                max_count = max(max_count, count)
            if not is_drunk and count < answer_count_threshold:
                rejected.add("count")
                return

            answer_key = answer.keywords
            if answer_key in ban_keywords:
                rejected.add("ban")
                return
            if answer_key in recent_replies:
                rejected.add("recent")
                return
            if answer_key == keywords:
                rejected.add("echo")
                return

            if (
                answer.group_id != group_id
                and allowed_group_ids is not None
                and answer.group_id not in allowed_group_ids
            ):
                rejected.add("scope")
                return
            allowed = eligible_samples(answer, chat_data, recent_message, recent_sent)
            if not allowed:
                rejected.add("samples")
                return
            answer = answer.model_copy(update={"messages": allowed})

            if answer.group_id == group_id:
                candidate_append(candidate_answers, answer)
                return
            if is_drunk and count > answer_count_threshold:
                candidate_append(candidate_answers, answer)
                return
            sources = source_groups[answer_key]
            sources.add(answer.group_id)
            if len(sources) < cross_group_threshold:
                rejected.add("sources")
                candidate_append(other_group_cache, answer)
                return
            if pending := other_group_cache.pop(answer_key, None):
                candidate_append(candidate_answers, pending)
            candidate_append(candidate_answers, answer)

        for answer in context.answers:
            consider(answer)
        if not candidate_answers:
            started = time.perf_counter()
            expanded = await expand_if_truncated(chat_data, context, t_db, 0 if is_drunk else answer_count_threshold)
            elapsed = time.perf_counter() - started
            db_find_ms += elapsed * 1000
            t_select += elapsed
            if expanded and corpus_scope(group_id) == scope:
                # 用同一份新快照重新计数，避免并发学习导致两页重复或禁用规则过期。
                other_group_cache.clear()
                source_groups.clear()
                rejected.clear()
                max_count = 0
                ban_keywords = await BanManager.find_ban_keywords(context=expanded, group_id=group_id)
                for answer in expanded.answers:
                    consider(answer)
                if candidate_answers:
                    record_reply_decision("bundle_expand_found")

        if not is_drunk:
            from pallas.core.platform.ingress.repeater_groups import record_sample

            discount = int(chat_data.keywords_len == ChatData._keywords_size)
            thresholds = [
                scaled_answer_threshold(base - discount, persona, in_hosted_activity=in_hosted_activity)
                for base in range(1, 5)
            ]
            record_sample(chat_data, [int(max_count > 0 and max_count >= t) for t in thresholds])
        if not candidate_answers:
            reason = next((key for key in reversed(BUNDLE_REJECTIONS) if key in rejected), "empty")
            record_reply_decision(f"bundle_reject_{reason}")
            mark(chat_data, "select", f"reject_{reason}")
            select_ms = (time.perf_counter() - t_select) * 1000.0
            record_bundle_stages(
                outcome="no_candidates",
                db_find_ms=db_find_ms,
                persona_ms=persona_ms,
                affect_ms=affect_ms,
                ban_ms=ban_ms,
                feedback_ms=feedback_ms,
                select_ms=select_ms,
            )
            return None

        message_pool: list[str] = []
        for answer in candidate_answers.values():
            for sample in answer.messages:
                text = sample.removeprefix("牛牛").strip()
                if text and text not in message_pool:
                    message_pool.append(text)

        weights = [
            Responder._answer_weight_for_mode(
                answer,
                persona,
                recent_sent=recent_sent,
                recent_message=recent_message,
                affect_triggers=affect_triggers,
                mode=reply_mode,
                reply_shape=reply_shape,
            )
            for answer in candidate_answers.values()
        ]
        final_answer = random.choices(list(candidate_answers.values()), weights=weights)[0]
        answer_str, pick_path = Responder._pick_answer_text(
            final_answer,
            mode=reply_mode,
            recent_message=recent_message,
            recent_sent=recent_sent,
            group_activity=group_activity,
            persona=persona,
        )
        if not answer_str:
            record_reply_decision("bundle_reject_pick")
            mark(chat_data, "select", "reject_pick")
            select_ms = (time.perf_counter() - t_select) * 1000.0
            record_bundle_stages(
                outcome="no_candidates",
                db_find_ms=db_find_ms,
                persona_ms=persona_ms,
                affect_ms=affect_ms,
                ban_ms=ban_ms,
                feedback_ms=feedback_ms,
                select_ms=select_ms,
            )
            return None
        answer_keywords = final_answer.keywords
        reply_source = "same_group" if int(final_answer.group_id) == int(group_id) else "cross_group"
        recent_hit = answer_str in recent_message
        repeat_hit = answer_str in recent_sent
        if not is_drunk:
            from pallas.core.platform.ingress.repeater_groups import record_selection

            record_selection(chat_data, [int(final_answer.count >= t) for t in thresholds], repeat_hit)

        plan = Responder._plan_from_answer_text(answer_str, answer_keywords)
        if plan is None:
            record_reply_decision("bundle_reject_plan")
            mark(chat_data, "select", "reject_plan")
            select_ms = (time.perf_counter() - t_select) * 1000.0
            record_bundle_stages(
                outcome="no_candidates",
                db_find_ms=db_find_ms,
                persona_ms=persona_ms,
                affect_ms=affect_ms,
                ban_ms=ban_ms,
                feedback_ms=feedback_ms,
                select_ms=select_ms,
            )
            return None
        if not message_pool:
            message_pool = list(plan[0])
        record_repeater_reply_selection(
            mode=reply_mode,
            source=reply_source,
            recent_hit=recent_hit,
            repeat_hit=repeat_hit,
            pick_path=pick_path,
        )
        select_ms = (time.perf_counter() - t_select) * 1000.0
        mark(chat_data, "select")
        trigger_text = str(getattr(chat_data, "plain_text", "") or chat_data.raw_message or "").strip()
        behavior_scene = ""
        try:
            from pallas.product.llm.behavior import classify_behavior_scene

            recent_texts = [str(getattr(item, "raw_message", "") or "") for item in group_msgs[-5:]]
            recent_users = {int(getattr(item, "user_id", 0) or 0) for item in group_msgs[-5:]}
            behavior_scene = str(
                classify_behavior_scene(
                    user_text=trigger_text,
                    recent_texts=recent_texts,
                    has_multi_party_overlap=len(recent_users) > 2,
                ).value
            )
        except Exception as exc:
            logger.warning("Repeater behavior scene classification failed for group [{}]: [{}]", group_id, exc)
        mark(chat_data, "scene")
        append_repeater_opportunity_trace({
            "kind": "repeater_reply_bundle",
            "group_id": int(group_id),
            "bot_id": int(bot_id),
            "reply_mode": str(reply_mode or "normal"),
            "reply_source": str(reply_source or "same_group"),
            "pick_path": str(pick_path or "default"),
            "group_activity": float(group_activity),
            "candidate_answer_count": len(candidate_answers),
            "message_pool_size": len(message_pool),
            "recent_hit": bool(recent_hit),
            "repeat_hit": bool(repeat_hit),
            "keywords": str(answer_keywords or "")[:120],
            "answer_preview": str(answer_str or "")[:80],
            "behavior_scene": behavior_scene,
        })
        record_bundle_stages(
            outcome="found",
            db_find_ms=db_find_ms,
            persona_ms=persona_ms,
            affect_ms=affect_ms,
            ban_ms=ban_ms,
            feedback_ms=feedback_ms,
            select_ms=select_ms,
        )
        return ReplyBundle(
            answer_list=plan[0],
            answer_keywords=plan[1],
            message_pool=message_pool,
            corpus_token=scope_token(scope),
            reply_mode=reply_mode,
            reply_source=reply_source,
            recent_hit=recent_hit,
            repeat_hit=repeat_hit,
            pick_path=pick_path,
        )

    @staticmethod
    def _plan_from_answer_text(answer_str: str, answer_keywords: str) -> tuple[list[str], str] | None:
        if not answer_str:
            return None
        if (
            0 < answer_str.count("，") <= 3
            and "[CQ:" not in answer_str
            and random.random() < Responder.SPLIT_PROBABILITY
        ):
            return (answer_str.split("，"), answer_keywords)
        return ([answer_str], answer_keywords)

    @staticmethod
    def pick_fanout_plan(
        bundle: ReplyBundle,
        bot_id: int,
        *,
        peer_bot_ids: list[int] | tuple[int, ...] | None = None,
    ) -> tuple[list[str], str]:
        """各牛从共享候选池选句：按 peer 次序轮转，尽量互不重复。

        池大于牛数时一人一句；池不足时按轮次复用，仍优先错开。
        peer_bot_ids 缺省时退回 bot_id 哈希分化（兼容旧调用）。
        """
        # 保序去重，避免池里重复句把多人分到同一句
        pool: list[str] = []
        for raw in bundle.message_pool:
            text = str(raw or "").strip()
            if text and text not in pool:
                pool.append(text)
        if len(pool) <= 1:
            return bundle.answer_list, bundle.answer_keywords

        peers = sorted({int(x) for x in (peer_bot_ids or ()) if int(x) > 0})
        # 跨进程/分片须稳定：勿用 builtin hash（受 PYTHONHASHSEED 影响）
        seed_src = f"{bundle.answer_keywords}|{'|'.join(pool[:24])}".encode()
        seed = int.from_bytes(hashlib.blake2b(seed_src, digest_size=8).digest(), "big")
        rng = random.Random(seed)
        shuffled = pool.copy()
        rng.shuffle(shuffled)

        bid = int(bot_id)
        if peers and bid in peers:
            idx = peers.index(bid)
        elif peers:
            idx = bid % len(peers)
        else:
            # 无舰队名单时仍按 bot 稳定错开
            solo = int.from_bytes(
                hashlib.blake2b(f"{bid}|{bundle.answer_keywords}".encode(), digest_size=8).digest(),
                "big",
            )
            idx = solo % len(shuffled)

        text = shuffled[idx % len(shuffled)]
        plan = Responder._plan_from_answer_text(text, bundle.answer_keywords)
        if plan is None:
            return bundle.answer_list, bundle.answer_keywords
        return plan

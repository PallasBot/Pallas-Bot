import asyncio
import hashlib
import random
import time
from typing import TYPE_CHECKING

from nonebot import get_bots, logger
from nonebot.adapters.onebot.v11 import Message

from pallas.core.foundation.config import BotConfig
from pallas.core.foundation.db import Answer, Context
from pallas.core.foundation.db.context_repo_access import context_repo
from pallas.core.foundation.db.pool_budget import is_pg_pool_timeout_error, pg_pool_under_pressure
from pallas.core.platform.ingress.hotpath_metrics import BUNDLE_REJECTIONS, record_bundle_stages, record_reply_decision
from pallas.core.platform.ingress.repeater_thresholds import base_thresholds, threshold_flags
from pallas.core.platform.ingress.repeater_timeline import mark
from pallas.core.platform.shard.repeater_ingress_metrics import record_repeater_reply_selection
from pallas.product.persona.group_expression_profile import GroupReplyShapeHint
from pallas.product.persona.model import ResolvedPersona
from pallas.product.persona.scorer import freshness_multiplier, message_weight_multiplier

from .ban_manager import BanManager
from .candidates import CandidatePolicy, filter_candidates
from .config import get_repeater_config
from .decision import ReplyDecision
from .message_payload import parse_replayable_message, replay_blocked
from .opportunity_trace import append_repeater_opportunity_trace
from .ranking import RankingContext
from .repeat_teach import is_forced_repeat_teaching
from .reply_plan import PreparedReplies, ReplyBundle
from .reply_text import reply_key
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


def eligible_samples(answer: Answer, chat_data: "ChatData", live_keys: set[str], sent_keys: set[str]) -> list[str]:
    foreign = answer.group_id != chat_data.group_id
    allowed = []
    for sample in answer.messages:
        text = sample.removeprefix("牛牛").strip()
        key = reply_key(text)
        if not text or key in sent_keys or "\n" in sample or "[CQ:xml" in sample:
            continue
        if foreign and "[CQ:at," in sample:
            continue
        if chat_data.is_image and "[CQ:" not in sample:
            continue
        if sample.startswith("牛牛") and (not chat_data.to_me or len(sample) <= 6):
            continue
        if answer.count < 3 and key in live_keys:
            continue
        if "[CQ:" in text and parse_replayable_message(text) is None:
            continue
        if not replay_blocked(sample, chat_data.bot_id, chat_data.group_id):
            allowed.append(sample)
    return allowed


class Responder(ReplyDecision):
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
                recent = {reply_key(row["reply"]) for row in Responder.recent_reply_history(group_bot_replies)}
                if any(reply_key(item) in recent for item, _ in replayable_answers):
                    record_reply_decision("reply_skip_recent")
                    return None

        first = True

        async def confirm(message: Message, message_id: int | None = None) -> None:
            nonlocal first
            text = str(message)
            async with reply_lock:
                history = reply_dict[group_id][bot_id]
                base = {"time": int(time.time()), "pre_raw_message": raw_message, "pre_keywords": keywords}
                if first:
                    history.append({**base, "reply": Responder.REPLY_FLAG, "reply_keywords": Responder.REPLY_FLAG})
                    first = False
                history.append({**base, "reply": text, "reply_keywords": answer_keywords, "message_id": message_id})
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
        *,
        seed: int | None = None,
    ) -> ReplyBundle | None:
        found = await Responder._context_find_with_pool(
            chat_data, config, reply_dict, message_dict, recent_topics, seed=seed
        )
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
        *,
        seed: int | None = None,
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
        persona_ms = (time.perf_counter() - t_persona) * 1000.0
        affect_ms = 0.0
        in_hosted_activity = group_has_hosted_activity(group_id) and not chat_data.to_me
        group_activity = Responder._group_activity_score(group_msgs)
        rng = random if seed is None else random.Random(seed)
        reply_mode = Responder._roll_active_mode(
            Responder._choose_reply_mode(
                persona,
                group_activity=group_activity,
                to_me=chat_data.to_me,
            ),
            rng=rng,
        )

        is_drunk = await config.drunkenness() > 0

        if is_drunk:
            answer_count_threshold = 1
        else:
            weights = cfg.answer_threshold_weights
            choices = range(cfg.answer_threshold - len(weights) + 1, cfg.answer_threshold + 1)
            answer_count_threshold = rng.choices(choices, weights=weights)[0]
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
        history = Responder.recent_reply_history(reply_dict[group_id][bot_id])
        recent_replies = {r.get("reply_keywords") for r in history}
        window = Responder.DUPLICATE_REPLY
        recent_message = [m.raw_message for m in group_msgs[-window:]] if window > 0 else []
        recent_sent = [str(r["reply"]).strip() for r in history]
        sent_keys = {reply_key(text) for text in recent_sent}
        live_keys = {reply_key(text) for text in recent_message}
        feedback_ms = 0.0

        t_select = time.perf_counter()

        def screen(snapshot, banned):
            policy = CandidatePolicy(
                group_id,
                keywords,
                answer_count_threshold,
                cross_group_threshold,
                is_drunk,
                allowed_group_ids,
                banned,
                recent_replies,
            )
            return filter_candidates(
                snapshot.answers,
                policy,
                recent_topics.get(group_id, ()),
                lambda row: eligible_samples(row, chat_data, live_keys, sent_keys),
            )

        candidates = screen(context, ban_keywords)
        if not candidates.answers:
            started = time.perf_counter()
            expanded = await expand_if_truncated(chat_data, context, t_db, 0 if is_drunk else answer_count_threshold)
            elapsed = time.perf_counter() - started
            db_find_ms += elapsed * 1000
            t_select += elapsed
            if expanded and corpus_scope(group_id) == scope:
                # 用同一份新快照重新计数，避免并发学习导致两页重复或禁用规则过期。
                ban_keywords = await BanManager.find_ban_keywords(context=expanded, group_id=group_id)
                candidates = screen(expanded, ban_keywords)
                if candidates.answers:
                    record_reply_decision("bundle_expand_found")

        if not is_drunk:
            from pallas.core.platform.ingress.repeater_groups import record_sample

            discount = chat_data.keywords_len == ChatData._keywords_size
            thresholds = [
                scaled_answer_threshold(base, persona, in_hosted_activity=in_hosted_activity)
                for base in base_thresholds(discount)
            ]
            record_sample(chat_data, threshold_flags(candidates.max_count, thresholds))
        if not candidates.answers:
            reason = next((key for key in reversed(BUNDLE_REJECTIONS) if key in candidates.reasons), "empty")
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

        ranking = RankingContext(persona, reply_mode, group_activity, recent_sent, recent_message)
        selected = Responder.select_reply(candidates, ranking, rng)
        if not selected or not selected.text:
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
        final_answer, answer_str, pick_path = selected.answer, selected.text, selected.path
        message_pool = selected.pool
        answer_keywords = final_answer.keywords
        reply_source = "same_group" if int(final_answer.group_id) == int(group_id) else "cross_group"
        recent_hit = reply_key(answer_str) in live_keys
        repeat_hit = reply_key(answer_str) in sent_keys
        if not is_drunk:
            from pallas.core.platform.ingress.repeater_groups import record_selection

            record_selection(chat_data, [int(final_answer.count >= t) for t in thresholds], repeat_hit)

        plan = selected.plan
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
            "candidate_answer_count": len(candidates.answers),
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

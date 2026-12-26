"""行为反馈自动结算：定期对观察窗口已过的行为 run 推断效果并落盘。

行为 run 在投递时写入 runs.jsonl，效果（engaged/neutral/ignored/awkward/derailed）
此前只在 WebUI 查看会话详情时惰性结算；本模块提供后台 loop 定期结算，
让行为 pattern 的 success_score 学习不依赖人工查看。
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from nonebot import get_driver, logger

from pallas.core.foundation.logging import log_rate_limited
from pallas.product.llm.behavior import (
    BehaviorOutcome,
    BehaviorRun,
    BehaviorScene,
    classify_behavior_scene,
    derailment_signals,
    expresses_interest,
    infer_behavior_feedback,
)
from pallas.product.llm.behavior_store import list_behavior_runs, settle_behavior_batch
from pallas.product.llm.current_turn_decision import current_turn_model_configured
from pallas.product.llm.session_store import (
    is_llm_session_store_available,
    list_group_ambient_messages,
    list_user_llm_messages,
)

if TYPE_CHECKING:
    from pallas.product.llm.config import LlmConfig

_SETTLE_INTERVAL_SEC = 300
_SETTLE_WINDOW_SEC = 90
_SETTLE_RUN_LIMIT = 10_000
# 每轮最多结算条数：backlog 分多轮消化，避免一次性大批量结算
# 阻塞事件循环。
_SETTLE_MAX_PER_PASS = 300

_startup_bound = False
_settle_task: asyncio.Task[Any] | None = None


@dataclass(frozen=True, slots=True)
class TopicInterest:
    term: str
    voluntary: bool
    choice: str = ""
    confirmed: bool = True
    last_engaged: bool = False

    def hint(self) -> str:
        if self.choice:
            return f"以前和这位群友聊「{self.term}」时，你说过「{self.choice}」。这是你当时的取舍，可以有新想法。"
        reason = "有一次你主动接话，对方也接着聊了" if self.voluntary else "你曾在交流中表达过兴趣"
        return f"你和这位群友在不同日子聊过「{self.term}」，{reason}。别据此猜以前的细节。"


InterestIndex = dict[tuple[int, int, int], dict[str, TopicInterest]]
_interests: InterestIndex = {}
_account_choices: dict[int, set[str]] = {}
_pause_until: dict[tuple[int, int, int], int] = {}
_PAUSE_SECONDS = 15 * 60
_PREFERENCE = re.compile(r"(?:那|好呀)?我(?:更|最|比较)?(?:选|喜欢)([\u4e00-\u9fff]{2,12})")


def feedback_pauses(runs: list[BehaviorRun], now: int) -> dict[tuple[int, int, int], int]:
    """本人指出跑题后短暂让出话头；有明确的后续互动时提前恢复。"""
    latest = {}
    for run in runs:
        if run.disabled or not (run.bot_id and run.group_id and run.user_id):
            continue
        if not 0 <= now - run.created_at < _PAUSE_SECONDS:
            continue
        feedback = run.auto_feedback_payload
        if feedback.get("source") not in {"session", "mixed"} or feedback.get("shadow_feedback"):
            continue
        pause = run.final_outcome == BehaviorOutcome.DERAILED and feedback.get("matched_signal") == "derailed_token"
        if not pause and not (
            run.final_outcome == BehaviorOutcome.ENGAGED
            and feedback.get("confirmed_topics")
            and not feedback.get("rejection_tone")
        ):
            continue
        key = (run.bot_id, run.group_id, run.user_id)
        latest[key] = max(latest.get(key, (0, False)), (run.created_at, pause))
    return {key: ts + _PAUSE_SECONDS for key, (ts, pause) in latest.items() if pause}


def build_account_choices(interests: InterestIndex) -> dict[int, set[str]]:
    """不同群、不同人反复印证的同一选择；同一主题有分歧时不跨群。"""
    observations = {}
    for (bot, group, user), topics in interests.items():
        for term, topic in topics.items():
            option = _PREFERENCE.fullmatch(topic.choice)
            if option:
                by_option = observations.setdefault((bot, term), {})
                pairs = by_option.setdefault(option[1], set())
                if topic.confirmed:
                    pairs.add((group, user))
    choices = {}
    conflicts = {}
    for (bot, _), by_option in observations.items():
        if len(by_option) != 1:
            conflicts.setdefault(bot, set()).update(by_option)
            continue
        option, pairs = next(iter(by_option.items()))
        if len({g for g, _ in pairs}) >= 2 and len({u for _, u in pairs}) >= 2:
            choices.setdefault(bot, set()).add(option)
    return {bot: valid for bot, options in choices.items() if (valid := options - conflicts.get(bot, set()))}


def account_choice(choices: dict[int, set[str]], bot_id: int, text: str) -> str:
    from pallas.product.llm.followup_window import extract_choice_options

    if bot_id not in choices or text.count("还是") != 1:
        return ""
    options = extract_choice_options(text)
    if len(options) != 2:
        return ""
    matches = choices[bot_id].intersection(options)
    return matches.pop() if len(matches) == 1 else ""


def topic_evidence(run: BehaviorRun, now: int) -> list[TopicInterest]:
    from pallas.product.llm.memory.auto_episode import delivered_choice

    feedback = run.auto_feedback_payload
    topics = feedback.get("confirmed_topics")
    if (
        not topics
        or feedback.get("rejection_tone")
        or run.final_outcome not in (BehaviorOutcome.NEUTRAL, BehaviorOutcome.ENGAGED)
    ):
        return []
    direct = feedback.get("source") in {"session", "mixed"}
    voluntary = feedback.get("voluntary_reply") is True and direct
    choice = delivered_choice(run.reply_text)
    if not _PREFERENCE.fullmatch(choice):
        choice = ""
    engaged = direct and run.final_outcome == BehaviorOutcome.ENGAGED and now - run.created_at < 86400
    # 一个简短回应可以承接唯一话题；多个话题并列时只采信牛牛提到的部分。
    return [
        TopicInterest(term, voluntary, choice if term in choice else "", confirmed=False, last_engaged=engaged)
        for term in topics
        if len(topics) == 1 or term in run.reply_text.lower()
    ]


@dataclass(slots=True)
class TopicHistory:
    mentioned_at: int | None = None
    interested_at: int | None = None
    voluntary: bool = False
    choice: str = ""
    confirmed: bool = False

    def observe(self, topic: TopicInterest, run: BehaviorRun, initiated: bool) -> TopicInterest | None:
        mentioned = topic.term in run.reply_text.lower()
        interested = initiated or topic.voluntary or bool(topic.choice)
        if not mentioned and not interested:
            return None
        if mentioned and self.mentioned_at is None:
            self.mentioned_at = run.created_at
        if interested and self.interested_at is None:
            self.interested_at = run.created_at
        self.voluntary |= topic.voluntary
        self.choice = topic.choice or self.choice
        cutoff = run.created_at - 86400
        if (interested and self.mentioned_at is not None and self.mentioned_at <= cutoff) or (
            mentioned and self.interested_at is not None and self.interested_at <= cutoff
        ):
            self.confirmed = True
        if self.confirmed:
            return TopicInterest(topic.term, self.voluntary, self.choice, last_engaged=topic.last_engaged)
        return None


def build_topic_interests(runs: list[BehaviorRun], now: int, *, for_account: bool = False) -> InterestIndex:
    histories: dict[tuple[int, int, int], dict[str, TopicHistory]] = {}
    interests: InterestIndex = {}
    horizon = (90 if for_account else 14) * 86400
    for run in sorted(runs, key=lambda item: item.created_at):
        if (
            run.disabled
            or not run.bot_id
            or not run.group_id
            or not run.user_id
            or not 0 <= now - run.created_at < horizon
        ):
            continue
        key = (run.bot_id, run.group_id, run.user_id)
        feedback = run.auto_feedback_payload
        if feedback.get("shadow_feedback") or feedback.get("source") == "ambient":
            continue
        if run.score_delta < 0 and run.final_outcome in (BehaviorOutcome.AWKWARD, BehaviorOutcome.DERAILED):
            for term in list(histories.get(key, {})):
                if term in run.user_text.lower() or term in run.reply_text.lower():
                    del histories[key][term]
                    interests.get(key, {}).pop(term, None)
            continue
        topics = topic_evidence(run, now)
        if not topics:
            continue
        initiated = expresses_interest(run.reply_text)
        history = histories.setdefault(key, {})
        for topic in topics:
            term = topic.term
            evidence = history.setdefault(term, TopicHistory())
            if confirmed := evidence.observe(topic, run, initiated):
                interests.setdefault(key, {})[term] = confirmed
            elif for_account and topic.choice:
                # 单次改口足以暂停旧偏好，但不能单独证明新偏好。
                interests.setdefault(key, {})[term] = topic
    return {key: terms for key, terms in interests.items() if terms}


@dataclass(slots=True)
class SocialHistory:
    topics: dict[str, int] = field(default_factory=dict)
    scenes: dict[str, int] = field(default_factory=dict)

    def correct(self, run: BehaviorRun) -> None:
        self.scenes[run.scene] = 0
        for term in list(self.topics):
            if term in run.user_text.lower() or term in run.reply_text.lower():
                del self.topics[term]

    def observe(self, run: BehaviorRun, *, own: bool, engaged: bool) -> None:
        from pallas.product.llm.memory.followup_guard import episode_topics

        if engaged:
            self.scenes[run.scene] = self.scenes.get(run.scene, 0) + 1
        confirmed = run.auto_feedback_payload.get("confirmed_topics") or ()
        for term in episode_topics(run.user_text) & episode_topics(run.reply_text):
            if not term.isalpha() or not 2 <= len(term) <= 16:
                continue
            points = int(own) + int(engaged and term in confirmed)
            if points:
                self.topics[term] = self.topics.get(term, 0) + points


SocialIndex = dict[tuple[int, int, int], SocialHistory]
_social_history: SocialIndex = {}


def build_social_history(runs: list[BehaviorRun], now: int) -> SocialIndex:
    """短期选题依据，不授予共同经历或偏好。"""
    from pallas.product.llm.memory.followup_guard import allows_topic_followup

    scores: SocialIndex = {}
    for run in sorted(runs, key=lambda r: r.created_at):
        if run.disabled or not (run.bot_id and run.group_id and run.user_id) or not 0 < run.created_at <= now:
            continue
        if now - run.created_at >= 14 * 86400 or run.final_outcome is None:
            continue
        scope = run.bot_id, run.group_id, run.user_id
        feedback = run.auto_feedback_payload
        direct = feedback.get("source") in {"session", "mixed"} and not feedback.get("shadow_feedback")
        if run.final_outcome in (BehaviorOutcome.AWKWARD, BehaviorOutcome.DERAILED):
            if direct and scope in scores:
                scores[scope].correct(run)
            continue
        if run.scene in (BehaviorScene.LIGHT_HELP, BehaviorScene.PROVOCATION) or feedback.get("rejection_tone"):
            continue
        picked = feedback.get("voluntary_reply") is True and feedback.get("social_pick") is True
        own = picked or (direct and expresses_interest(run.reply_text))
        engaged = direct and run.final_outcome == BehaviorOutcome.ENGAGED
        if not (own or engaged) or not allows_topic_followup(run.user_text + run.reply_text):
            continue
        scores.setdefault(scope, SocialHistory()).observe(run, own=own, engaged=engaged)
    return scores


def matched_interest(bot_id: int, group_id: int | None, user_id: int, text: str) -> TopicInterest | None:
    from pallas.product.llm.memory.followup_guard import allows_topic_followup

    topics = _interests.get((bot_id, group_id, user_id))
    if not topics or not allows_topic_followup(text):
        return None
    plain = text.lower()
    term = min((term for term in topics if term in plain), key=lambda t: (-len(t), plain.index(t)), default="")
    return topics.get(term)


@dataclass(frozen=True, slots=True)
class Participation:
    topic: TopicInterest | None = None
    plan: dict[str, Any] | None = None
    new_plan: bool = False
    checkin: bool = False
    choice: str = ""
    give_space: bool = False
    new_share: bool = False
    explore: bool = False
    interest: int = 0
    reception: int = 0

    def signals(self, *, affinity: float | None, topic_interest: bool, multi_party: bool) -> tuple[str, ...]:
        return tuple(
            name
            for name, active in (
                ("relationship", affinity is not None),
                ("give_space", self.give_space),
                ("shared_topic", self.topic is not None),
                ("last_engaged", self.topic and self.topic.last_engaged),
                ("topic_interest", topic_interest),
                ("active_plan", self.plan),
                ("new_plan", self.new_plan),
                ("new_share", self.new_share),
                ("explore", self.explore),
                ("learned_interest", self.interest > 0),
                ("scene_engaged", self.reception > 0),
                ("checkin", self.checkin),
                ("preference", self.choice),
                ("multi_party", multi_party),
            )
            if active
        )

    def candidate_rank(self, score: int) -> tuple[int, int, bool, bool]:
        return (
            int(bool(self.topic or self.plan)),
            score,
            bool(self.topic and self.topic.voluntary),
            bool(self.topic and self.topic.last_engaged),
        )

    def scores(self, text: str) -> bool:
        from pallas.product.llm.reply_necessity import is_low_value_social_turn

        if self.plan or self.new_plan or self.new_share or self.explore:
            return True
        if not self.topic:
            return False
        subject = re.sub(r"\W", "", text.lower()).removeprefix("我的")
        if subject == self.topic.term:
            return False
        return is_low_value_social_turn(text, sustained=self.topic.voluntary or self.topic.last_engaged)

    def hint(self, *, ambient: bool, memory: str, recent: list[str], allow_choices: bool) -> str:
        if self.plan:
            return ""
        choice = (self.topic.choice if self.topic else "") or self.choice
        if choice and allow_choices:
            if choice in memory or any(choice in text for text in recent):
                return ""
            if self.topic and self.topic.choice:
                return self.topic.hint()
            return f"这几个选项里，你以前更偏爱「{choice}」。按你现在的想法选，不用提过去的对话。"
        return self.topic.hint() if ambient and self.topic and not self.topic.choice else ""


def allows_social_candidate(text: str) -> bool:
    from pallas.product.llm.followup_window import is_followup_stop_request
    from pallas.product.llm.memory.followup_guard import allows_topic_followup
    from pallas.product.llm.reply_necessity import SERIOUS_TURN_RE, is_low_value_social_turn

    return bool(
        is_low_value_social_turn(text, sustained=True)
        and not re.search(r"^我(?:的|们|知道|听说|忘|不|没)|验证码|\d{5}|(?<!吉)他|[你她@：:「」“”\[\]]", text)
        and not SERIOUS_TURN_RE.search(text)
        and allows_topic_followup(text)
        and not is_followup_stop_request(text)
        and not derailment_signals(text)
    )


def is_new_share(text: str) -> bool:
    return bool(
        re.match(
            r"^我(?:(?:刚刚?|今天|昨天|最近)?[\u4e00-\u9fff]{1,3}了[\u4e00-\u9fff]{3,}|"
            r"最近在[学练做玩读](?!一[个件])[\u4e00-\u9fff]{2,})",
            text,
        )
        and allows_social_candidate(text)
    )


def explore_social_turn(scope: tuple[int, int, int], text: str) -> Participation:
    from pallas.product.llm.memory.followup_guard import episode_topics
    from pallas.product.llm.message_guard import contains_likely_prompt_injection

    if not allows_social_candidate(text) or contains_likely_prompt_injection(text):
        return Participation()
    terms = {term for term in episode_topics(text) if term.isalpha()}
    if len(terms) < 3:
        return Participation()
    history = _social_history.get(scope)
    if not history:
        return Participation(explore=True)
    scene = classify_behavior_scene(user_text=text, recent_texts=[], has_multi_party_overlap=False)
    return Participation(
        explore=True,
        interest=max(history.topics.get(term, 0) for term in terms),
        reception=history.scenes.get(scene, 0),
    )


def participation_for_turn(
    key: tuple[int, int | None, int], text: str, cfg: LlmConfig, *, ambient: bool, unquoted: bool
) -> Participation:
    from pallas.product.llm.kernel.memory_governance import can_read_behavioral_learning, can_read_persistent_memory
    from pallas.product.llm.memory.auto_episode import is_plan_share
    from pallas.product.llm.memory.followup_guard import allows_topic_followup, ambient_plan, due_checkin

    bot, group, user = key
    if not group or not user:
        return Participation()
    if not ambient and derailment_signals(text):
        return Participation(give_space=True)
    topic = None
    choice = ""
    learning = can_read_behavioral_learning(cfg)
    if learning:
        if _pause_until.get((bot, group, user), 0) > time.time():
            return Participation(give_space=True)
        topic = matched_interest(bot, group, user, text)
        if not ambient and unquoted and cfg.llm_account_choices_enabled and allows_topic_followup(text):
            choice = account_choice(_account_choices, bot, text)
    if not (ambient and unquoted):
        return Participation(topic=topic, choice=choice)
    if cfg.llm_memory_rag_enabled and can_read_persistent_memory(cfg):
        scope = bot, group, user
        if plan := ambient_plan(scope, text):
            return Participation(topic=topic, plan=plan)
        if cfg.llm_plan_checkin_enabled and cfg.llm_memory_auto_episode_enabled:
            if due := due_checkin(scope, text):
                return Participation(plan=due, checkin=True)
        if is_plan_share(text, user, cfg):
            return Participation(topic=topic, new_plan=True)
    if topic or is_new_share(text):
        return Participation(topic=topic, new_share=not topic)
    if learning and cfg.llm_ambient_turn_window and current_turn_model_configured():
        return explore_social_turn((bot, group, user), text)
    return Participation()


async def settle_pending_behavior_runs(*, now: int | None = None) -> int:
    """结算观察窗口已过的未结算行为 run；返回本次结算数量。"""
    if not is_llm_session_store_available():
        return 0
    now = int(now or time.time())
    global _interests, _account_choices, _pause_until, _social_history
    runs = await asyncio.to_thread(list_behavior_runs, limit=_SETTLE_RUN_LIMIT)
    pending = {}
    for run in runs:
        if len(pending) >= _SETTLE_MAX_PER_PASS:
            break
        if run.final_outcome is not None:
            if not run.effects_applied and not run.manual_labels and not run.disabled:
                pending[run.request_id] = run.final_outcome, run.auto_feedback_payload
            continue
        if run.disabled or run.manual_labels or int(run.created_at) <= 0:
            continue
        if now - int(run.created_at) < _SETTLE_WINDOW_SEC:
            continue
        bot_id = int(run.bot_id or 0)
        user_id = int(run.user_id or 0)
        if bot_id <= 0 or user_id <= 0:
            continue
        try:
            turns = await list_user_llm_messages(bot_id, run.group_id, user_id, limit=50)
            ambient = await list_group_ambient_messages(bot_id, run.group_id, limit=50, cap_to_session_window=False)
        except Exception as exc:
            log_rate_limited(logger, "warning", "behavior_feedback.query", "行为反馈查询失败：{}", exc)
            continue
        outcome, payload = infer_behavior_feedback(run=run, turns=turns, ambient_turns=ambient, now=now)
        if outcome is None:
            continue
        pending[run.request_id] = outcome, payload
    updated = await asyncio.to_thread(settle_behavior_batch, pending)
    runs = [updated.get(run.request_id, run) for run in runs]
    from pallas.product.llm.config import get_llm_config
    from pallas.product.llm.memory.followup_guard import refresh_plan_index

    _interests = await asyncio.to_thread(build_topic_interests, runs, now)
    _social_history = await asyncio.to_thread(build_social_history, runs, now)
    _pause_until = feedback_pauses(runs, now)
    if get_llm_config().llm_account_choices_enabled:
        long_term = await asyncio.to_thread(build_topic_interests, runs, now, for_account=True)
        _account_choices = build_account_choices(long_term)
    else:
        _account_choices = {}
    await refresh_plan_index(now)
    return len(updated)


async def _settle_loop() -> None:
    while True:
        await asyncio.sleep(_SETTLE_INTERVAL_SEC)
        try:
            await settle_pending_behavior_runs()
        except Exception as exc:
            log_rate_limited(logger, "warning", "behavior_feedback.loop", "行为反馈自动结算失败：{}", exc)


def register_behavior_feedback_loop() -> None:
    global _startup_bound, _settle_task
    if _startup_bound:
        return
    _startup_bound = True
    driver = get_driver()

    @driver.on_startup
    async def _on_startup() -> None:
        global _settle_task
        _settle_task = asyncio.create_task(_settle_loop(), name="behavior_feedback_settle")

    @driver.on_shutdown
    async def _on_shutdown() -> None:
        global _settle_task
        if _settle_task is not None:
            _settle_task.cancel()
            await asyncio.gather(_settle_task, return_exceptions=True)
            _settle_task = None

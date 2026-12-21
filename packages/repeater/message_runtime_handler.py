from __future__ import annotations

import time
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from pallas.core.platform.ingress.repeater_timeline import capture_source, mark
from pallas.core.platform.ingress.reply_coordination import trace_repeater
from pallas.core.platform.message_runtime.models import (
    DeferredAction,
    HandlingOutcome,
    MessageContext,
)

if TYPE_CHECKING:
    from nonebot.adapters import Bot, Event


def build_repeater_local_reply_outcome(bot_id: int, group_id: int, answers: Any) -> HandlingOutcome:
    from packages.repeater.fanout_reply import _run_repeater_reply_send

    async def dispatch() -> None:
        await _run_repeater_reply_send(bot_id, group_id, answers)

    return HandlingOutcome(
        handled=True,
        deferred_actions=(
            DeferredAction(
                name=f"repeater_reply_{bot_id}_{group_id}",
                run=dispatch,
            ),
        ),
    )


def build_repeater_fanout_outcome(event: Any, bot_ids: tuple[int, ...], bundle: Any) -> HandlingOutcome:
    from packages.repeater.fanout_reply import _delayed_local_reply, fanout_payload_from_event
    from pallas.core.platform.shard.presence import bot_has_cluster_connection, bot_has_local_connection

    payload = fanout_payload_from_event(event, bundle, fanout_bot_ids=bot_ids)
    group_id = int(payload["group_id"])
    deferred_actions: list[DeferredAction] = []
    for index, bot_id in enumerate(bot_ids):
        if not bot_has_cluster_connection(bot_id):
            continue
        delay_sec = index * 0.35
        if bot_has_local_connection(bot_id):
            deferred_actions.append(
                DeferredAction(
                    name=f"repeater_fanout_{bot_id}_{group_id}",
                    run=lambda bot_id=bot_id, delay_sec=delay_sec: _delayed_local_reply(delay_sec, bot_id, payload),
                )
            )
    return HandlingOutcome(
        handled=True,
        deferred_actions=tuple(deferred_actions),
    )


def build_repeater_capture_and_learn_action(event: Any, chat: Any) -> DeferredAction:
    async def capture_and_learn() -> None:
        from packages.repeater.learn_queue import enqueue_repeater_learn
        from pallas.core.shared.utils.media_cache import insert_image

        for segment in event.message:
            if segment.type == "image":
                await insert_image(
                    segment,
                    bot_id=int(event.self_id),
                    group_id=int(event.group_id),
                    message_id=int(event.message_id),
                )
        await enqueue_repeater_learn(chat, event)

    return DeferredAction(
        name=f"repeater_capture_learn_{int(event.self_id)}_{int(event.group_id)}_{int(event.message_id)}",
        run=capture_and_learn,
    )


class RepeaterDirectHandler:
    handler_id = "repeater.message"
    modules = frozenset({"repeater"})
    passive = True
    fallback_on_error = False

    def accepts(self, context: MessageContext) -> bool:
        if context.command_traffic or context.is_to_me:
            return False
        from .event_gate import protected_interaction

        return protected_interaction(context.bot_id, context.plain_text, addressed=False) is None

    async def build_fanout_plan(
        self,
        context: MessageContext,
        *,
        bot: Bot,
        event: Event,
    ) -> HandlingOutcome:
        from packages.repeater.event_gate import build_repeater_event_context
        from packages.repeater.model import Chat
        from packages.repeater.reply_preparation import prepare_repeater_reply
        from pallas.core.platform.ingress.hotpath_metrics import record_stage_duration
        from pallas.product.message_scrub import is_message_scrub_blocked_async

        repeater_context_started = time.perf_counter()
        try:
            repeater_context = await build_repeater_event_context(int(bot.self_id), event)
        finally:
            record_stage_duration("repeater_event_gate", (time.perf_counter() - repeater_context_started) * 1000.0)
        if repeater_context is None:
            return HandlingOutcome(handled=True)
        scrub_started = time.perf_counter()
        try:
            scrub_blocked = await is_message_scrub_blocked_async(
                plain_text=repeater_context.plain_body,
                raw_message=repeater_context.norm_raw,
                group_id=int(event.group_id),
                bot_id=int(bot.self_id),
            )
        finally:
            record_stage_duration("repeater_scrub", (time.perf_counter() - scrub_started) * 1000.0)
        mark(event, "scrub")
        if scrub_blocked:
            from pallas.core.platform.shard.repeater_ingress_metrics import record_repeater_ingress_early_discard

            record_repeater_ingress_early_discard("message_scrub")
            trace_repeater(event, "gate", "message_scrub")
            return HandlingOutcome(handled=True)

        capture_source(event, repeater_context.plain_body)

        chat = Chat(event)
        prepare_started = time.perf_counter()
        try:
            prepared = await prepare_repeater_reply(
                event,
                chat,
                plain_body=repeater_context.plain_body,
            )
        finally:
            record_stage_duration("repeater_prepare", (time.perf_counter() - prepare_started) * 1000.0)
        if event.is_tome():
            return HandlingOutcome(
                handled=False,
                fallback_to_matcher=True,
                fallback_reason="unexpected_to_me",
            )
        capture_action = build_repeater_capture_and_learn_action(event, chat)
        if prepared.bundle is None:
            return HandlingOutcome(
                handled=True,
                deferred_actions=(capture_action,),
                continue_matcher=True,
                matcher_exclude_modules=frozenset({"repeater"}),
            )
        if prepared.fanout_gate is not None and prepared.fanout_gate.won:
            fanout_outcome = build_repeater_fanout_outcome(event, prepared.fanout_gate.bot_ids, prepared.bundle)
            return replace(
                fanout_outcome,
                deferred_actions=(capture_action,) + fanout_outcome.deferred_actions,
            )

        answer_started = time.perf_counter()
        try:
            answers = await chat.answer_from_bundle(prepared.bundle)
        finally:
            record_stage_duration("repeater_answer", (time.perf_counter() - answer_started) * 1000.0)
        if answers is not None:
            mark(event, "answer", "accepted")
        if answers is None:
            trace_repeater(event, "answer", "filtered")
            return HandlingOutcome(
                handled=True,
                deferred_actions=(capture_action,),
                continue_matcher=True,
                matcher_exclude_modules=frozenset({"repeater"}),
            )

        from pallas.core.foundation.config import BotConfig
        from pallas.core.platform.ingress.hotpath_metrics import record_reply_local_dispatched

        cooldown_started = time.perf_counter()
        try:
            await BotConfig(int(event.self_id), int(event.group_id)).refresh_cooldown("repeat")
        finally:
            record_stage_duration("repeater_cooldown", (time.perf_counter() - cooldown_started) * 1000.0)
        record_reply_local_dispatched()
        local_outcome = build_repeater_local_reply_outcome(int(event.self_id), int(event.group_id), answers)
        return replace(local_outcome, deferred_actions=(capture_action,) + local_outcome.deferred_actions)

    async def handle(self, context: MessageContext, *, bot: Bot, event: Event) -> HandlingOutcome:
        if not self.accepts(context):
            return HandlingOutcome(handled=False, fallback_to_matcher=True)
        return await self.build_fanout_plan(context, bot=bot, event=event)

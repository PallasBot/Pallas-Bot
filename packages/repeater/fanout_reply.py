"""多牛同群：判定可接话时由舰队内各牛各自发送；context 只查一次。"""

from __future__ import annotations

import asyncio
import random
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from nonebot import get_bot, get_bots, logger
from nonebot.exception import ActionFailed

if TYPE_CHECKING:
    from nonebot.adapters.onebot.v11 import GroupMessageEvent


from pallas.api.logging import format_plugin_event
from pallas.api.platform import GROUP_ONLINE_TTL_SEC, SendExpiredError, send_deadline
from pallas.core.foundation.config import BotConfig
from pallas.core.platform.bot_runtime.send_unavailable import BOT_SEND_UNAVAILABLE_ERRORS, log_bot_send_unavailable
from pallas.core.platform.ingress.message_payload import event_message_to_cq
from pallas.core.platform.ingress.repeater_timeline import (
    branch,
    capture_delivered,
    message_preview_enabled,
    send_key,
    step,
)
from pallas.core.platform.ingress.reply_coordination import claim_reply, trace_decision
from pallas.core.platform.ingress.send_queue import capture_send_queue_wait
from pallas.core.platform.multi_bot.dedup import try_claim_group_message_once
from pallas.product.llm.task_metrics import record_bot_llm_route

from .config import get_repeater_config
from .model import Chat, ChatData
from .responder import PreparedReplies, ReplyBundle, Responder, corpus_scope, scope_token

_FANOUT_PLUGIN = "repeater_fanout"
_FANOUT_BOT_IDS_CACHE_TTL = GROUP_ONLINE_TTL_SEC
_FANOUT_BOT_IDS_CACHE: dict[int, tuple[float, list[int]]] = {}
_PENDING_REPLIES: set[tuple[int, int, str]] = set()
# 复读/接话的每群冷却（秒）。比 BotConfig 默认 5s 略长，进一步压一压刷屏感。
REPEATER_REPLY_COOLDOWN = 8
_fanout_slots: dict[int, list[float]] = {}


def fanout_slots(group_id: int) -> list[float]:
    now = time.monotonic()
    if len(_fanout_slots) >= 4096 and group_id not in _fanout_slots:
        _fanout_slots.pop(next(iter(_fanout_slots)))
    slots = _fanout_slots.setdefault(group_id, [])
    slots[:] = [ts for ts in slots if ts > now - 10]
    return slots


@dataclass(frozen=True, slots=True)
class FanoutGate:
    """resolve_fanout_gate 结果：lost 时 handler 勿查库接话；won 时由 fanout 发送。"""

    lost: bool = False

    won: bool = False

    bot_ids: tuple[int, ...] = ()


async def list_ready_fanout_bot_ids(group_id: int) -> list[int]:
    bot_ids = await list_fanout_bot_ids(group_id)
    if not bot_ids:
        return []
    ready = await asyncio.gather(
        *(BotConfig(bid, group_id, cooldown=REPEATER_REPLY_COOLDOWN).is_cooldown("repeat") for bid in bot_ids)
    )
    return [bid for bid, ok in zip(bot_ids, ready, strict=True) if ok]


async def repeater_can_attempt_reply(bot_id: int, group_id: int) -> bool:
    if not repeater_fanout_enabled():
        return await BotConfig(bot_id, group_id, cooldown=REPEATER_REPLY_COOLDOWN).is_cooldown("repeat")
    return bool(await list_ready_fanout_bot_ids(group_id))


def repeater_fanout_enabled() -> bool:
    return get_repeater_config().fanout_enabled and len(get_bots()) > 1


def select_fanout_bot_ids(bot_ids: list[int], *, max_bots: int) -> list[int]:
    upper = min(len(bot_ids), max_bots) if max_bots > 0 else len(bot_ids)
    if upper <= 0:
        return []
    return sorted(random.sample(bot_ids, random.randint(1, upper)))


def fanout_payload_from_event(
    event: GroupMessageEvent,
    bundle: ReplyBundle,
    *,
    fanout_bot_ids: list[int] | tuple[int, ...] | None = None,
) -> dict[str, Any]:

    if fanout_bot_ids and getattr(event, "self_id", None) not in fanout_bot_ids:
        step(
            (event.group_id, getattr(event, "message_id", None), getattr(event, "self_id", 0)),
            "repeater_delivery",
            "delegated",
        )
    return {
        "group_id": int(event.group_id),
        "user_id": int(event.user_id),
        "message_id": getattr(event, "message_id", None),
        "source_bot": getattr(event, "self_id", None),
        "raw_message": event_message_to_cq(event),
        "plain_text": (event.get_plaintext() or "").strip(),
        "time": int(event.time),
        "fanout_bot_ids": [int(x) for x in (fanout_bot_ids or ()) if int(x) > 0],
        "reply_bundle": {
            "answer_list": list(bundle.answer_list),
            "answer_keywords": bundle.answer_keywords,
            "message_pool": list(bundle.message_pool),
            "reply_mode": bundle.reply_mode,
            "reply_source": bundle.reply_source,
            "recent_hit": bundle.recent_hit,
            "repeat_hit": bundle.repeat_hit,
            "pick_path": bundle.pick_path,
            "corpus_token": getattr(bundle, "corpus_token", "global"),
        },
    }


def bundle_from_payload(payload: dict[str, Any]) -> ReplyBundle | None:

    raw = payload.get("reply_bundle")

    if not isinstance(raw, dict):
        return None

    answer_list = raw.get("answer_list")

    if not isinstance(answer_list, list) or not answer_list:
        return None

    keywords = str(raw.get("answer_keywords") or "")

    pool = raw.get("message_pool")

    if not isinstance(pool, list) or not pool:
        pool = list(answer_list)

    return ReplyBundle(
        answer_list=[str(x) for x in answer_list],
        answer_keywords=keywords,
        message_pool=[str(x) for x in pool],
        reply_mode=str(raw.get("reply_mode") or "normal"),
        reply_source=str(raw.get("reply_source") or "same_group"),
        recent_hit=bool(raw.get("recent_hit")),
        repeat_hit=bool(raw.get("repeat_hit")),
        pick_path=str(raw.get("pick_path") or "default"),
        corpus_token=str(raw.get("corpus_token") or "global"),
    )


async def bot_may_repeater_reply(bot_id: int, group_id: int) -> bool:

    cfg = BotConfig(bot_id, group_id)

    if await cfg.is_sleep():
        return False

    try:
        from packages.help.plugin_manager import is_plugin_disabled

        if await is_plugin_disabled("repeater", group_id, bot_id):
            return False

    except Exception:
        pass

    return True


async def list_fanout_bot_ids(group_id: int) -> list[int]:
    cached = _FANOUT_BOT_IDS_CACHE.get(group_id)
    now = time.monotonic()
    if cached is not None and cached[0] > now:
        return list(cached[1])

    from pallas.core.platform.multi_bot.group_fleet_probe import list_group_online_bot_ids

    ids = await list_group_online_bot_ids(group_id)

    if not ids:
        return []

    allowed = await asyncio.gather(*(bot_may_repeater_reply(bid, group_id) for bid in ids))

    result = [bid for bid, ok in zip(ids, allowed, strict=True) if ok]
    _FANOUT_BOT_IDS_CACHE[group_id] = (now + _FANOUT_BOT_IDS_CACHE_TTL, list(result))
    return result


async def resolve_fanout_gate(event: GroupMessageEvent) -> FanoutGate:
    """一次 list + claim；失败者 lost=True，成功者 won=True 并带上 bot_ids。"""

    group_id = int(event.group_id)
    if not repeater_fanout_enabled():
        return FanoutGate()

    bot_ids = await list_fanout_bot_ids(group_id)

    if len(bot_ids) < 2:
        return FanoutGate()

    bot_ids = select_fanout_bot_ids(
        bot_ids,
        max_bots=int(get_repeater_config().fanout_max_bots),
    )

    if not await try_claim_group_message_once(
        _FANOUT_PLUGIN,
        event.group_id,
        event.user_id,
        event.get_plaintext(),
        event.time,
    ):
        return FanoutGate(lost=True)

    return FanoutGate(won=True, bot_ids=tuple(bot_ids))


async def _run_repeater_reply_send(bot_id: int, group_id: int, answers) -> None:
    try:
        await send_repeater_answers(bot_id, group_id, answers)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.warning("Repeater background reply failed for bot [{}] in group [{}]: [{}]", bot_id, group_id, e)


def dispatch_repeater_reply(bot_id: int, group_id: int, answers) -> None:
    """单牛接话：sleep + 多段 send 放到后台，避免占用 on_message matcher 墙钟。"""
    asyncio.create_task(
        _run_repeater_reply_send(int(bot_id), int(group_id), answers),
        name=f"repeater_reply_{bot_id}_{group_id}",
    )


async def send_repeater_answers(bot_id: int, group_id: int, answers, *, fanout: bool = False) -> None:
    pending = set()
    key = group_id, getattr(answers, "source_message_id", None), bot_id
    step(key, "deferred")
    if isinstance(answers, PreparedReplies):
        pending = {(bot_id, group_id, str(msg).strip()) for msg in answers.messages}
        if pending & _PENDING_REPLIES:
            step(key, "repeater_delivery", "duplicate")
            return
    _PENDING_REPLIES.update(pending)
    try:
        await deliver_repeater_answers(bot_id, group_id, answers, fanout=fanout)
        step(key, "repeater_delivery", "filtered")
    except (Exception, asyncio.CancelledError):
        step(key, "repeater_delivery", "failed")
        raise
    finally:
        _PENDING_REPLIES.difference_update(pending)


async def deliver_repeater_answers(bot_id: int, group_id: int, answers, *, fanout: bool) -> None:

    from packages.repeater import post_proc

    from .ban_manager import BanManager
    from .message_payload import media_unavailable, quarantine_media, replay_blocked

    log_tag = "fanout" if fanout else "reply"
    send_context = "repeater_fanout" if fanout else "repeater_reply"
    first_send_deadline = time.monotonic() + REPEATER_REPLY_COOLDOWN

    config = BotConfig(bot_id, group_id)

    await config.refresh_cooldown("repeat")

    delay = random.randint(2, 5)

    try:
        bot = get_bot(str(bot_id))

    except ValueError:
        step((group_id, getattr(answers, "source_message_id", None), bot_id), "repeater_delivery", "offline")
        logger.warning("repeater{}: bot [{}] not connected on this worker", "_fanout" if fanout else "", bot_id)

        return

    route_recorded = False
    claimed = False
    source_id = answers.source_message_id if isinstance(answers, PreparedReplies) else None
    key = group_id, source_id, bot_id

    async def record_route_once() -> None:
        nonlocal route_recorded
        if route_recorded:
            return
        route_recorded = True
        record_bot_llm_route("repeater", "corpus_select")

    async for item in answers:
        if media_unavailable(bot_id, item):
            continue
        msg = await post_proc(item, bot_id, group_id)
        if not msg:
            continue

        logger.debug(
            "[Repeater] Bot [{}] prepared a [{}] reply in group [{}]",
            bot_id,
            log_tag,
            group_id,
        )

        step(key, "postprocess")
        await asyncio.sleep(delay)
        step(key, "typing")

        await config.refresh_cooldown("repeat")

        from pallas.product.llm.secret_guard import check_outbound_leak, log_secret_leak

        if replay_blocked(msg, bot_id, group_id):
            continue
        leaked, leak_reason = check_outbound_leak(str(msg or ""))
        if leaked:
            log_secret_leak("group", leak_reason, str(msg or ""))
            continue

        if isinstance(answers, PreparedReplies):
            cfg = get_repeater_config().for_group(group_id)
            if not (cfg.repeater_repeat_enabled if answers.continuous_repeat else cfg.repeater_answer_enabled):
                return
        if isinstance(answers, PreparedReplies) and answers.corpus_token is not None:
            if answers.corpus_token != scope_token(corpus_scope(group_id)):
                trace_decision(group_id, source_id, bot_id, "repeater_delivery", "scope_changed")
                return

        if first_send_deadline is not None and time.monotonic() >= first_send_deadline:
            trace_decision(group_id, source_id, bot_id, "repeater_delivery", "expired")
            return
        slots = None
        if fanout and not (isinstance(answers, PreparedReplies) and answers.continuous_repeat):
            slots = fanout_slots(group_id)
            if len(slots) >= 4:
                trace_decision(group_id, source_id, bot_id, "repeater_delivery", "fanout_limit")
                return

        if not claimed and isinstance(answers, PreparedReplies):
            step(key, "outbound")
            claimed = claim_reply(group_id, source_id, bot_id, "fanout" if fanout else "repeater")
            if not claimed:
                step(key, "repeater_delivery", "duplicate")
                return

        if slots is not None:
            slots.append(time.monotonic())
        try:
            from pallas.product.llm.sticker_followup import suppress_outgoing_sticker_followup

            token = send_key.set(key)
            try:
                with (
                    send_deadline(first_send_deadline),
                    suppress_outgoing_sticker_followup(),
                    capture_send_queue_wait(lambda _: step(key, "queue")),
                ):
                    result = await bot.send_group_msg(group_id=group_id, message=msg)
            finally:
                send_key.reset(token)
            first_send_deadline = None
            if message_preview_enabled():
                capture_delivered(key, msg.extract_plain_text())
            if isinstance(answers, PreparedReplies):
                from pallas.core.platform.ingress.repeater_groups import record_delivery

                mode = "cross" if answers.reply_source == "cross_group" else "local"
                record_delivery(key, "repeat" if answers.continuous_repeat else mode)
            trace_decision(group_id, source_id, bot_id, "repeater_delivery", "sent")
            from pallas.core.platform.ai_callback.delivery import parse_delivery_message_id
            from pallas.product.llm.bot_reply_context import record_bot_reply_context

            message_id = parse_delivery_message_id(result)
            if isinstance(answers, PreparedReplies):
                await answers.confirm(msg, message_id)
            record_bot_reply_context(
                group_id=group_id,
                bot_id=bot_id,
                message_id=message_id,
                text=str(msg),
            )
            logger.info(
                format_plugin_event(
                    "fanout" if fanout else "reply",
                    f"Bot [{bot_id}] replied in group [{group_id}]: {msg}",
                )
            )
            await record_route_once()

        except SendExpiredError:
            trace_decision(group_id, source_id, bot_id, "repeater_delivery", "expired")
            return
        except BOT_SEND_UNAVAILABLE_ERRORS as e:
            trace_decision(group_id, source_id, bot_id, "repeater_delivery", "unavailable")
            log_bot_send_unavailable(e, context=send_context, bot=bot_id, group=group_id)

            return

        except ActionFailed as e:
            from pallas.api.platform import classify_send_queue_error, forget_group_bot, is_risk_limited_send_error

            reason = classify_send_queue_error("send_group_msg", e)
            trace_decision(
                group_id, source_id, bot_id, "repeater_delivery", reason if first_send_deadline else "partial"
            )
            if reason == "bot_not_in_group":
                forget_group_bot(group_id, bot_id)
                _FANOUT_BOT_IDS_CACHE.pop(group_id, None)
                return

            if is_risk_limited_send_error("send_group_msg", e):
                return
            if reason in {"media_download_failed", "invalid_message_payload"}:
                if reason == "invalid_message_payload" and "http download failed" in str(e).lower():
                    quarantine_media(bot_id, item)
                continue

            if not await BotConfig(bot_id).security():
                continue

            from packages.repeater import is_shutup

            shutup = await is_shutup(bot_id, group_id)

            if not shutup:
                logger.debug("[Repeater] Bot [{}] prepared a [{}] mute in group [{}]", bot_id, log_tag, group_id)

                if isinstance(answers, PreparedReplies):
                    await BanManager.ban_keywords(
                        group_id, answers.pre_keywords, answers.reply_keywords, "ActionFailed"
                    )

                break
        else:
            from .sticker_followup import maybe_send_repeater_sticker_followup

            await maybe_send_repeater_sticker_followup(bot, group_id, str(msg))

        delay = random.randint(1, 3)


async def run_repeater_reply_for_bot(bot_id: int, payload: dict[str, Any]) -> None:

    group_id = int(payload["group_id"])
    key = group_id, payload.get("message_id"), bot_id
    step(key, "stagger")

    if not await bot_may_repeater_reply(bot_id, group_id):
        step(key, "candidate", "unavailable")
        return

    config = BotConfig(bot_id, group_id, cooldown=REPEATER_REPLY_COOLDOWN)

    if not await config.is_cooldown("repeat"):
        step(key, "candidate", "unavailable")
        return

    bundle = bundle_from_payload(payload)

    if bundle is None:
        step(key, "candidate", "none")
        return

    chat_data = ChatData(
        group_id=group_id,
        user_id=int(payload["user_id"]),
        message_id=int(payload.get("message_id") or 0) or None,
        raw_message=str(payload["raw_message"]),
        plain_text=str(payload["plain_text"]),
        time=int(payload["time"]),
        bot_id=bot_id,
    )

    peers_raw = payload.get("fanout_bot_ids")
    peers = [int(x) for x in peers_raw] if isinstance(peers_raw, list) else None
    plan = Responder.pick_fanout_plan(bundle, bot_id, peer_bot_ids=peers)

    if plan is None:
        step(key, "answer", "duplicate")
        return

    chat = Chat(chat_data)

    answers = await chat.answer_from_bundle(bundle, plan=plan)
    step(key, "answer", "filtered" if answers is None else "accepted")

    if answers is None:
        return

    await send_repeater_answers(bot_id, group_id, answers, fanout=True)


async def dispatch_repeater_fanout(
    event: GroupMessageEvent,
    bot_ids: list[int] | tuple[int, ...],
    bundle: ReplyBundle,
) -> None:
    ids = list(bot_ids)
    await dispatch_repeater_fanout_payload(
        ids,
        fanout_payload_from_event(event, bundle, fanout_bot_ids=ids),
    )


async def dispatch_repeater_fanout_payload(
    bot_ids: list[int] | tuple[int, ...],
    payload: dict[str, Any],
) -> None:
    group_id = int(payload["group_id"])
    ids = [int(bot_id) for bot_id in bot_ids]
    stagger = 0.35

    from pallas.core.platform.shard.presence import bot_has_cluster_connection, bot_has_local_connection

    local: list[tuple[int, int]] = []
    for i, bid in enumerate(ids):
        if not bot_has_cluster_connection(bid):
            logger.debug(f"Repeater fanout skipped offline bot [{bid}] in group [{group_id}]")
            continue
        delay = i * stagger
        if bot_has_local_connection(bid):
            local.append((bid, delay))

    for bid, delay in local:
        asyncio.create_task(
            _delayed_local_reply(delay, bid, payload),
            name=f"repeater_fanout_{bid}_{group_id}",
        )


async def _delayed_local_reply(delay: float, bot_id: int, payload: dict[str, Any]) -> None:
    if payload.get("source_bot"):
        branch((payload["group_id"], payload.get("message_id"), payload["source_bot"]), bot_id)
    if delay > 0:
        await asyncio.sleep(delay)

    try:
        await run_repeater_reply_for_bot(bot_id, payload)

    except Exception as e:
        step((payload["group_id"], payload.get("message_id"), bot_id), "repeater_delivery", "failed")
        logger.warning("Repeater fanout local reply failed for bot [{}]: [{}]", bot_id, e)

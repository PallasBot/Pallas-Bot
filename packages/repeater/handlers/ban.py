"""「不可以」禁用与撤回联动。"""

# ruff: noqa: TC002

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from nonebot import logger, on_message, on_notice
from nonebot.adapters import Bot  # noqa: TC002
from nonebot.adapters.onebot.v11 import GroupMessageEvent, GroupRecallNoticeEvent, Message
from nonebot.exception import ActionFailed, NetworkError
from nonebot.rule import Rule
from nonebot.typing import T_State  # noqa: TC002

from pallas.api.logging import format_plugin_event
from pallas.api.perm import group_message_permission_for_command
from pallas.core.foundation.logging.bridge import format_business_event
from pallas.core.shared.dream_ban_ack_state import DREAM_BAN_ACK_SENT_STATE_KEY
from pallas.core.shared.reply_command_rule import (
    event_has_reply_target,
    event_targets_self,
    extract_reply_id_from_raw_message,
)
from pallas.core.shared.utils.array2cqcode import try_convert_to_cqcode
from pallas.product.llm.reply_snapshot import apply_llm_negative_feedback_for_bot_message

from ..ban_state import REPEATER_BAN_ACK_SENT_STATE_KEY
from ..model import Chat

_CQ_URL_STRIP_RE = re.compile(r"(\[CQ\:.+)(?:,url=*)(\])")
_RECALL_TOKEN_RE = re.compile(r"\[[^\]]*\]|\w+")
_BAN_ACK_TEXT = "这对角可能会不小心撞倒些家具，我会尽量小心。"


async def apply_llm_negative_feedback_safely(
    *,
    bot_id: int | str,
    group_id: int | str,
    bot_message_id: int | str,
    actor_id: int | str,
    reason: str,
) -> bool:
    try:
        result = await apply_llm_negative_feedback_for_bot_message(
            bot_id=str(bot_id),
            group_id=str(group_id),
            bot_message_id=str(bot_message_id),
            actor_id=str(actor_id),
            reason=reason,
        )
        return result is not None and result.applied
    except Exception:
        from pallas.core.foundation.logging import log_rate_limited

        log_rate_limited(
            logger,
            "warning",
            "repeater.ban.llm_negative_feedback_failed",
            "LLM negative feedback failed for bot [{}] in group [{}]",
            bot_id,
            group_id,
        )
        return False


async def finish_ban_ack(finish, event: GroupMessageEvent | GroupRecallNoticeEvent) -> None:
    """回执发送失败（如 QQ result=120）不影响已完成的 ban。"""
    try:
        await finish(_BAN_ACK_TEXT)
    except (ActionFailed, NetworkError) as e:
        logger.warning(
            "bot [{}] ban ack send failed group [{}]: {}",
            event.self_id,
            event.group_id,
            e,
        )


def normalize_cq_ban_token(token: str) -> str:
    return _CQ_URL_STRIP_RE.sub(r"\1\2", str(token))


def extract_ban_reply_raw_from_message(message: Message | str | list[dict]) -> str:
    if not isinstance(message, Message):
        if isinstance(message, list):
            segments = []
            for item in message:
                if not isinstance(item, dict):
                    continue
                try:
                    converted = try_convert_to_cqcode([item])
                except Exception:
                    continue
                if isinstance(converted, str):
                    segments.append(converted)
            message = "".join(segments)
        elif isinstance(message, str):
            message = try_convert_to_cqcode(message)
        else:
            message = ""
        try:
            message = Message(message)
        except (TypeError, ValueError):
            message = Message()

    raw_message = "".join(normalize_cq_ban_token(str(item)) for item in message)
    if not raw_message.strip():
        raw_message = message.extract_plain_text()
    return raw_message


def ban_raw_from_recalled_api_payload(message_payload: str) -> str:
    return "".join(
        normalize_cq_ban_token(item) for item in _RECALL_TOKEN_RE.findall(try_convert_to_cqcode(message_payload))
    )


@dataclass(frozen=True)
class BanTarget:
    status: Literal["verified", "mismatch", "unavailable"]
    message_id: int | None
    raw: str = ""


async def resolve_ban_reply_raw(bot: Bot, event: GroupMessageEvent) -> BanTarget:
    reply_id = event.reply.message_id if event.reply else extract_reply_id_from_raw_message(event.raw_message)
    if reply_id is None:
        return BanTarget("unavailable", None)

    try:
        msg = await bot.get_msg(message_id=reply_id)
    except (ActionFailed, NetworkError, TimeoutError):
        logger.warning(
            format_business_event("禁言目标读取", "失败", bot=event.self_id, group=event.group_id, message_id=reply_id)
        )
        return BanTarget("unavailable", reply_id)

    if not isinstance(msg, dict) or not isinstance(msg.get("sender"), dict):
        return BanTarget("unavailable", reply_id)
    group, sender = msg.get("group_id"), msg["sender"].get("user_id")
    if group is None or sender is None:
        return BanTarget("unavailable", reply_id)
    if (
        str(group) != str(event.group_id)
        or str(sender) != str(event.self_id)
        or str(msg.get("message_id", reply_id)) != str(reply_id)
    ):
        return BanTarget("mismatch", reply_id)
    raw = extract_ban_reply_raw_from_message(msg.get("message") or "")
    return BanTarget("verified", reply_id, raw)


async def is_reply(event: GroupMessageEvent) -> bool:
    return event_has_reply_target(event)


async def is_ban_reply_trigger(event: GroupMessageEvent) -> bool:
    if "不可以" not in event.get_plaintext():
        return False
    if not await is_reply(event):
        return False
    if event.reply:
        return event.reply.sender.user_id == event.self_id
    return event_targets_self(event)


async def is_admin_recall_self_msg(bot: Bot, event: GroupRecallNoticeEvent):
    self_id = event.self_id
    user_id = event.user_id
    group_id = event.group_id
    operator_id = event.operator_id
    if self_id != user_id:
        return False
    if operator_id == self_id:
        return False
    try:
        operator_info = await bot.get_group_member_info(group_id=group_id, user_id=operator_id)
    except ActionFailed as e:
        logger.warning("bot [{}] recall operator lookup failed group [{}]: {}", self_id, group_id, e)
        return False
    return operator_info.get("role") in {"owner", "admin"}


async def message_is_ban(bot: Bot, event: GroupMessageEvent, state: T_State) -> bool:
    return event.get_plaintext().strip() == "不可以发这个"


async def is_ban_latest_trigger(bot: Bot, event: GroupMessageEvent, state: T_State) -> bool:
    if not await message_is_ban(bot, event, state):
        return False
    return not event_has_reply_target(event) and event_targets_self(event)


ban_msg = on_message(
    rule=Rule(is_ban_reply_trigger),
    priority=5,
    block=True,
    permission=group_message_permission_for_command("repeater.ban"),
)

ban_recalled_msg = on_notice(
    rule=Rule(is_admin_recall_self_msg),
    priority=5,
    block=True,
)
ban_recalled_msg.__pallas_notice_types__ = ("group_recall",)

ban_msg_latest = on_message(
    rule=Rule(is_ban_latest_trigger),
    priority=5,
    block=True,
    permission=group_message_permission_for_command("repeater.ban_latest"),
)


async def ban_safely(group_id: int, bot_id: int, raw_message: str, reason: str, message_id: int) -> bool:
    try:
        return await Chat.ban(group_id, bot_id, raw_message, reason, message_id)
    except Exception as exc:
        logger.warning(
            "Bot [{}] failed to ban repeater message [{}] in group [{}] due to [{}]",
            bot_id,
            message_id,
            group_id,
            type(exc).__name__,
        )
        return False


@ban_msg.handle()
async def handle_ban_reply(bot: Bot, event: GroupMessageEvent, state: T_State):
    target = await resolve_ban_reply_raw(bot, event)
    message_id = target.message_id
    if target.status != "verified" or message_id is None:
        logger.info(
            "Bot [{}] could not verify ban target [{}] in group [{}] due to [{}]",
            event.self_id,
            message_id,
            event.group_id,
            target.status,
        )
        return
    raw_message = target.raw

    try:
        await bot.delete_msg(message_id=message_id)
        recalled = True
    except (ActionFailed, NetworkError):
        recalled = False
    feedback = await apply_llm_negative_feedback_safely(
        bot_id=event.self_id,
        group_id=event.group_id,
        bot_message_id=message_id,
        actor_id=event.user_id,
        reason="not_allowed_reply",
    )
    banned = await ban_safely(event.group_id, event.self_id, raw_message, str(event.user_id), message_id)
    logger.info(
        format_plugin_event(
            "ban",
            f"Bot [{event.self_id}] processed message [{message_id}] in group [{event.group_id}] "
            f"for user [{event.user_id}]: recall [{recalled}], LLM feedback [{feedback}], repeater ban [{banned}]",
        )
    )
    if recalled or feedback or banned:
        await acknowledge_once(event, state, ban_msg.finish)


async def acknowledge_once(event, state: T_State, finish) -> None:
    if state.get(DREAM_BAN_ACK_SENT_STATE_KEY) or state.get(REPEATER_BAN_ACK_SENT_STATE_KEY):
        return
    state[REPEATER_BAN_ACK_SENT_STATE_KEY] = True
    await finish_ban_ack(finish, event)


@ban_recalled_msg.handle()
async def handle_ban_recalled(bot: Bot, event: GroupRecallNoticeEvent, state: T_State):
    try:
        msg = await bot.get_msg(message_id=event.message_id)
    except (ActionFailed, NetworkError):
        logger.warning(
            "[Repeater] Failed to read mute target for bot [{}] and message [{}]", event.self_id, event.message_id
        )
        raw_message = ""
    else:
        raw_message = ban_raw_from_recalled_api_payload(msg["message"])

    feedback = await apply_llm_negative_feedback_safely(
        bot_id=event.self_id,
        group_id=event.group_id,
        bot_message_id=event.message_id,
        actor_id=event.operator_id,
        reason="admin_recall",
    )
    banned = await ban_safely(
        event.group_id, event.self_id, raw_message, f"recall by {event.operator_id}", event.message_id
    )
    logger.info(
        "Bot [{}] processed recalled message [{}] in group [{}]: LLM feedback [{}], repeater ban [{}]",
        event.self_id,
        event.message_id,
        event.group_id,
        feedback,
        banned,
    )
    if banned or feedback:
        await acknowledge_once(event, state, ban_recalled_msg.finish)


@ban_msg_latest.handle()
async def handle_ban_latest(bot: Bot, event: GroupMessageEvent, state: T_State):
    if await Chat.ban(event.group_id, event.self_id, "", str(event.user_id)):
        logger.info(
            format_plugin_event(
                "ban",
                f"Bot [{event.self_id}] banned its latest repeater reply in group [{event.group_id}] "
                f"at user [{event.user_id}]'s request",
            )
        )
        await acknowledge_once(event, state, ban_msg_latest.finish)
    else:
        logger.info("Bot [{}] found no latest repeater reply to ban in group [{}]", event.self_id, event.group_id)

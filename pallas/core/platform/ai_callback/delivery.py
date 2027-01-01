"""AI 回调结果投递到 QQ 群。"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass

from nonebot import logger
from nonebot.adapters.onebot.v11 import Message, MessageSegment
from nonebot.adapters.onebot.v11.exception import NetworkError
from nonebot.exception import ActionFailed

_CALLBACK_SEND_ERRORS = (ActionFailed, NetworkError)


@dataclass(frozen=True)
class DeliveryReceipt:
    delivered: bool
    message_id: int | None = None
    blocked: bool = False
    quote_invalid: bool = False


_INVALID_QUOTE = re.compile(
    r"(?:引用|回复)(?:的|目标|原)?消息(?:已被|已|被)?(?:不存在|撤回|删除|失效|无效)"
    r"|(?:reply|quoted?) (?:message|target|id)(?: is| was| has been)? "
    r"(?:not found|invalid|deleted|recalled|does not exist)",
    re.IGNORECASE,
)


def invalid_quote_error(error: ActionFailed) -> bool:
    info = getattr(error, "info", {})
    return any(_INVALID_QUOTE.search(str(info.get(key, ""))) for key in ("wording", "message", "msg"))


@dataclass
class MediaDeliveryEvidence:
    request_id: str
    processing_id: str
    started_at: float | None = None
    finished_at: float | None = None
    confirmed: bool | None = None
    failure_detail: str | None = None

    async def begin(self) -> None:
        from pallas.core.platform.ai_callback.media_task_ledger import record_media_task_delivery_started

        if self.started_at is not None:
            raise RuntimeError("media send already attempted")
        self.started_at = time.time()
        await asyncio.to_thread(
            record_media_task_delivery_started,
            self.request_id,
            processing_id=self.processing_id,
            at=self.started_at,
        )

    def finish(self, delivered: bool) -> None:
        self.confirmed = delivered
        if self.started_at is not None:
            self.finished_at = time.time()


async def _call_group_media_api(bot, group_id: int, message: Message, evidence: MediaDeliveryEvidence | None) -> None:
    if evidence is None:
        await bot.call_api("send_group_msg", message=message, group_id=group_id)
        return
    from pallas.core.platform.ingress.send_queue import send_queue_installed, single_send_attempt

    # With queue installed, record start in the worker after waiting/rate limiting,
    # or in the direct adapter bypass. Otherwise record immediately before call_api.
    with single_send_attempt(evidence.begin):
        if not send_queue_installed():
            await evidence.begin()
        try:
            await bot.call_api("send_group_msg", message=message, group_id=group_id)
        except _CALLBACK_SEND_ERRORS as exc:
            evidence.failure_detail = "ActionFailed" if isinstance(exc, ActionFailed) else "NetworkError"
            if isinstance(exc, ActionFailed) and evidence.started_at is not None:
                evidence.finish(False)
            raise
        evidence.finish(True)


def parse_delivery_message_id(value: object) -> int | None:
    candidate = value.get("message_id") if isinstance(value, Mapping) else getattr(value, "message_id", None)
    if candidate is None:
        data = value.get("data") if isinstance(value, Mapping) else getattr(value, "data", None)
        candidate = data.get("message_id") if isinstance(data, Mapping) else getattr(data, "message_id", None)

    if isinstance(candidate, bool):
        return None
    if isinstance(candidate, int):
        parsed = candidate
    elif isinstance(candidate, str):
        text = candidate.strip()
        digits = text[1:] if text[:1] in {"+", "-"} else text
        if not digits or not digits.isdecimal():
            return None
        try:
            parsed = int(text, 10)
        except (ValueError, OverflowError):
            return None
    else:
        return None
    return parsed if parsed != 0 else None


def build_group_text_message(
    text: str,
    *,
    reply_to_message_id: int | None = None,
    at_user_id: int | None = None,
) -> str | Message:
    if not reply_to_message_id and not at_user_id and "[cq:" not in text.lower():
        return text
    message = Message()
    if reply_to_message_id:
        message += MessageSegment.reply(reply_to_message_id)
    if at_user_id:
        message += MessageSegment.at(at_user_id)
    message += MessageSegment.text(text)
    return message


async def send_group_message(
    bot,
    group_id: int,
    message: str,
    *,
    reply_to_message_id: int | None = None,
    at_user_id: int | None = None,
) -> bool:
    receipt = await send_group_message_with_receipt(
        bot,
        group_id,
        message,
        reply_to_message_id=reply_to_message_id,
        at_user_id=at_user_id,
    )
    return receipt.delivered


async def send_group_message_with_receipt(
    bot,
    group_id: int,
    message: str,
    *,
    reply_to_message_id: int | None = None,
    at_user_id: int | None = None,
) -> DeliveryReceipt:
    from pallas.product.llm.secret_guard import check_outbound_leak, log_secret_leak

    leaked, leak_reason = check_outbound_leak(str(message or ""))
    if leaked:
        log_secret_leak("group", leak_reason, str(message or ""))
        return DeliveryReceipt(delivered=False, blocked=True)
    outgoing = build_group_text_message(
        message,
        reply_to_message_id=reply_to_message_id,
        at_user_id=at_user_id,
    )
    logger.debug(
        f"Bot [{getattr(bot, 'self_id', '<unknown>')}] sending a message to group [{group_id}], "
        f"length [{len(message or '')}]"
    )
    try:
        result = await bot.call_api(
            "send_group_msg",
            **{
                "message": outgoing,
                "group_id": group_id,
            },
        )
        logger.debug(
            f"Bot [{getattr(bot, 'self_id', '<unknown>')}] sent a message to group [{group_id}], "
            f"length [{len(message or '')}]"
        )
        return DeliveryReceipt(
            delivered=True,
            message_id=parse_delivery_message_id(result),
        )
    except (ActionFailed, NetworkError, TimeoutError) as e:
        logger.warning("AI callback failed to send group message to group [{}]: [{}].", group_id, e)
        invalid = bool(reply_to_message_id) and isinstance(e, ActionFailed) and invalid_quote_error(e)
        return DeliveryReceipt(delivered=False, quote_invalid=invalid)


async def send_group_image_url(
    bot,
    group_id: int,
    image_url: str,
    *,
    at_user_id: int | None = None,
    propagate_network_error: bool = False,
) -> bool:
    url = str(image_url or "").strip()
    if not url.startswith(("http://", "https://")):
        return False
    message = Message()
    if at_user_id is not None:
        message += MessageSegment.at(at_user_id)
    message += MessageSegment.image(url)
    logger.debug(
        "AI callback is sending an image URL for group [{}] from bot [{}].",
        group_id,
        getattr(bot, "self_id", "<unknown>"),
    )
    try:
        await bot.call_api(
            "send_group_msg",
            **{
                "message": message,
                "group_id": group_id,
            },
        )
        return True
    except _CALLBACK_SEND_ERRORS as e:
        if propagate_network_error and isinstance(e, NetworkError):
            raise
        logger.warning("AI callback failed to send image URL to group [{}]: [{}].", group_id, e)
        return False


async def send_group_image(
    bot,
    group_id: int,
    image_bytes: bytes,
    *,
    at_user_id: int | None = None,
    evidence: MediaDeliveryEvidence | None = None,
) -> bool:
    from pallas.core.platform.plugin_runtime.resolve import import_plugin_submodule

    image_api = import_plugin_submodule("draw", "image_api")
    if not image_bytes:
        return False
    if not image_api.is_valid_generated_image(image_bytes):
        if evidence is not None:
            evidence.failure_detail = "invalid_image"
        logger.warning(
            "AI callback rejected image for group [{}] with length [{}].",
            group_id,
            len(image_bytes),
        )
        return False
    message = image_api.optional_message_at_user(at_user_id, MessageSegment.image(image_bytes))
    logger.debug(
        "AI callback is sending an image for unknown task from bot [{}] to group [{}], bytes [{}], at user [{}].",
        getattr(bot, "self_id", "<unknown>"),
        group_id,
        len(image_bytes),
        at_user_id,
    )
    try:
        await _call_group_media_api(bot, group_id, message, evidence)
        logger.debug(
            "AI callback sent an image for unknown task from bot [{}] to group [{}], bytes [{}], at user [{}].",
            getattr(bot, "self_id", "<unknown>"),
            group_id,
            len(image_bytes),
            at_user_id,
        )
        return True
    except _CALLBACK_SEND_ERRORS as e:
        if evidence is not None:
            from pallas.core.foundation.logging.throttle import log_rate_limited

            log_rate_limited(
                logger, "warning", "media_delivery.image", "AI media image delivery error [{}]", type(e).__name__
            )
        else:
            logger.warning("AI callback failed to send group image to group [{}]: [{}].", group_id, e)
        return False


async def send_group_voice(
    bot,
    group_id: int,
    audio_bytes: bytes,
    *,
    evidence: MediaDeliveryEvidence | None = None,
) -> bool:
    if not audio_bytes:
        return False
    logger.debug(
        "AI callback is sending voice for unknown task from bot [{}] to group [{}], bytes [{}].",
        getattr(bot, "self_id", "<unknown>"),
        group_id,
        len(audio_bytes),
    )
    try:
        await _call_group_media_api(bot, group_id, MessageSegment.record(file=audio_bytes), evidence)
        logger.debug(
            "AI callback sent voice for unknown task from bot [{}] to group [{}], bytes [{}].",
            getattr(bot, "self_id", "<unknown>"),
            group_id,
            len(audio_bytes),
        )
        return True
    except _CALLBACK_SEND_ERRORS as e:
        if evidence is not None:
            from pallas.core.foundation.logging.throttle import log_rate_limited

            log_rate_limited(
                logger, "warning", "media_delivery.voice", "AI media voice delivery error [{}]", type(e).__name__
            )
        else:
            logger.warning("AI callback failed to send voice to group [{}]: [{}].", group_id, e)
        return False

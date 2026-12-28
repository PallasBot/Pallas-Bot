"""群消息旁路记录器：按本地审查留存策略批量写入 message 表。

初衷是让 chat.history / chat.recent_summary 这类「最近聊了什么」工具拿到完整的群消息，
而不是只依赖 repeater 抢占链路（claim 失败、被 scrub、self 消息、fleet 消息、队列满、
worker 停机等场景都会漏记）。

本模块在事件入口最早处捕获 (GroupMessageEvent)，走独立的有界队列 + 后台 writer 批量落库，
不阻塞消息处理主循环，也不参与任何 discard 决策。message 表已对
(group_id, bot_id, message_id, time, user_id) 幂等写入，重复捕获不会产生重复行。
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
from typing import TYPE_CHECKING

from nonebot.log import logger

from pallas.core.foundation.db import Message, make_message_repository
from pallas.core.platform.ingress.message_payload import event_message_to_cq
from pallas.core.shared.reply_command_rule import extract_reply_id_from_raw_message

if TYPE_CHECKING:
    from nonebot.adapters import Bot, Event
    from nonebot.adapters.onebot.v11 import GroupMessageEvent

_QUEUE_MAX = 4096
_FLUSH_BATCH_SIZE = 256
_SHUTDOWN_DRAIN_TIMEOUT = 2.0


def build_message(event: GroupMessageEvent, bot: Bot) -> Message:
    """从群消息事件构造 message 表记录（字段对齐 Message 模型）。"""
    sender = getattr(event, "sender", None)
    sender_name = getattr(sender, "card", "") or getattr(sender, "nickname", "") or ""
    raw_message = event_message_to_cq(event)
    plain_text = str(event.get_plaintext() or "")
    from pallas.product.llm.secret_guard import collect_secret_values, redact_secrets

    secrets = collect_secret_values()
    same_text = raw_message == plain_text
    raw_message, _raw_hit = redact_secrets(raw_message, secrets=secrets)
    if same_text:
        plain_text = raw_message
    else:
        plain_text, _plain_hit = redact_secrets(plain_text, secrets=secrets)
    return Message.model_construct(
        group_id=int(getattr(event, "group_id", 0) or 0),
        user_id=int(getattr(event, "user_id", 0) or 0),
        bot_id=int(getattr(bot, "self_id", 0) or 0),
        raw_message=raw_message,
        is_plain_text="[CQ:" not in raw_message and bool(plain_text),
        plain_text=plain_text,
        keywords="",
        sender_name=sender_name,
        message_id=int(getattr(event, "message_id", 0) or 0) or None,
        reply_to_message_id=extract_reply_id_from_raw_message(raw_message),
        suppressed_by_rage=False,
        time=int(getattr(event, "time", 0) or 0),
    )


@dataclass(slots=True)
class MessageReceipt:
    key: tuple[int, int, int, int, int] | None = None


def message_persisted(event: Event, payload: dict[str, object]) -> bool:
    receipt = getattr(event, "_pallas_message_receipt", None)
    return isinstance(receipt, MessageReceipt) and receipt.key == (
        payload.get("group_id"),
        payload.get("bot_id"),
        payload.get("message_id"),
        payload.get("time"),
        payload.get("user_id"),
    )


class MessageRecorder:
    """有界队列 + 后台批量落库的旁路记录器。"""

    def __init__(self, *, queue_max: int = _QUEUE_MAX, batch_size: int = _FLUSH_BATCH_SIZE) -> None:
        self._queue: asyncio.Queue[tuple[Message, MessageReceipt]] = asyncio.Queue(maxsize=queue_max)
        self._batch_size = batch_size
        self._repo = make_message_repository()
        self._writer: asyncio.Task[None] | None = None
        self._enabled = True

    def capture(self, event: Event, bot: Bot) -> None:
        if not self._enabled:
            return
        from nonebot.adapters.onebot.v11 import GroupMessageEvent

        if not isinstance(event, GroupMessageEvent):
            return
        from pallas.product.message_scrub.scrub_command import match_scrub_command

        # 严格合法的群屏蔽词命令（无论是否授权）不入库，避免原参数落 message 表。
        if match_scrub_command(bot, event) is not None:
            return
        try:
            from pallas.product.message_scrub import (
                bot_scrub_extra_hits,
                get_message_scrub_config,
                is_message_scrub_blocked_sync,
                is_message_scrub_enabled,
            )

            policy = get_message_scrub_config()
            shared_blocked = None
            if policy.scrub_history_mark or not policy.scrub_history_retain:
                plain_text = event.get_plaintext().strip()
                # message 表行在同群多 Bot 间共享读取，scrub_blocked 仅记录与账号无关的全局与群词表命中；
                # Bot 专属词在读取侧按消费账号复查，避免跨账号污染或漏滤。
                shared_blocked = is_message_scrub_blocked_sync(
                    plain_text=plain_text,
                    raw_message=event.raw_message,
                    group_id=event.group_id,
                    bot_id=None,
                )
                if not policy.scrub_history_retain and (
                    shared_blocked
                    or (
                        is_message_scrub_enabled()
                        and bot_scrub_extra_hits(
                            bot_id=int(bot.self_id),
                            plain_text=plain_text,
                            raw_message=event.raw_message,
                        )
                    )
                ):
                    return
            message = build_message(event, bot)
            if policy.scrub_history_mark:
                message.scrub_blocked = shared_blocked
        except Exception:
            logger.exception("message_recorder build message failed")
            return
        try:
            receipt = MessageReceipt()
            event._pallas_message_receipt = receipt
            self._queue.put_nowait((message, receipt))
        except asyncio.QueueFull:
            logger.warning("message_recorder queue full, dropping message")

    async def start(self) -> None:
        if self._writer is not None and not self._writer.done():
            return
        self._writer = asyncio.create_task(self._run_writer(), name="message_recorder_writer")
        logger.debug("message_recorder writer started")

    async def stop(self) -> None:
        self._enabled = False
        if self._writer is None or self._writer.done():
            return
        try:
            await asyncio.wait_for(self._queue.join(), timeout=_SHUTDOWN_DRAIN_TIMEOUT)
        except TimeoutError:
            pass
        self._writer.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._writer
        self._writer = None

    async def _run_writer(self) -> None:
        while True:
            batch: list[tuple[Message, MessageReceipt]] = []
            try:
                first = await self._queue.get()
            except asyncio.CancelledError:
                return
            batch.append(first)
            while len(batch) < self._batch_size:
                try:
                    batch.append(self._queue.get_nowait())
                except asyncio.QueueEmpty:
                    break
            try:
                await self._repo.bulk_insert([message for message, _ in batch])
            except Exception as exc:
                logger.error("message_recorder bulk_insert failed for [{}] messages: [{}]", len(batch), exc)
            else:
                for message, receipt in batch:
                    if message.message_id:
                        receipt.key = (
                            message.group_id,
                            message.bot_id,
                            message.message_id,
                            message.time,
                            message.user_id,
                        )
            finally:
                for _ in batch:
                    self._queue.task_done()


_recorder: MessageRecorder | None = None


def message_recorder() -> MessageRecorder:
    global _recorder
    if _recorder is None:
        _recorder = MessageRecorder()
    return _recorder


def capture_group_message(event: Event, bot: Bot) -> None:
    """事件入口最早处调用；非群消息或被禁用时静默跳过。"""
    message_recorder().capture(event, bot)


def bind_message_recorder_lifecycle() -> None:
    from nonebot import get_driver

    driver = get_driver()

    @driver.on_startup
    async def _on_startup():
        await message_recorder().start()

    @driver.on_shutdown
    async def _on_shutdown():
        await message_recorder().stop()

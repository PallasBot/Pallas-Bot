import asyncio
import random
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from nonebot import logger

from pallas.core.foundation.db import Message as MessageModel
from pallas.core.foundation.db import make_message_repository

from .config import get_repeater_config

if TYPE_CHECKING:
    from .model import ChatData


plugin_config = get_repeater_config()


message_repo = make_message_repository()


class MessageStore:
    """
    消息存储与持久化层，负责消息缓存、数据库同步和检索
    """

    # Constants
    SAVE_TIME_THRESHOLD = plugin_config.save_time_threshold
    SAVE_COUNT_THRESHOLD = plugin_config.save_count_threshold
    SAVE_RESERVED_SIZE = plugin_config.save_reserved_size

    # Class variables
    _message_dict: dict[int, list[MessageModel]] = defaultdict(list)
    _synced_prefix_counts: dict[int, int] = {}
    _message_lock = asyncio.Lock()
    _late_save_time = 0

    @staticmethod
    def build_message(chat_data: "ChatData") -> MessageModel:
        return MessageModel.model_construct(
            group_id=chat_data.group_id,
            user_id=chat_data.user_id,
            bot_id=chat_data.bot_id,
            raw_message=chat_data.raw_message,
            is_plain_text=chat_data.is_plain_text,
            plain_text=chat_data.plain_text,
            keywords=chat_data.keywords,
            sender_name=chat_data.sender_name,
            message_id=chat_data.message_id,
            reply_to_message_id=chat_data.reply_to_message_id,
            suppressed_by_rage=chat_data.suppressed_by_rage,
            time=chat_data.time,
        )

    @staticmethod
    async def capture_message(
        chat_data: "ChatData",
        topics_callback: Callable[[int, list[str]], Awaitable[None]] | None = None,
    ) -> MessageModel:
        """只更新消息进程的近期窗口，持久化由 work aux 处理。"""
        message = MessageStore.build_message(chat_data)
        async with MessageStore._message_lock:
            group_id = chat_data.group_id
            group_msgs = MessageStore._message_dict[group_id]
            prior_synced = min(MessageStore._synced_prefix_counts.get(group_id, 0), len(group_msgs))
            # Aux handles persistence unless an earlier row still needs a batch write.
            synced = prior_synced + int(prior_synced == len(group_msgs))
            group_msgs.append(message)
            MessageStore.trim_synced_prefix(group_id, group_msgs, synced)
            if MessageStore._late_save_time == 0:
                MessageStore._late_save_time = int(chat_data.time)
        if chat_data.is_plain_text and topics_callback is not None:
            await topics_callback(chat_data.group_id, chat_data._keywords_list)
        return message

    @staticmethod
    async def persist_message(chat_data: "ChatData") -> None:
        """由 work aux 单独落库，避免占用消息进程的批量缓冲与锁。"""
        await message_repo.bulk_insert([MessageStore.build_message(chat_data)])

    @staticmethod
    async def message_insert(
        chat_data: "ChatData", topics_callback: Callable[[int, list[str]], Awaitable[None]] | None = None
    ):
        """
        将消息插入缓存，达到阈值时触发持久化
        """
        group_id = chat_data.group_id
        cur_time = chat_data.time

        should_sync = False
        trigger_keywords: list[str] | None = None

        async with MessageStore._message_lock:
            group_msgs = MessageStore._message_dict[group_id]
            if not group_msgs:
                MessageStore._synced_prefix_counts[group_id] = 0
            group_msgs.append(
                MessageModel.model_construct(
                    group_id=group_id,
                    user_id=chat_data.user_id,
                    bot_id=chat_data.bot_id,
                    raw_message=chat_data.raw_message,
                    is_plain_text=chat_data.is_plain_text,
                    plain_text=chat_data.plain_text,
                    keywords=chat_data.keywords,
                    sender_name=chat_data.sender_name,
                    message_id=chat_data.message_id,
                    reply_to_message_id=chat_data.reply_to_message_id,
                    time=chat_data.time,
                )
            )

            if chat_data.is_plain_text and topics_callback is not None:
                trigger_keywords = chat_data._keywords_list

            # 阈值判断与 _late_save_time 更新必须与 append 处于同一把锁下，
            # 否则并发插入可能同时看到跨阈值 / 同时触发 _sync
            if MessageStore._late_save_time == 0:
                MessageStore._late_save_time = cur_time - 1
            else:
                count = len(MessageStore._message_dict[group_id])
                if (
                    count > MessageStore.SAVE_COUNT_THRESHOLD
                    or cur_time - MessageStore._late_save_time > MessageStore.SAVE_TIME_THRESHOLD
                ):
                    should_sync = True

        # topics 回调可能较慢，放在锁外执行
        if trigger_keywords is not None and topics_callback is not None:
            await topics_callback(group_id, trigger_keywords)

        if should_sync:
            await MessageStore._sync(cur_time)

    @staticmethod
    def trim_synced_prefix(group_id: int, group_msgs: list[MessageModel], synced: int) -> None:
        reserved = max(1, MessageStore.SAVE_RESERVED_SIZE)
        if synced > reserved:
            del group_msgs[: synced - reserved]
        MessageStore._synced_prefix_counts[group_id] = min(synced, reserved)

    @staticmethod
    async def _sync(cur_time: int | None = None):
        if cur_time is None:
            cur_time = int(time.time())

        async with MessageStore._message_lock:
            save_list: list[MessageModel] = []
            last_saved: dict[int, MessageModel] = {}
            for group_id, group_msgs in MessageStore._message_dict.items():
                synced = min(MessageStore._synced_prefix_counts.get(group_id, 0), len(group_msgs))
                if synced < len(group_msgs):
                    save_list.extend(group_msgs[synced:])
                    last_saved[group_id] = group_msgs[-1]
                else:
                    MessageStore.trim_synced_prefix(group_id, group_msgs, synced)
            if not save_list:
                return

        try:
            await message_repo.bulk_insert(save_list)
        except RuntimeError:
            return
        except Exception as e:
            logger.error(f"repeater message_store bulk_insert failed in _sync: {e}")
            return

        async with MessageStore._message_lock:
            MessageStore.finish_sync(last_saved)
            MessageStore._late_save_time = cur_time

    @staticmethod
    def finish_sync(last_saved: dict[int, MessageModel]) -> None:
        # Captures may trim the prefix while the database write is in progress.
        for group_id, boundary in last_saved.items():
            group_msgs = MessageStore._message_dict.get(group_id)
            if not group_msgs:
                continue
            synced = min(MessageStore._synced_prefix_counts.get(group_id, 0), len(group_msgs))
            for idx in range(len(group_msgs) - 1, synced - 1, -1):
                if group_msgs[idx] is boundary:
                    MessageStore.trim_synced_prefix(group_id, group_msgs, idx + 1)
                    break

    @staticmethod
    async def periodic_sync_if_buffered() -> bool:
        async with MessageStore._message_lock:
            has_buffered = any(group_msgs for group_msgs in MessageStore._message_dict.values())
        if not has_buffered:
            return False
        await MessageStore._sync()
        return True

    @staticmethod
    async def get_random_message_from_each_group() -> dict[int, MessageModel]:
        """
        获取每个群近期一条随机发言

        TODO: 随机权重可以改为 keywords 出现频率 或 用户发言频率 正相关
        """

        return {
            group_id: random.choice(group_msgs)
            for group_id, group_msgs in MessageStore._message_dict.items()
            if group_msgs
        }

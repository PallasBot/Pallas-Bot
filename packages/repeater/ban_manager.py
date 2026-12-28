import re
import time
from collections import defaultdict

from nonebot import logger

from pallas.core.foundation.db import Ban, BlackList, Context, make_blacklist_repository
from pallas.core.foundation.db.context_repo_access import context_repo

from .config import get_repeater_config

plugin_config = get_repeater_config()


blacklist_repo = make_blacklist_repository()


def image_reply_key(message: str) -> tuple[str, ...]:
    parts = []
    start = 0
    for segment in re.finditer(r"\[CQ:image,[^\]]*\]", message):
        match = re.search(r",file=([^,\]]+)", segment[0])
        if not match or match[1].startswith("base64://"):
            return ()
        parts.extend((message[start : segment.start()].strip(), match[1].casefold()))
        start = segment.end()
    if parts:
        parts.append(message[start:].strip())
    return tuple(parts)


class BanManager:
    """复读插件的禁言/黑名单管理"""

    # Constants
    BLACKLIST_FLAG = 114514
    CROSS_GROUP_THRESHOLD = plugin_config.cross_group_threshold

    # Class variables
    _blacklist_answer = defaultdict(set)  # 每个群的封禁关键词
    _blacklist_answer_reserve = defaultdict(set)  # 候选黑名单

    @staticmethod
    def find_ban_reply(
        group_id: int, bot_id: int, ban_raw_message: str, reply_dict: dict, message_id: int | None = None
    ) -> dict | None:
        history = reply_dict.get(group_id, {}).get(bot_id, [])
        if message_id is not None:
            for reply in reversed(history):
                if reply.get("message_id") == message_id:
                    return reply
        image_key = image_reply_key(ban_raw_message)
        for reply in reversed(history):
            if message_id is not None and reply.get("message_id") is not None:
                continue
            if not ban_raw_message and message_id is None:
                return reply
            if ban_raw_message and (
                ban_raw_message == reply["reply"] or (image_key and image_key == image_reply_key(reply["reply"]))
            ):
                return reply
        return None

    @staticmethod
    def iter_ban_bot_ids(group_id: int, bot_id: int, reply_dict: dict) -> list[int]:
        bot_ids = [bot_id]
        if group_id not in reply_dict:
            return bot_ids
        for bid in reply_dict[group_id]:
            if bid not in bot_ids:
                bot_ids.append(bid)
        return bot_ids

    @staticmethod
    async def find_ban_reply_fallback(group_id: int, ban_raw_message: str) -> dict | None:
        if not ban_raw_message.strip():
            return None
        find_target = getattr(context_repo, "find_ban_reply_target", None)
        if not callable(find_target):
            return None
        try:
            found = await find_target(group_id, ban_raw_message)
        except RuntimeError as exc:
            logger.debug("repeater ban fallback skipped for group {}: {}", group_id, exc)
            return None
        if not found:
            return None
        pre_keywords, reply_keywords = found
        return {
            "pre_keywords": pre_keywords,
            "reply_keywords": reply_keywords,
        }

    @staticmethod
    async def ban(
        group_id: int, bot_id: int, ban_raw_message: str, reason: str, reply_dict: dict, message_id: int | None = None
    ) -> bool:
        """
        禁止以后回复这句话，仅对该群有效果
        """
        ban_reply = None
        candidates = [bot_id] if message_id is not None else BanManager.iter_ban_bot_ids(group_id, bot_id, reply_dict)
        for candidate_bot_id in candidates:
            ban_reply = BanManager.find_ban_reply(group_id, candidate_bot_id, ban_raw_message, reply_dict, message_id)
            if ban_reply:
                break
        if not ban_reply:
            if message_id is not None and any(
                row.get("message_id") is not None for row in reply_dict.get(group_id, {}).get(bot_id, [])
            ):
                return False
            ban_reply = await BanManager.find_ban_reply_fallback(group_id, ban_raw_message)
        if not ban_reply:
            return False

        if ban_reply.get("proactive"):
            BanManager._blacklist_answer[group_id].add(ban_reply["reply_keywords"])
            return True
        return await BanManager.ban_keywords(group_id, ban_reply["pre_keywords"], ban_reply["reply_keywords"], reason)

    @staticmethod
    async def ban_keywords(group_id: int, pre_keywords: str, keywords: str, reason: str) -> bool:

        # 通过 append_ban 原子追加
        # Context 不存在时为 no-op
        ban_reason = Ban(keywords=keywords, group_id=group_id, reason=reason, time=int(time.time()))
        await context_repo.append_ban(pre_keywords, ban_reason)

        if keywords in BanManager._blacklist_answer_reserve[group_id]:
            BanManager._blacklist_answer[group_id].add(keywords)
            if keywords in BanManager._blacklist_answer_reserve[BanManager.BLACKLIST_FLAG]:
                BanManager._blacklist_answer[BanManager.BLACKLIST_FLAG].add(keywords)
        else:
            BanManager._blacklist_answer_reserve[group_id].add(keywords)

        return True

    @staticmethod
    async def find_ban_keywords(context: Context | None, group_id) -> set:
        """
        找到在 group_id 群中对应 context 不能回复的关键词
        """

        # 全局的黑名单
        ban_keywords = BanManager._blacklist_answer[BanManager.BLACKLIST_FLAG] | BanManager._blacklist_answer[group_id]
        # 针对单条回复的黑名单
        if context is not None and context.ban:
            ban_count = defaultdict(int)
            for ban in context.ban:
                ban_key = ban.keywords
                if ban.group_id in {group_id, BanManager.BLACKLIST_FLAG}:
                    ban_keywords.add(ban_key)
                else:
                    # 超过 N 个群都把这句话 ban 了，那就全局 ban 掉
                    ban_count[ban_key] += 1
                    if ban_count[ban_key] == BanManager.CROSS_GROUP_THRESHOLD:
                        ban_keywords.add(ban_key)
        return ban_keywords

    @staticmethod
    async def update_global_blacklist() -> None:
        await BanManager._select_blacklist()

        keywords_dict = defaultdict(int)
        global_blacklist = set()
        for keywords_list in BanManager._blacklist_answer.values():
            for keywords in keywords_list:
                keywords_dict[keywords] += 1
                if keywords_dict[keywords] == BanManager.CROSS_GROUP_THRESHOLD:
                    global_blacklist.add(keywords)

        BanManager._blacklist_answer[BanManager.BLACKLIST_FLAG] |= global_blacklist

    @staticmethod
    async def _select_blacklist() -> None:
        all_blacklist = await blacklist_repo.find_all()

        for item in all_blacklist:
            group_id = item.group_id
            if item.answers:
                BanManager._blacklist_answer[group_id] |= set(item.answers)
            if item.answers_reserve:
                BanManager._blacklist_answer_reserve[group_id] |= set(item.answers_reserve)

    @staticmethod
    async def _sync_blacklist() -> None:
        await BanManager._select_blacklist()

        entries: list[BlackList] = []
        for group_id in set(BanManager._blacklist_answer) | set(BanManager._blacklist_answer_reserve):
            answers = BanManager._blacklist_answer.get(group_id, set())
            reserve = BanManager._blacklist_answer_reserve.get(group_id, set())
            if not answers and not reserve:
                continue
            entries.append(
                BlackList.model_construct(
                    group_id=group_id,
                    answers=sorted(answers),
                    answers_reserve=sorted(reserve - answers),
                )
            )
        if entries:
            await blacklist_repo.upsert_many_blacklist(entries)

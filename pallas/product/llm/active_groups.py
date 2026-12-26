"""群洞察和表情包习惯扫描共用的活跃群查询。"""

from nonebot import logger

from pallas.core.foundation.db.repository import MessageRepository


async def recent_groups(repo: MessageRepository, bot_ids: set[int], cutoff: int) -> set[int]:
    batch = getattr(repo, "recent_groups_for_bots", None)
    if len(bot_ids) > 1 and callable(batch):
        try:
            return await batch(bot_ids, since_time=cutoff, limit=128)
        except Exception as exc:
            logger.warning("Active group scan failed for [{}] accounts: [{}]", len(bot_ids), type(exc).__name__)

    groups = set()
    for bot_id in bot_ids:
        try:
            groups.update(await repo.list_recent_group_ids_for_bot(bot_id, since_time=cutoff, limit=128))
        except Exception as exc:
            logger.warning("Active group scan failed for bot [{}]: [{}]", bot_id, type(exc).__name__)
    return groups

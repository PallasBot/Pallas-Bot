import hashlib
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from nonebot.adapters.onebot.v11 import Message

from .reply_text import distinct_replies


@dataclass(frozen=True)
class ReplyBundle:
    """一次 context 检索结果；fanout 时各牛从 message_pool 轻量随机，不再重复查库。"""

    answer_list: list[str]
    answer_keywords: str
    message_pool: list[str]
    reply_mode: str = "normal"
    reply_source: str = "same_group"
    recent_hit: bool = False
    repeat_hit: bool = False
    pick_path: str = "default"
    corpus_token: str = "global"


@dataclass
class PreparedReplies:
    messages: list[Message]
    confirm: Callable[[Message, int | None], Awaitable[None]]
    pre_keywords: str
    reply_keywords: str
    corpus_token: str | None = "global"
    source_message_id: int | None = None
    continuous_repeat: bool = False
    reply_source: str = "same_group"

    async def __aiter__(self):
        for message in self.messages:
            yield message


class ReplyPlanner:
    @classmethod
    def _plan_from_answer_text(
        cls, answer_str: str, answer_keywords: str, *, rng=random
    ) -> tuple[list[str], str] | None:
        if not answer_str:
            return None
        if 0 < answer_str.count("，") <= 3 and "[CQ:" not in answer_str and rng.random() < cls.SPLIT_PROBABILITY:
            return (answer_str.split("，"), answer_keywords)
        return ([answer_str], answer_keywords)

    @classmethod
    def pick_fanout_plan(
        cls,
        bundle: ReplyBundle,
        bot_id: int,
        *,
        peer_bot_ids: list[int] | tuple[int, ...] | None = None,
    ) -> tuple[list[str], str] | None:
        """各牛从共享候选池选句：按 peer 次序轮转，尽量互不重复。

        池大于牛数时一人一句；普通消息候选耗尽后跳过发送。
        peer_bot_ids 缺省时退回 bot_id 哈希分化（兼容旧调用）。
        """
        # 保序去重，避免池里重复句把多人分到同一句
        pool = distinct_replies(str(raw or "") for raw in bundle.message_pool)
        if not pool:
            pool = distinct_replies(bundle.answer_list)
        if bundle.repeat_hit:
            return bundle.answer_list, bundle.answer_keywords

        peers = sorted({int(x) for x in (peer_bot_ids or ()) if int(x) > 0})
        bid = int(bot_id)
        if peers and bid in peers:
            idx = peers.index(bid)
            if len(pool) == 1:
                return (bundle.answer_list, bundle.answer_keywords) if idx == 0 else None
            if idx >= len(pool):
                return None
        elif len(pool) <= 1:
            return bundle.answer_list, bundle.answer_keywords

        # 跨进程/分片须稳定：勿用 builtin hash（受 PYTHONHASHSEED 影响）
        seed_src = f"{bundle.answer_keywords}|{'|'.join(pool[:24])}".encode()
        seed = int.from_bytes(hashlib.blake2b(seed_src, digest_size=8).digest(), "big")
        rng = random.Random(seed)
        shuffled = pool.copy()
        rng.shuffle(shuffled)

        if peers and bid in peers:
            idx = peers.index(bid)
        elif peers:
            idx = bid % len(peers)
        else:
            # 无舰队名单时仍按 bot 稳定错开
            solo = int.from_bytes(
                hashlib.blake2b(f"{bid}|{bundle.answer_keywords}".encode(), digest_size=8).digest(),
                "big",
            )
            idx = solo % len(shuffled)

        text = shuffled[idx if peers and bid in peers else idx % len(shuffled)]
        plan = cls._plan_from_answer_text(text, bundle.answer_keywords)
        if plan is None:
            return bundle.answer_list, bundle.answer_keywords
        return plan

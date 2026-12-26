"""在线与离线共用的候选决策，不查询数据库或记录投递。"""

import random
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from pallas.core.foundation.db import Answer

from .candidates import CandidatePolicy, Candidates, filter_candidates
from .ranking import RankingContext, ReplyRanking
from .reply_plan import ReplyPlanner


@dataclass(frozen=True)
class DecisionSnapshot:
    answers: list[Answer]
    policy: CandidatePolicy
    topics: Sequence[str]
    ranking: RankingContext


@dataclass(frozen=True)
class Selection:
    answer: Answer
    text: str
    path: str
    plan: tuple[list[str], str] | None
    pool: list[str]


class ReplyDecision(ReplyRanking, ReplyPlanner):
    @classmethod
    def select_reply(cls, candidates: Candidates, ranking: RankingContext, rng=random) -> Selection | None:
        if not candidates.answers:
            return None
        pool = []
        for answer in candidates.answers.values():
            for sample in answer.messages:
                text = sample.removeprefix("牛牛").strip()
                if text and text not in pool:
                    pool.append(text)
        chosen, text, path = cls.rank_answers(list(candidates.answers.values()), ranking, rng)
        plan = cls._plan_from_answer_text(text, chosen.keywords, rng=rng) if text else None
        return Selection(chosen, text, path, plan, pool)

    @classmethod
    def replay_snapshot(
        cls, snapshot: DecisionSnapshot, samples: Callable[[Answer], list[str]], *, seed: int
    ) -> tuple[Candidates, Selection | None]:
        """从已确定模式、门槛的快照开始；样本许可由调用者按历史状态提供。"""
        candidates = filter_candidates(snapshot.answers, snapshot.policy, snapshot.topics, samples)
        return candidates, cls.select_reply(candidates, snapshot.ranking, random.Random(seed))

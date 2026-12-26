"""按输入顺序筛选语料；拒绝原因按下标返回，不记录正文。"""

from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from pallas.core.foundation.db import Answer
from pallas.core.platform.ingress.repeater_thresholds import passes_count


@dataclass(frozen=True)
class CandidatePolicy:
    group_id: int
    keywords: str
    threshold: int
    sources: int
    drunk: bool
    scope: set[int] | None
    banned: set[str]
    recent: set[str]

    def in_scope(self, answer: Answer) -> bool:
        return self.scope is None or answer.group_id == self.group_id or answer.group_id in self.scope

    def rejection(self, answer: Answer) -> str | None:
        if not passes_count(answer.count, self.threshold, drunk=self.drunk):
            return "count"
        if answer.keywords in self.banned:
            return "ban"
        if answer.keywords in self.recent:
            return "recent"
        if answer.keywords == self.keywords:
            return "echo"
        if not self.in_scope(answer):
            return "scope"
        return None


@dataclass
class Candidates:
    answers: dict[str, Answer]
    reasons: list[str | None]
    max_count: int


def merge_answer(dst: dict[str, Answer], answer: Answer, topics: Sequence[str]) -> None:
    key = answer.keywords
    if "[CQ:" not in key:
        answer._topical += sum(topics.count(word) for word in key.split(" "))
    if key in dst:
        dst[key].count += answer.count
        dst[key].messages += answer.messages
    else:
        dst[key] = answer


def filter_candidates(
    rows: list[Answer], policy: CandidatePolicy, topics: Sequence[str], samples: Callable[[Answer], list[str]]
) -> Candidates:
    result = Candidates({}, [], 0)
    pending: dict[str, Answer] = {}
    sources = defaultdict(set)
    waiting = defaultdict(list)
    for index, row in enumerate(rows):
        if policy.in_scope(row):
            result.max_count = max(result.max_count, row.count)
        reason = policy.rejection(row)
        result.reasons.append(reason)
        if reason:
            continue
        allowed = samples(row)
        if not allowed:
            result.reasons[index] = "samples"
            continue
        answer = row.model_copy(update={"messages": list(allowed)})
        key = answer.keywords
        if answer.group_id != policy.group_id and not (policy.drunk and answer.count > policy.threshold):
            sources[key].add(answer.group_id)
            if len(sources[key]) < policy.sources:
                waiting[key].append(index)
                result.reasons[index] = "sources"
                merge_answer(pending, answer, topics)
                continue
            if previous := pending.pop(key, None):
                for prior in waiting.pop(key):
                    result.reasons[prior] = None
                merge_answer(result.answers, previous, topics)
        merge_answer(result.answers, answer, topics)
    return result
